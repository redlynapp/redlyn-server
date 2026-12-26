"""Sign up, sign in, sign out, who am I, and the signed-in devices list."""

from __future__ import annotations

from fastapi import APIRouter, Request, Response
from sqlalchemy import select

from ..core.access import effective_access
from ..core.deps import AuthDep, ConfigDep, CurrentUser, DbSession, LimiterDep, client_ip
from ..core.errors import ApiError
from ..core.ratelimit import Limit
from ..core.schema import Page
from ..models import Device, User
from . import service
from .schemas import (
    DeviceOut,
    EntitlementsOut,
    LoginRequest,
    MeOut,
    SessionOut,
    SignupRequest,
    UserOut,
)

router = APIRouter(tags=["auth"])

SIGNUP_PER_IP = Limit("signup_ip", max_hits=5, window_seconds=3600)
LOGIN_PER_IP = Limit("login_ip", max_hits=20, window_seconds=300)
# Counts only failures, so a slow guesser spread over many IPs still hits a wall per account.
LOGIN_FAILURES_PER_EMAIL = Limit("login_fail_email", max_hits=5, window_seconds=900)


@router.post("/api/auth/signup", status_code=201, response_model=SessionOut)
def signup(
    body: SignupRequest, request: Request, db: DbSession, settings: ConfigDep, limiter: LimiterDep
) -> SessionOut:
    limiter.hit(SIGNUP_PER_IP, client_ip(request))
    user, token = service.sign_up(
        db,
        settings,
        body.email,
        body.password,
        body.device_name,
        setup_token=body.setup_token,
        generated_code=getattr(request.app.state, "setup_code", None),
    )
    return SessionOut(user=_user_out(user), token=token)


@router.post("/api/auth/login", response_model=SessionOut)
def login(body: LoginRequest, request: Request, db: DbSession, limiter: LimiterDep) -> SessionOut:
    limiter.hit(LOGIN_PER_IP, client_ip(request))
    limiter.check(LOGIN_FAILURES_PER_EMAIL, body.email)
    try:
        user, token = service.log_in(db, body.email, body.password, body.device_name)
    except ApiError as error:
        if error.code == "bad_credentials":
            limiter.add(LOGIN_FAILURES_PER_EMAIL, body.email)
        raise
    return SessionOut(user=_user_out(user), token=token)


@router.post("/api/auth/logout", status_code=204)
def logout(auth: AuthDep, db: DbSession) -> Response:
    service.revoke_device(db, auth.device)
    return Response(status_code=204)


@router.get("/api/me", response_model=MeOut)
def me(user: CurrentUser, db: DbSession, settings: ConfigDep) -> MeOut:
    access = effective_access(db, user, settings)
    return MeOut(
        user=_user_out(user), entitlements=EntitlementsOut(cloud=access.cloud, ai=access.ai)
    )


@router.get("/api/devices", response_model=Page[DeviceOut])
def list_devices(auth: AuthDep, db: DbSession) -> Page[DeviceOut]:
    devices = service.active_devices(db, auth.user)
    return Page[DeviceOut](
        items=[
            DeviceOut(
                id=d.id,
                name=d.name,
                created_at=d.created_at,
                last_seen_at=d.last_seen_at,
                current=d.id == auth.device.id,
            )
            for d in devices
        ]
    )


@router.delete("/api/devices/{device_id}", status_code=204)
def revoke_device(device_id: str, auth: AuthDep, db: DbSession) -> Response:
    user = auth.user
    device = db.scalar(
        select(Device).where(
            Device.id == device_id, Device.user_id == user.id, Device.revoked_at.is_(None)
        )
    )
    if device is None:
        raise ApiError(404, "not_found", "That device isn't signed in.")
    if device.id != auth.device.id:
        # Signing another device out (a lost or stolen phone): a daily-email address it set
        # stops getting the summaries. Imported here: the emailer imports reports and garage.
        from ..emailer import confirm as email_confirm

        email_confirm.drop_address_set_by(db, user.id, devices={device.id})
    service.revoke_device(db, device)
    return Response(status_code=204)


def _user_out(user: User) -> UserOut:
    return UserOut(id=user.id, email=user.email, is_admin=user.is_admin)
