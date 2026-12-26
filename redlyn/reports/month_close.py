"""Month close: the odometer photo on the 1st, and a frozen copy of the month's totals.

- On the 1st (00:05 in the user's time zone) the jobs package opens a monthClose for the month
  that just ended (`ensure_month_close`). The phone sees it by pull and asks for photos.
- `close_month` (POST /api/month-closes/{month}/close) saves one reading per car, freezes the
  month's totals and sets closedAt. Closing again replaces the readings and refreezes.
- `reopen_month` clears closedAt; the readings stay.
- Both sync to the phone: `monthClose` (the phone may edit `notes` by push, nothing else) and
  `monthCloseOdometer` (pull only).

Every write goes through syncing.touch()/merge(), so pull sees it.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..core import syncing
from ..core.errors import ApiError
from ..core.timestamps import format_utc
from ..models import Car, Document, MonthClose, MonthCloseOdometer, User, new_id
from .periods import Month, invalid, user_zone
from .service import month_snapshot

NOTES_MAX_LENGTH = 5000
MAX_READINGS = 50

_KEEP = object()
"""close_month(notes=_KEEP) leaves the notes alone (the request didn't send the key)."""


# Records as the phone sees them


def month_close_json(row: MonthClose) -> dict[str, Any]:
    return {
        "id": row.id,
        "month": row.month,
        "closedAt": format_utc(row.closed_at) if row.closed_at else None,
        # Frozen when the month is closed; null until the first close.
        "totals": row.totals or None,
        "notes": row.notes,
        "createdAt": format_utc(row.created_at),
        "updatedAt": format_utc(row.updated_at),
    }


def odometer_json(row: MonthCloseOdometer) -> dict[str, Any]:
    return {
        "id": row.id,
        "monthCloseId": row.month_close_id,
        "carId": row.car_id,
        "odometer": row.odometer,
        "photoDocumentId": row.photo_document_id,
        "measuredAt": format_utc(row.measured_at) if row.measured_at else None,
        "createdAt": format_utc(row.created_at),
        "updatedAt": format_utc(row.updated_at),
    }


def apply_month_close_push(
    db: Session, user: User, change: syncing.PushChange
) -> syncing.PushResult:
    """A push of type monthClose: only `notes` can change. Raises ApiError to reject it."""
    row = db.scalar(
        select(MonthClose).where(MonthClose.id == change.id, MonthClose.user_id == user.id)
    )
    if row is None or row.deleted_at is not None:
        raise ApiError(
            404,
            "not_found",
            "That month close doesn't exist. Redlyn opens one on the 1st of each month.",
        )
    if change.deleted:
        raise invalid("deleted: A month close can't be deleted. Reopen the month instead.")
    if "notes" not in change.fields:
        return syncing.PushResult.edited(row, [])  # everything else is the server's
    notes = change.fields["notes"]
    if notes is not None and not isinstance(notes, str):
        raise invalid("notes: Input should be a valid string")
    if notes is not None and len(notes) > NOTES_MAX_LENGTH:
        raise invalid(f"notes: Keep it under {NOTES_MAX_LENGTH:,} characters.")
    return syncing.PushResult.edited(
        row, syncing.merge(db, row, {"notes": notes}, change.updated_at)
    )


# Reading month closes


@dataclass
class MonthCloseView:
    row: MonthClose
    odometers: list[MonthCloseOdometer]

    def json(self) -> dict[str, Any]:
        return month_close_json(self.row) | {
            "odometers": [odometer_json(reading) for reading in self.odometers]
        }


def _odometers(db: Session, user_id: str, close_ids: list[str]) -> dict[str, list]:
    found: dict[str, list[MonthCloseOdometer]] = defaultdict(list)
    if not close_ids:
        return found
    rows = db.scalars(
        select(MonthCloseOdometer)
        .where(
            MonthCloseOdometer.user_id == user_id,
            MonthCloseOdometer.month_close_id.in_(close_ids),
            MonthCloseOdometer.deleted_at.is_(None),
        )
        .order_by(MonthCloseOdometer.created_at, MonthCloseOdometer.id)
    )
    for reading in rows:
        found[reading.month_close_id].append(reading)
    return found


def list_month_closes(db: Session, user_id: str, year: int | None = None) -> list[MonthCloseView]:
    """The user's month closes, newest month first."""
    stmt = select(MonthClose).where(MonthClose.user_id == user_id, MonthClose.deleted_at.is_(None))
    if year is not None:
        stmt = stmt.where(MonthClose.month.like(f"{year:04d}-%"))
    rows = list(db.scalars(stmt.order_by(MonthClose.month.desc())))
    readings = _odometers(db, user_id, [row.id for row in rows])
    return [MonthCloseView(row, readings.get(row.id, [])) for row in rows]


def _find(db: Session, user_id: str, month: Month) -> MonthClose | None:
    return db.scalar(
        select(MonthClose).where(MonthClose.user_id == user_id, MonthClose.month == month.key)
    )


def find_month_close(db: Session, user_id: str, month: Month) -> MonthCloseView | None:
    """One month's close with its readings, or None if it was never opened (or was deleted)."""
    row = _find(db, user_id, month)
    if row is None or row.deleted_at is not None:
        return None
    return view_of(db, row)


def view_of(db: Session, row: MonthClose) -> MonthCloseView:
    return MonthCloseView(row, _odometers(db, row.user_id, [row.id]).get(row.id, []))


# Writing


def ensure_month_close(
    db: Session, user_id: str, month: Month, now: datetime
) -> tuple[MonthClose, bool]:
    """The user's monthClose for `month`, opening one if there isn't one yet. Returns it and
    whether it was created. Call it before any other write in the transaction: if another
    request opens the same month at the same moment, this rolls back and uses theirs."""
    row = _find(db, user_id, month)
    if row is not None:
        if row.deleted_at is not None:  # nothing deletes month closes today; bring it back
            row.deleted_at = None
            row.updated_at = now
            syncing.touch(db, row, ["deleted_at", "month", "closed_at", "totals", "notes"], now)
        return row, False

    row = MonthClose(
        id=new_id(),
        user_id=user_id,
        month=month.key,
        closed_at=None,
        totals={},
        notes=None,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        row = _find(db, user_id, month)
        if row is None:
            raise
        return row, False
    syncing.touch(db, row, ["month", "closed_at", "totals", "notes"], now)
    return row, True


@dataclass(frozen=True)
class ReadingIn:
    car_id: str
    odometer: float
    photo_document_id: str | None = None
    measured_at: datetime | None = None


def close_month(
    db: Session,
    user: User,
    month: Month,
    readings: list[ReadingIn],
    *,
    now: datetime,
    notes: Any = _KEEP,
) -> MonthCloseView:
    """Close `month`: save the readings (replacing earlier ones), freeze its totals and set
    closedAt. 409 month_not_over until the month has ended in the user's time zone."""
    zone = user_zone(db, user.id)
    if not month.has_ended(now, zone):
        opens = month.next().first
        raise ApiError(
            409,
            "month_not_over",
            f"{month.label} isn't over yet. You can close it on {opens:%B} {opens.day}.",
        )
    if len(readings) > MAX_READINGS:
        raise invalid(f"odometers: Send at most {MAX_READINGS} readings.")
    car_ids = [reading.car_id for reading in readings]
    if len(set(car_ids)) != len(car_ids):
        raise invalid("odometers: Each car can have only one reading.")
    _check_cars(db, user.id, set(car_ids))
    _check_photos(db, user.id, {r.photo_document_id for r in readings if r.photo_document_id})

    row, _ = ensure_month_close(db, user.id, month, now)
    replace_readings(db, row, readings, now)

    row.totals = month_snapshot(db, user.id, month, zone)
    row.closed_at = now
    changed = ["closed_at", "totals"]
    if notes is not _KEEP and notes != row.notes:
        row.notes = notes
        changed.append("notes")
    row.updated_at = now
    syncing.touch(db, row, changed, now)
    db.commit()
    return view_of(db, row)


def reopen_month(db: Session, user: User, month: Month, *, now: datetime) -> MonthCloseView:
    row = _find(db, user.id, month)
    if row is None or row.deleted_at is not None:
        raise ApiError(404, "not_found", f"There's no month close for {month.label}.")
    if row.closed_at is not None:
        row.closed_at = None
        row.updated_at = now
        syncing.touch(db, row, ["closed_at"], now)
        db.commit()
    return view_of(db, row)


def _check_cars(db: Session, user_id: str, car_ids: set[str]) -> None:
    if not car_ids:
        return
    found = set(
        db.scalars(
            select(Car.id).where(
                Car.user_id == user_id, Car.id.in_(car_ids), Car.deleted_at.is_(None)
            )
        )
    )
    if found != car_ids:
        raise ApiError(404, "not_found", "That car isn't in your garage.")


def _check_photos(db: Session, user_id: str, document_ids: set[str]) -> None:
    if not document_ids:
        return
    found = set(
        db.scalars(
            select(Document.id).where(
                Document.user_id == user_id,
                Document.id.in_(document_ids),
                Document.deleted_at.is_(None),
            )
        )
    )
    if found != document_ids:
        raise ApiError(404, "not_found", "That odometer photo isn't one of your documents.")


def replace_readings(
    db: Session, row: MonthClose, readings: list[ReadingIn], now: datetime
) -> None:
    """Make the month's readings exactly `readings`, one row per car.

    A car's row is kept and updated in place (its id doesn't change). A car left out is
    deleted (a tombstone the phone pulls). A car that comes back after being left out gets its
    old row back, since (month close, car) is unique: pull sends it again as not deleted.
    """
    existing = {
        reading.car_id: reading
        for reading in db.scalars(
            select(MonthCloseOdometer).where(
                MonthCloseOdometer.user_id == row.user_id,
                MonthCloseOdometer.month_close_id == row.id,
            )
        )
    }
    wanted = {reading.car_id for reading in readings}
    for reading in readings:
        current = existing.get(reading.car_id)
        if current is None:
            current = MonthCloseOdometer(
                id=new_id(),
                user_id=row.user_id,
                month_close_id=row.id,
                car_id=reading.car_id,
                odometer=reading.odometer,
                photo_document_id=reading.photo_document_id,
                measured_at=reading.measured_at,
                created_at=now,
                updated_at=now,
            )
            db.add(current)
            syncing.touch(
                db,
                current,
                ["month_close_id", "car_id", "odometer", "photo_document_id", "measured_at"],
                now,
            )
            continue
        changed = []
        if current.deleted_at is not None:
            current.deleted_at = None
            changed += ["deleted_at", "month_close_id", "car_id"]
        if current.odometer != reading.odometer:
            current.odometer = reading.odometer
            changed.append("odometer")
        if current.photo_document_id != reading.photo_document_id:
            current.photo_document_id = reading.photo_document_id
            changed.append("photo_document_id")
        if current.measured_at != reading.measured_at:
            current.measured_at = reading.measured_at
            changed.append("measured_at")
        if changed:
            current.updated_at = now
            syncing.touch(db, current, changed, now)
    for car_id, current in existing.items():
        if car_id not in wanted and current.deleted_at is None:
            current.deleted_at = now
            current.updated_at = now
            syncing.touch(db, current, ["deleted_at"], now)
