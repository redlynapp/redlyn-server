"""Named assistants: a key per assistant, shown once, revocable, with last-used.

Replaces the one server-wide receipt key (RECEIPT_INGEST_KEY). A key belongs
to one person and can only act for that person. What it can do today: send fuel receipts
in, and read the status the person chose to share with this assistant. Reading drives and totals
stays with the connector's own sign-in (/mcp).
"""

from __future__ import annotations

import secrets
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..core.config import Settings
from ..core.errors import ApiError
from ..core.security import hash_token
from ..core.timestamps import format_utc, utcnow
from ..driving.pushing import begin_write
from ..models import Assistant, DrivePresence, LiveLocation, User

KEY_PREFIX = "rlya_"
MAX_ASSISTANTS = 20
SHARE_DAYS = (1, 7, 30, 90, 365)
"""How long a yes to status sharing lasts. It always ends by itself; saying yes again renews it."""

_LAST_USED_RESOLUTION = timedelta(minutes=5)


def is_assistant_key(value: str) -> bool:
    return value.startswith(KEY_PREFIX)


def create(db: Session, user: User, name: str) -> tuple[Assistant, str]:
    """A new assistant and its key. The key exists only in this answer; the server keeps a hash."""
    begin_write(db, user.id)
    rows = list(db.scalars(select(Assistant).where(Assistant.user_id == user.id)))
    if len(rows) >= MAX_ASSISTANTS:
        raise ApiError(
            409, "too_many_assistants", "That's the most assistants one account can have."
        )
    if any(row.name.casefold() == name.casefold() for row in rows):
        raise ApiError(409, "name_taken", "You already have an assistant with that name.")
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    row = Assistant(user_id=user.id, name=name, key_hash=hash_token(key))
    db.add(row)
    db.commit()
    return row, key


def own(db: Session, user_id: str, assistant_id: str) -> Assistant:
    row = db.get(Assistant, assistant_id)
    if row is None or row.user_id != user_id:
        raise ApiError(404, "not_found", "That assistant doesn't exist.")
    return row


def listing(db: Session, user_id: str) -> list[Assistant]:
    stmt = select(Assistant).where(Assistant.user_id == user_id).order_by(Assistant.created_at)
    return list(db.scalars(stmt))


def revoke(db: Session, user_id: str, assistant_id: str) -> None:
    """The row and its key's hash go: that key stops working at once and for good."""
    begin_write(db, user_id)
    db.delete(own(db, user_id, assistant_id))
    db.flush()
    drop_presence_if_unwanted(db, user_id)
    drop_live_location_if_unwanted(db, user_id)
    db.commit()


def update_status(
    db: Session,
    user_id: str,
    assistant_id: str,
    *,
    sharing: bool | None,
    paused: bool | None,
    days: int | None,
    precise_location: bool | None = None,
) -> Assistant:
    begin_write(db, user_id)
    row = own(db, user_id, assistant_id)
    if sharing is True:
        if days is not None and days not in SHARE_DAYS:
            raise ApiError(422, "invalid_request", "days: Use 1, 7, 30, 90 or 365.")
        row.status_sharing = True
        row.status_paused = False
        row.status_expires_at = utcnow() + timedelta(days=days or 30)
    elif sharing is False:
        row.status_sharing = False
        row.status_paused = False
        row.status_expires_at = None
        row.precise_location = False
    if paused is not None:
        if not row.status_sharing:
            raise ApiError(409, "not_sharing", "Status sharing is off for this assistant.")
        row.status_paused = paused
    if precise_location is not None:
        if precise_location and not row.status_sharing:
            raise ApiError(409, "not_sharing", "Status sharing is off for this assistant.")
        row.precise_location = precise_location
    db.flush()
    drop_presence_if_unwanted(db, user_id)
    drop_live_location_if_unwanted(db, user_id)
    db.commit()
    return row


def sharing_now(row: Assistant) -> bool:
    return (
        row.status_sharing
        and not row.status_paused
        and row.status_expires_at is not None
        and row.status_expires_at > utcnow()
    )


def precise_now(row: Assistant) -> bool:
    return sharing_now(row) and row.precise_location


def anyone_wants_status(db: Session, user_id: str) -> bool:
    return any(sharing_now(row) for row in listing(db, user_id))


def anyone_wants_precise_location(db: Session, user_id: str) -> bool:
    return any(precise_now(row) for row in listing(db, user_id))


def drop_presence_if_unwanted(db: Session, user_id: str) -> None:
    if not anyone_wants_status(db, user_id):
        row = db.get(DrivePresence, user_id)
        if row is not None:
            db.delete(row)


def drop_live_location_if_unwanted(db: Session, user_id: str) -> bool:
    if not anyone_wants_precise_location(db, user_id):
        row = db.get(LiveLocation, user_id)
        if row is not None:
            db.delete(row)
            return True
    return False


def verify(db: Session, key: str) -> tuple[Assistant, User] | None:
    """The live assistant and account behind a key, and marks it used (at most every 5 minutes,
    so reads don't all turn into writes)."""
    found = db.execute(
        select(Assistant, User)
        .join(User, User.id == Assistant.user_id)
        .where(Assistant.key_hash == hash_token(key))
    ).first()
    if found is None or found[1].disabled_at is not None:
        return None
    assistant, user = found
    now = utcnow()
    if assistant.last_used_at is None or now - assistant.last_used_at >= _LAST_USED_RESOLUTION:
        assistant.last_used_at = now
        db.commit()
    return assistant, user


def note_receipt(db: Session, assistant_id: str) -> None:
    row = db.get(Assistant, assistant_id)
    if row is not None:
        now = utcnow()
        row.last_receipt_at = now
        row.last_used_at = now
        db.commit()


def to_json(row: Assistant) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "createdAt": format_utc(row.created_at),
        "lastUsedAt": _stamp(row.last_used_at),
        "lastReceiptAt": _stamp(row.last_receipt_at),
        "preciseLocation": row.precise_location,
        "status": {
            "sharing": row.status_sharing and not _expired(row),
            "paused": row.status_paused,
            "expired": row.status_sharing and _expired(row),
            "expiresAt": _stamp(row.status_expires_at),
            "live": sharing_now(row),
        },
    }


def added_json(settings: Settings, row: Assistant, key: str) -> dict[str, Any]:
    """POST /api/assistants: what to paste into the assistant. This is the only time the key
    goes out."""
    base = settings.public_url
    return {
        "assistant": to_json(row),
        "key": key,
        "receiptsUrl": f"{base}/api/ingest/fuel",
        "statusUrl": f"{base}/api/assistant/status",
        "connectorUrl": f"{base}/mcp",
    }


def export_json(db: Session, user_id: str) -> list[dict[str, Any]]:
    """For "Export everything": never a key or its hash."""
    return [
        {
            "name": row.name,
            "createdAt": format_utc(row.created_at),
            "lastUsedAt": _stamp(row.last_used_at),
            "statusSharing": row.status_sharing,
            "preciseLocation": row.precise_location,
        }
        for row in listing(db, user_id)
    ]


def count(db: Session, user_id: str) -> int:
    return (
        db.scalar(select(func.count()).select_from(Assistant).where(Assistant.user_id == user_id))
        or 0
    )


def _expired(row: Assistant) -> bool:
    return row.status_expires_at is not None and row.status_expires_at <= utcnow()


def _stamp(value) -> str | None:
    return format_utc(value) if value is not None else None
