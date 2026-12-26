"""Reading trips, for this package's routes and for every other package.

Reports, the garage (odometer estimates, MPG), places, export and the Claude connector read
trips through these helpers, so "which trips count" is defined once: the user's own, not
deleted, placed in a range by when they started (callers turn local days into UTC bounds with
driving.zones.day_bounds). Nothing here writes.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Iterator
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import ColumnElement, Select, and_, func, or_, select
from sqlalchemy.orm import Session

from ..core.errors import ApiError
from ..core.timestamps import format_utc, parse_utc
from ..driving.paging import decode_cursor, encode_cursor
from ..models import Trip

TAGS = ("business", "commute", "personal")
Status = Literal["needs_answer", "sorted"]


def where(
    user_id: str,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    car_id: str | None = None,
    unknown_car: bool = False,
    tag: str | None = None,
    status: Status | None = None,
) -> list[ColumnElement[bool]]:
    """Conditions for the user's live trips that started in [start, end) (UTC), optionally one
    car (or `unknown_car`: no car), one tag, or one status. A tag the server doesn't know (from a
    newer app) still needs an answer, so it counts as `needs_answer`, never as sorted."""
    conditions: list[ColumnElement[bool]] = [Trip.user_id == user_id, Trip.deleted_at.is_(None)]
    if start is not None:
        conditions.append(Trip.started_at >= start)
    if end is not None:
        conditions.append(Trip.started_at < end)
    if unknown_car:
        conditions.append(Trip.car_id.is_(None))
    elif car_id is not None:
        conditions.append(Trip.car_id == car_id)
    if tag is not None:
        conditions.append(Trip.tag == tag)
    if status == "needs_answer":
        conditions.append(or_(Trip.tag.is_(None), Trip.tag.not_in(TAGS)))
    elif status == "sorted":
        conditions.append(Trip.tag.in_(TAGS))
    return conditions


def trips(db: Session, conditions: Iterable[ColumnElement[bool]]) -> list[Trip]:
    """Matching trips, oldest first (by start, then id)."""
    stmt = select(Trip).where(*conditions).order_by(Trip.started_at, Trip.id)
    return list(db.scalars(stmt))


def columns(db: Session, conditions: Iterable[ColumnElement[bool]], *cols: Any) -> Iterator[Any]:
    """Just some columns of the matching trips, oldest first (cheaper than whole rows)."""
    stmt = select(*cols).where(*conditions).order_by(Trip.started_at, Trip.id)
    yield from db.execute(stmt)


def page_newest_first(
    db: Session, conditions: Iterable[ColumnElement[bool]], *, limit: int, cursor: str | None
) -> tuple[list[Trip], str | None]:
    """One page of matching trips, newest first, and the cursor for the next page (or None).

    The cursor is the (startedAt, id) of the last trip on the page, so pages don't shift when
    trips are added or sorted in between."""
    stmt: Select[tuple[Trip]] = select(Trip).where(*conditions)
    if cursor is not None:
        started, last_id = _decode(cursor)
        stmt = stmt.where(
            or_(Trip.started_at < started, and_(Trip.started_at == started, Trip.id < last_id))
        )
    stmt = stmt.order_by(Trip.started_at.desc(), Trip.id.desc()).limit(limit + 1)
    rows = list(db.scalars(stmt))
    if len(rows) <= limit:
        return rows, None
    rows = rows[:limit]
    return rows, encode_cursor([format_utc(rows[-1].started_at), rows[-1].id])


def _decode(cursor: str) -> tuple[datetime, str]:
    started_text, last_id = decode_cursor(cursor, size=2)
    if not isinstance(started_text, str) or not isinstance(last_id, str):
        raise _bad_cursor()
    try:
        return parse_utc(started_text), last_id
    except ValueError:
        raise _bad_cursor() from None


def _bad_cursor() -> ApiError:
    return ApiError(422, "invalid_request", "cursor: That cursor isn't valid.")


def miles(db: Session, conditions: Iterable[ColumnElement[bool]]) -> float:
    """Total miles of the matching trips, summed at full precision."""
    return math.fsum(float(value or 0.0) for (value,) in columns(db, conditions, Trip.miles))


def car_miles(
    db: Session, user_id: str, car_id: str, start: datetime | None, end: datetime | None
) -> float:
    """Tracked miles for one car from trips that started in [start, end) (UTC; None = open)."""
    return miles(db, where(user_id, start=start, end=end, car_id=car_id))


def miles_by_car(
    db: Session, user_id: str, car_ids: Iterable[str]
) -> Iterator[tuple[str, datetime, float]]:
    """(car id, started at, miles) for every live trip of these cars, oldest first."""
    ids = set(car_ids)
    if not ids:
        return
    conditions = [*where(user_id), Trip.car_id.in_(ids)]
    for row in columns(db, conditions, Trip.car_id, Trip.started_at, Trip.miles):
        yield row.car_id, row.started_at, float(row.miles or 0.0)


def needs_answer(db: Session, user_id: str) -> tuple[int, float]:
    """Every trip still waiting for an answer (any date): how many, and their miles."""
    values = [
        float(value or 0.0)
        for (value,) in columns(db, where(user_id, status="needs_answer"), Trip.miles)
    ]
    return len(values), math.fsum(values)


def live_ids(user_id: str) -> Select[tuple[str]]:
    """A subquery of the user's live trip ids (for joining GPS points)."""
    return select(Trip.id).where(*where(user_id))


def count(db: Session, conditions: Iterable[ColumnElement[bool]]) -> int:
    return db.scalar(select(func.count()).select_from(Trip).where(*conditions)) or 0
