"""FastAPI dependencies shared by every package: settings, the DB session, the signed-in user.

Use the Annotated aliases in route signatures:
    def list_trips(db: DbSession, user: CurrentUser): ...
"""

from __future__ import annotations

import ipaddress
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Device, User
from .config import Settings
from .errors import ApiError
from .ratelimit import RateLimiter
from .security import hash_token
from .timestamps import utcnow

# Writing last_seen_at on every request would turn every read into a write; this is plenty.
_LAST_SEEN_RESOLUTION = timedelta(minutes=5)


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_limiter(request: Request) -> RateLimiter:
    return request.app.state.limiter


def get_db(request: Request) -> Iterator[Session]:
    """One session per request. Routes commit their own writes; anything uncommitted rolls back."""
    with request.app.state.sessionmaker() as session:
        yield session


ConfigDep = Annotated[Settings, Depends(get_settings)]
LimiterDep = Annotated[RateLimiter, Depends(get_limiter)]
DbSession = Annotated[Session, Depends(get_db)]


@dataclass(frozen=True)
class Auth:
    user: User
    device: Device


def get_auth(request: Request, db: DbSession) -> Auth:
    token = _bearer_token(request)
    if token is None:
        raise _unauthorized("Sign in to continue.")
    row = db.execute(
        select(Device, User)
        .join(User, User.id == Device.user_id)
        .where(Device.token_hash == hash_token(token))
    ).first()
    if row is None:
        raise _unauthorized("Sign in again.")
    device, user = row
    if user.disabled_at is not None:
        raise ApiError(
            403, "account_disabled", "This account is turned off. Ask the server's admin."
        )
    if device.revoked_at is not None:
        # Signed out: from the devices list, by a password change, or by logging out. The app
        # signs out cleanly on this code instead of retrying.
        raise _unauthorized("This device was signed out. Sign in again.", code="token_revoked")

    now = utcnow()
    if device.last_seen_at is None or now - device.last_seen_at >= _LAST_SEEN_RESOLUTION:
        device.last_seen_at = now
        db.commit()
    return Auth(user=user, device=device)


def get_current_user(auth: Annotated[Auth, Depends(get_auth)]) -> User:
    return auth.user


def get_admin_user(user: Annotated[User, Depends(get_current_user)]) -> User:
    if not user.is_admin:
        raise ApiError(403, "admin_only", "Only the server's admin can do that.")
    return user


AuthDep = Annotated[Auth, Depends(get_auth)]
CurrentUser = Annotated[User, Depends(get_current_user)]
AdminUser = Annotated[User, Depends(get_admin_user)]


def client_ip(request: Request) -> str:
    """The caller's address, as rate limits count it. Behind a proxy, set FORWARDED_ALLOW_IPS
    to every proxy hop so uvicorn trusts their X-Forwarded-For.

    An IPv6 address counts as its /64: one home or one server gets a whole /64, so keying on
    the full address would let one caller dodge every limit by changing the low bits."""
    host = request.client.host if request.client else "unknown"
    return rate_key_for_ip(host)


def rate_key_for_ip(host: str) -> str:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.IPv6Network(f"{address}/64", strict=False))
    return str(address)


def _bearer_token(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def _unauthorized(message: str, code: str = "unauthorized") -> ApiError:
    error = "invalid_token" if code == "token_revoked" else None
    challenge = f'Bearer error="{error}"' if error else "Bearer"
    return ApiError(401, code, message, headers={"WWW-Authenticate": challenge})
