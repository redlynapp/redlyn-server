"""Token registration and cleanup. Callers hold a write transaction and commit."""

from sqlalchemy import delete, or_, select, update
from sqlalchemy.orm import Session

from ..core.errors import ApiError
from ..models import Device, LiveActivity, PushMessage, User


def current_device(db: Session, user_id: str, device_id: str) -> Device:
    device = db.scalar(
        select(Device)
        .where(Device.user_id == user_id, Device.id == device_id)
        .execution_options(populate_existing=True)
    )
    disabled = db.scalar(select(User.disabled_at).where(User.id == user_id))
    if device is None or device.revoked_at is not None or disabled is not None:
        raise ApiError(
            401,
            "token_revoked",
            "This device was signed out. Sign in again.",
            headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
        )
    return device


def drop_devices(
    db: Session, user_id: str, *, only: str | None = None, keep: str | None = None
) -> None:
    conditions = [Device.user_id == user_id]
    if only is not None:
        conditions.append(Device.id == only)
    if keep is not None:
        conditions.append(Device.id != keep)
    device_ids = select(Device.id).where(*conditions)
    db.execute(
        delete(LiveActivity).where(
            LiveActivity.user_id == user_id, LiveActivity.device_id.in_(device_ids)
        )
    )
    db.execute(
        update(Device)
        .where(*conditions)
        .values(apns_token=None, push_to_start_token=None, apns_environment=None)
    )


def cancel_pending(db: Session, user_id: str, activity_id: str) -> None:
    db.execute(
        update(PushMessage)
        .where(
            PushMessage.user_id == user_id,
            PushMessage.activity_id == activity_id,
            PushMessage.status == "pending",
        )
        .values(status="cancelled")
    )


def release_elsewhere(
    db: Session, device: Device, apns_token: str | None, push_to_start_token: str | None
) -> None:
    """Take these tokens from every other device row that holds them, whoever's it is.

    A shared iPhone whose sign-out never reached the server keeps the old account's device row
    with the same tokens. Left alone, a queued Live Activity start or update for that account
    could still reach the phone and show its car and drive while someone else is signed in.
    The old rows lose the tokens, their activity bindings and anything still waiting to send.
    """
    tokens = [t for t in (apns_token, push_to_start_token) if t]
    if not tokens:
        return
    others = db.scalars(
        select(Device).where(
            Device.id != device.id,
            or_(Device.apns_token.in_(tokens), Device.push_to_start_token.in_(tokens)),
        )
    ).all()
    for other in others:
        activities = select(LiveActivity.id).where(
            LiveActivity.user_id == other.user_id, LiveActivity.device_id == other.id
        )
        db.execute(
            update(PushMessage)
            .where(
                PushMessage.user_id == other.user_id,
                PushMessage.activity_id.in_(activities),
                PushMessage.status == "pending",
            )
            .values(status="cancelled")
        )
        db.execute(
            delete(LiveActivity).where(
                LiveActivity.user_id == other.user_id, LiveActivity.device_id == other.id
            )
        )
        if other.apns_token in tokens:
            other.apns_token = None
        if other.push_to_start_token in tokens:
            other.push_to_start_token = None
        if other.apns_token is None and other.push_to_start_token is None:
            other.apns_environment = None
