"""Accounts and device tokens."""

from __future__ import annotations

import base64
import hmac
import logging
import secrets

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..core.config import Settings
from ..core.db import lock_for_write
from ..core.errors import ApiError
from ..core.security import (
    burn_password_check,
    hash_password,
    hash_token,
    new_token,
    password_needs_rehash,
    verify_password,
)
from ..core.timestamps import utcnow
from ..models import AppSettings, Device, User, new_id

log = logging.getLogger("redlyn.auth")


def user_count(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(User)) or 0


# --- The first account ------------------------------------------------------------------------
#
# The first account becomes the server's admin, so it can't simply go to whoever finds a fresh
# server first (certificate logs announce new hosts to scanners within minutes). It always needs
# a secret only the owner has (docs/API.md, POST /api/auth/signup):
# - SETUP_TOKEN: the signup must carry it as `setupToken`;
# - otherwise the server makes a setup code at startup and prints it to its log.
# ADMIN_EMAIL is an extra condition on top: only that email can make it. It isn't a secret on
# its own (an owner's email is easy to guess), so it never replaces the code.


def new_setup_code() -> str:
    """A setup code for a server with no ADMIN_EMAIL or SETUP_TOKEN: 80 random bits, typed in
    groups, like ABCD-EFGH-IJKL-MNOP."""
    raw = base64.b32encode(secrets.token_bytes(10)).decode("ascii")
    return "-".join(raw[i : i + 4] for i in range(0, len(raw), 4))


def setup_code(settings: Settings, generated: str | None) -> str | None:
    """The code the first signup must carry: SETUP_TOKEN, else the one made at startup."""
    return settings.setup_token or generated


def app_can_make_first_account(settings: Settings) -> bool:
    """Whether a signup without a setup code can make the first account: never."""
    return False


def signups_open(db: Session, settings: Settings) -> bool:
    """Whether the app's signup would work right now (GET /api/health)."""
    if user_count(db) == 0:
        return app_can_make_first_account(settings)
    return settings.signups_allowed


def setup_required(db: Session, settings: Settings) -> bool:
    """A server with no accounts that needs its setup code to make the first one."""
    return user_count(db) == 0 and not app_can_make_first_account(settings)


def _check_first_account(
    settings: Settings, email: str, sent_code: str | None, generated: str | None
) -> None:
    if settings.admin_email is not None and email != settings.admin_email:
        raise ApiError(
            403,
            "signups_closed",
            "This server's first account is for its owner's email (ADMIN_EMAIL).",
        )
    code = setup_code(settings, generated)
    if code is None:
        # No SETUP_TOKEN and no code made at startup (an app built without one): refuse rather
        # than hand out the admin account.
        raise ApiError(
            403,
            "setup_required",
            "This server's first account needs its setup code (SETUP_TOKEN, or the code in the "
            "server's log).",
        )
    sent = (sent_code or "").strip()
    if hmac.compare_digest(sent.upper().encode(), code.strip().upper().encode()):
        return
    if generated is not None and code == generated:
        # The owner looks in the log right after a try, so say it again here.
        log.warning("Setup code for this server's first account: %s", generated)
    raise ApiError(
        403,
        "setup_required",
        "This server's first account needs its setup code (SETUP_TOKEN, or the code in the "
        "server's log).",
    )


# --- Accounts -----------------------------------------------------------------------------------


def _signups_closed() -> ApiError:
    return ApiError(403, "signups_closed", "New accounts are turned off on this server.")


def sign_up(
    db: Session,
    settings: Settings,
    email: str,
    password: str,
    device_name: str,
    *,
    setup_token: str | None = None,
    generated_code: str | None = None,
) -> tuple[User, str]:
    if not settings.signups_allowed and user_count(db) > 0:
        raise _signups_closed()  # before the slow password hash
    password_hash = hash_password(password)

    # Who's first, and the insert, happen under one write lock: two signups racing on a fresh
    # server can't both see zero accounts and both become admin.
    lock_for_write(db)
    is_first = user_count(db) == 0
    if is_first:
        _check_first_account(settings, email, setup_token, generated_code)
    elif not settings.signups_allowed:
        raise _signups_closed()
    if db.scalar(select(User.id).where(User.email == email)) is not None:
        raise _email_taken()

    user = User(id=new_id(), email=email, password_hash=password_hash, is_admin=is_first)
    db.add(user)
    db.add(AppSettings(user_id=user.id))
    token = _add_device(db, user, device_name)
    try:
        db.commit()
    except IntegrityError:  # the same email signed up a moment ago
        db.rollback()
        raise _email_taken() from None
    return user, token


def log_in(db: Session, email: str, password: str, device_name: str) -> tuple[User, str]:
    user = db.scalar(select(User).where(User.email == email))
    if user is None:
        burn_password_check(password)
        raise _bad_credentials()
    checked = user.password_hash
    if not verify_password(checked, password):
        raise _bad_credentials()
    confirm_still_current(db, user, checked)

    if password_needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
    token = _add_device(db, user, device_name)
    db.commit()
    return user, token


def confirm_still_current(db: Session, user: User, checked_hash: str) -> None:
    """After the (slow) password check: take the write lock, read the account again, and make
    sure the password checked is still the account's and the account is still on. A password
    change or the admin turning the account off between the two can't leave a sign-in that
    outlives it. The caller then issues its credentials before committing."""
    lock_for_write(db)
    db.refresh(user)
    if not hmac.compare_digest(user.password_hash.encode(), checked_hash.encode()):
        raise _bad_credentials()
    if user.disabled_at is not None:
        raise ApiError(
            403, "account_disabled", "This account is turned off. Ask the server's admin."
        )


def revoke_device(db: Session, device: Device) -> None:
    from ..push.tokens import drop_devices

    if device.revoked_at is None:
        device.revoked_at = utcnow()
    drop_devices(db, device.user_id, only=device.id)
    db.commit()


def active_devices(db: Session, user: User) -> list[Device]:
    stmt = (
        select(Device)
        .where(Device.user_id == user.id, Device.revoked_at.is_(None))
        .order_by(Device.created_at.desc())
    )
    return list(db.scalars(stmt))


def _add_device(db: Session, user: User, name: str) -> str:
    token = new_token()
    now = utcnow()
    db.add(
        Device(
            user_id=user.id,
            name=name,
            token_hash=hash_token(token),
            created_at=now,
            last_seen_at=now,
        )
    )
    return token


def _email_taken() -> ApiError:
    return ApiError(409, "email_taken", "There's already an account with that email.")


def _bad_credentials() -> ApiError:
    return ApiError(401, "bad_credentials", "That email and password don't match.")
