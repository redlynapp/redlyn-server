"""Small helpers shared by the garage, documents and fuel packages.

- Money and units at the API edge (cents and mills inside, dollars on the wire).
- The user's time zone, local days and date ranges.
- Opaque list cursors.
- Lookups that only ever see the current user's rows.
- Turning a pydantic ValidationError into one plain sentence.
"""

from __future__ import annotations

import base64
import binascii
import calendar
import json
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ValidationError
from pydantic.alias_generators import to_camel
from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from ..core import ids
from ..core.errors import ApiError
from ..core.syncing import touch
from ..core.timestamps import utcnow
from ..driving import zones
from ..models import Car, Document, Reminder

DEFAULT_LIMIT = 50
MAX_LIMIT = 200

# --- Money -----------------------------------------------------------------------------------


def to_cents(dollars: float | Decimal | None) -> int | None:
    """Dollars (at most 2 decimals are kept, rounded half up) to whole cents."""
    if dollars is None:
        return None
    return int((Decimal(str(dollars)) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def to_mills(dollars: float | Decimal | None) -> int | None:
    """Dollars (at most 3 decimals: per-gallon prices, per-mile rates) to thousandths."""
    if dollars is None:
        return None
    return int((Decimal(str(dollars)) * 1000).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def from_cents(cents: int | None) -> float | None:
    return None if cents is None else float(Decimal(cents) / 100)


def from_mills(mills: int | None) -> float | None:
    return None if mills is None else float(Decimal(mills) / 1000)


# --- Time zones and days ---------------------------------------------------------------------


def user_zone(db: Session, user_id: str) -> ZoneInfo:
    """The user's time zone from their settings; UTC when unset or unknown (driving/zones.py,
    shared with the trips list and reports)."""
    return zones.user_zone(db, user_id)


def zone_or_utc(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def local_today(tz: ZoneInfo, now: datetime | None = None) -> date:
    return (now or utcnow()).astimezone(tz).date()


def local_date(moment: datetime, tz: ZoneInfo) -> date:
    return moment.astimezone(tz).date()


def day_start(day: date, tz: ZoneInfo) -> datetime:
    """The first moment of a local day, in UTC."""
    return datetime.combine(day, time(0), tzinfo=tz).astimezone(UTC)


def day_range(
    start: date | None, end: date | None, tz: ZoneInfo
) -> tuple[datetime | None, datetime | None]:
    """Local dates [start, end] (inclusive) as a UTC half-open range [lo, hi)."""
    if start is not None and end is not None and end < start:
        raise ApiError(422, "invalid_request", "to: must be on or after from.")
    try:
        lo = day_start(start, tz) if start is not None else None
        hi = day_start(end + timedelta(days=1), tz) if end is not None else None
    except OverflowError:
        raise ApiError(
            422, "invalid_request", "from/to: Dates exceed the supported UTC range."
        ) from None
    return lo, hi


def add_months(day: date, months: int) -> date:
    """Calendar months later; the 31st becomes the last day of a shorter month."""
    year, month0 = divmod(day.year * 12 + (day.month - 1) + months, 12)
    if not 1 <= year <= 9999:
        raise ApiError(
            422, "invalid_request", "everyMonths: The next due date is outside years 1–9999."
        )
    last = calendar.monthrange(year, month0 + 1)[1]
    return date(year, month0 + 1, min(day.day, last))


# --- Cursors ---------------------------------------------------------------------------------


def decode_cursor(cursor: str | None) -> int:
    """An opaque cursor is a base64url offset. Bad ones are a 422, not a crash."""
    if not cursor:
        return 0
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        offset = data["o"]
    except (ValueError, KeyError, TypeError, binascii.Error, UnicodeEncodeError):
        raise ApiError(422, "invalid_request", "cursor: That cursor isn't valid.") from None
    if type(offset) is not int or not 0 <= offset <= 2**63 - 1:
        raise ApiError(422, "invalid_request", "cursor: That cursor isn't valid.")
    return offset


def encode_cursor(offset: int) -> str:
    raw = json.dumps({"o": offset}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def page_query(
    db: Session, stmt: Select[Any], cursor: str | None, limit: int
) -> tuple[list, str | None]:
    """Run an ordered select one page at a time. Returns (rows, nextCursor)."""
    offset = decode_cursor(cursor)
    rows = list(db.scalars(stmt.offset(offset).limit(limit + 1)))
    if len(rows) > limit:
        return rows[:limit], encode_cursor(offset + limit)
    return rows, None


def page_list[T](items: list[T], cursor: str | None, limit: int) -> tuple[list[T], str | None]:
    """The same, for a list already sorted in Python."""
    offset = decode_cursor(cursor)
    chunk = items[offset : offset + limit]
    more = offset + limit < len(items)
    return chunk, encode_cursor(offset + limit) if more else None


# --- Ownership -------------------------------------------------------------------------------


def is_uuid(value: str) -> bool:
    return ids.is_uuid(value)


def owned[M](db: Session, model: type[M], user_id: str, record_id: str | None) -> M | None:
    """The user's live (not deleted) row with this id, or None. Never another user's row."""
    if not record_id or not is_uuid(record_id):
        return None
    row = db.get(model, ids.canonical_uuid(record_id))
    if row is None or row.user_id != user_id or row.deleted_at is not None:
        return None
    return row


def owned_or_404[M](db: Session, model: type[M], user_id: str, record_id: str, what: str) -> M:
    row = owned(db, model, user_id, record_id)
    if row is None:
        raise ApiError(404, "not_found", f"That {what} doesn't exist.")
    return row


def car_or_404(db: Session, user_id: str, car_id: str) -> Car:
    return owned_or_404(db, Car, user_id, car_id, "car")


def check_ref(
    db: Session, model: type[Any], user_id: str, record_id: str | None, field: str
) -> None:
    """A field that points at another record must point at one of the user's live records.

    Someone else's id gets the same answer as an id that doesn't exist.
    """
    if record_id is None:
        return
    if owned(db, model, user_id, record_id) is None:
        what = {Car: "car", Document: "document", Reminder: "reminder"}.get(model, "record")
        raise ApiError(422, "invalid_request", f"{field}: There's no such {what}.")


def detach(db: Session, user_id: str, record_id: str, columns: list[Any]) -> int:
    """Clear every live link to a deleted record (what ON DELETE SET NULL does for hard deletes),
    so the phone learns about it by pull. Returns how many rows changed."""
    changed = 0
    for column in columns:
        model = column.class_
        rows = db.scalars(
            select(model).where(
                model.user_id == user_id, column == record_id, model.deleted_at.is_(None)
            )
        )
        for row in rows:
            setattr(row, column.key, None)
            touch(db, row, [column.key])
            changed += 1
    return changed


def tombstone(db: Session, user_id: str, model: type[Any], column: Any, record_id: str) -> int:
    """Delete (as tombstones) every live row whose `column` points at a deleted record."""
    now = utcnow()
    changed = 0
    rows = db.scalars(
        select(model).where(
            model.user_id == user_id, column == record_id, model.deleted_at.is_(None)
        )
    )
    for row in rows:
        row.deleted_at = now
        touch(db, row, ["deleted_at"])
        changed += 1
    return changed


# --- Validation messages ---------------------------------------------------------------------


def describe_validation(exc: ValidationError) -> str:
    """The first problem, naming the field the way the app spells it (camelCase)."""
    errors = exc.errors()
    if not errors:
        return "Some fields aren't valid."
    first = errors[0]
    parts = [to_camel(p) if isinstance(p, str) else str(p) for p in first.get("loc", ())]
    message = str(first.get("msg", "is not valid")).removeprefix("Value error, ")
    return f"{'.'.join(parts)}: {message}" if parts else message


def invalid(exc: ValidationError) -> ApiError:
    return ApiError(422, "invalid_request", describe_validation(exc))
