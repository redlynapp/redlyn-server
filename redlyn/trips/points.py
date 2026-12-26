"""GPS points: taking them in from a push, reading a trip's route, and measuring it."""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic import Field, ValidationError, field_validator
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..core import syncing
from ..core.schema import UtcTimestamp
from ..core.timestamps import format_utc, utcnow
from ..driving.pushing import FieldsModel, UuidStr
from ..driving.units import distance_miles
from ..models import Trip, TripPoint
from .gaps import added_miles
from .join import join_survivor

log = logging.getLogger("redlyn.trips")

MAX_POINTS_PER_PUSH = 10_000
# Fixes this rough are skipped when measuring a route, if there are enough good ones.
MEASURE_MAX_ACCURACY_M = 100.0


class PointIn(FieldsModel):
    trip_id: UuidStr
    ts: UtcTimestamp
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    speed: float | None = None
    accuracy: float | None = None
    course: float | None = None
    altitude: float | None = Field(None, ge=-1000, le=20_000)

    @field_validator("speed")
    @classmethod
    def _speed(cls, value: float | None) -> float | None:
        # iOS reports -1 when it has no speed; that's "unknown", not an error.
        return None if value is None or value < 0 else value

    @field_validator("course")
    @classmethod
    def _course(cls, value: float | None) -> float | None:
        return None if value is None or value < 0 or value > 360 else value

    @field_validator("accuracy")
    @classmethod
    def _accuracy(cls, value: float | None) -> float | None:
        # A negative horizontal accuracy means iOS had no position at all.
        if value is not None and value < 0:
            raise ValueError("a negative accuracy means the fix has no position")
        return value


@dataclass
class PointsResult:
    accepted: int = 0
    duplicates: int = 0
    rejected: int = 0
    # Trips that received new points (after routing to split parts).
    trip_ids: set[str] = field(default_factory=set)

    def to_json(self) -> dict[str, int]:
        return {
            "accepted": self.accepted,
            "duplicates": self.duplicates,
            "rejected": self.rejected,
        }


def point_to_json(point: TripPoint) -> dict[str, Any]:
    return {
        "ts": format_utc(point.ts),
        "lat": point.lat,
        "lon": point.lon,
        "speed": point.speed,
        "accuracy": point.accuracy,
        "course": point.course,
        "altitude": point.altitude,
    }


def trip_points(db: Session, trip_id: str) -> list[TripPoint]:
    stmt = select(TripPoint).where(TripPoint.trip_id == trip_id).order_by(TripPoint.ts)
    return list(db.scalars(stmt))


def add_points(db: Session, user_id: str, raw_points: Sequence[Any]) -> PointsResult:
    """Store pushed points. Invalid points and points for trips that aren't this user's (or are
    deleted) are counted as rejected; a point already stored for that trip and second is a
    duplicate. Points for a trip that a join folded into another go to the joined trip, and
    points for a trip that has been split go to the part whose time covers them."""
    result = PointsResult()
    parsed: list[PointIn] = []
    for raw in raw_points:
        try:
            parsed.append(PointIn.model_validate(raw))
        except ValidationError:
            result.rejected += 1
    if not parsed:
        return result

    pushed_ids = {p.trip_id for p in parsed}
    trips = _live_trips(db, user_id, pushed_ids)
    joined = _joined_trips(db, user_id, pushed_ids - trips.keys())
    for survivor in joined.values():
        trips.setdefault(survivor.id, survivor)
    router = _SplitRouter(db, user_id, trips.values())
    wanted: dict[tuple[str, datetime], PointIn] = {}
    for point in parsed:
        trip_id = joined[point.trip_id].id if point.trip_id in joined else point.trip_id
        if trip_id not in trips:
            result.rejected += 1
            continue
        target = router.route(trip_id, point.ts)
        if target is None:
            # Inside the stop that a split cut out: dropped on purpose, like the split did.
            result.accepted += 1
            continue
        key = (target, point.ts)
        if key in wanted:
            result.duplicates += 1
            continue
        wanted[key] = point

    existing = _existing_keys(db, wanted.keys())
    for (trip_id, ts), point in wanted.items():
        if (trip_id, ts) in existing:
            result.duplicates += 1
            continue
        db.add(
            TripPoint(
                user_id=user_id,
                trip_id=trip_id,
                ts=ts,
                lat=point.lat,
                lon=point.lon,
                speed=point.speed,
                accuracy=point.accuracy,
                course=point.course,
                altitude=point.altitude,
            )
        )
        result.accepted += 1
        result.trip_ids.add(trip_id)
    db.flush()
    return result


def remeasure_split_parts(db: Session, user_id: str, trip_ids: Iterable[str]) -> None:
    """A part of a split trip owns its miles: when points reach it later (the phone was still
    sending the drive's route), measure it again from all of its points."""
    for trip_id in trip_ids:
        trip = db.get(Trip, trip_id)
        if trip is None or trip.user_id != user_id or trip.deleted_at is not None:
            continue
        if trip.parent_trip_id is None and not _has_children(db, user_id, trip):
            continue
        if trip.miles_source != "gps":
            # Worked out (a known stop's share of the drive) or typed in: not the points' job.
            continue
        if was_joined(db, user_id, trip):
            # A joined drive keeps the miles the join gave it, whichever trip it was before.
            continue
        miles = route_miles(trip_points(db, trip.id))
        if miles is None:
            continue
        # The points know a filled gap only as a straight line.
        miles += added_miles(trip.estimated_gaps)
        if miles != trip.miles:
            syncing.merge(db, trip, {"miles": miles}, utcnow())


def was_joined(db: Session, user_id: str, trip: Trip) -> bool:
    """Whether a join folded another drive into this one: a deleted trip pointing here, inside its
    time. (A split's deleted second part starts after this trip ends.)"""
    stmt = select(Trip.id).where(
        Trip.user_id == user_id,
        Trip.parent_trip_id == trip.id,
        Trip.deleted_at.is_not(None),
        Trip.started_at >= trip.started_at,
        Trip.ended_at <= trip.ended_at,
    )
    return db.scalar(stmt.limit(1)) is not None


def _has_children(db: Session, user_id: str, trip: Trip) -> bool:
    """Whether a split made a part from this trip. A trip a join folded into it (deleted, and
    inside its time) doesn't count: a joined drive keeps the miles the join gave it."""
    stmt = select(Trip.id).where(
        Trip.user_id == user_id,
        Trip.parent_trip_id == trip.id,
        or_(
            Trip.deleted_at.is_(None),
            Trip.started_at < trip.started_at,
            Trip.ended_at > trip.ended_at,
        ),
    )
    return db.scalar(stmt.limit(1)) is not None


def route_miles(points: Sequence[TripPoint]) -> float | None:
    """Miles along the points, oldest first; None with fewer than two usable points."""
    good = [p for p in points if p.accuracy is None or p.accuracy <= MEASURE_MAX_ACCURACY_M]
    usable = good if len(good) >= 2 else list(points)
    if len(usable) < 2:
        return None
    usable.sort(key=lambda p: p.ts)
    return sum(
        distance_miles(a.lat, a.lon, b.lat, b.lon) for a, b in zip(usable, usable[1:], strict=False)
    )


def split_family(db: Session, user_id: str, trip: Trip) -> list[Trip]:
    """Every live part of the trip this one was split from (or into), oldest start first.
    A trip that was never split is its own family of one."""
    root = trip
    seen = {trip.id}
    while root.parent_trip_id and root.parent_trip_id not in seen:
        parent = db.get(Trip, root.parent_trip_id)
        if parent is None or parent.user_id != user_id:
            break
        seen.add(parent.id)
        root = parent
    family = {root.id: root}
    frontier = [root.id]
    while frontier:
        children = db.scalars(
            select(Trip).where(Trip.user_id == user_id, Trip.parent_trip_id.in_(frontier))
        ).all()
        frontier = [c.id for c in children if c.id not in family]
        family.update({c.id: c for c in children})
    parts = [t for t in family.values() if t.deleted_at is None]
    return sorted(parts, key=lambda t: (t.started_at, t.id))


def _live_trips(db: Session, user_id: str, trip_ids: Iterable[str]) -> dict[str, Trip]:
    ids = list(trip_ids)
    rows: dict[str, Trip] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        stmt = select(Trip).where(
            Trip.user_id == user_id, Trip.id.in_(chunk), Trip.deleted_at.is_(None)
        )
        rows.update({t.id: t for t in db.scalars(stmt)})
    return rows


def _joined_trips(db: Session, user_id: str, trip_ids: Iterable[str]) -> dict[str, Trip]:
    """Deleted trips among these that a join folded into a live trip: id -> the joined trip."""
    ids = list(trip_ids)
    found: dict[str, Trip] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        stmt = select(Trip).where(
            Trip.user_id == user_id,
            Trip.id.in_(chunk),
            Trip.deleted_at.is_not(None),
            Trip.parent_trip_id.is_not(None),
        )
        for trip in db.scalars(stmt):
            survivor = join_survivor(db, trip)
            if survivor is not None:
                found[trip.id] = survivor
    return found


def _existing_keys(db: Session, keys: Iterable[tuple[str, datetime]]) -> set[tuple[str, datetime]]:
    by_trip: dict[str, list[datetime]] = defaultdict(list)
    for trip_id, ts in keys:
        by_trip[trip_id].append(ts)
    found: set[tuple[str, datetime]] = set()
    for trip_id, stamps in by_trip.items():
        stmt = select(TripPoint.ts).where(
            TripPoint.trip_id == trip_id,
            TripPoint.ts >= min(stamps),
            TripPoint.ts <= max(stamps),
        )
        found.update((trip_id, ts) for ts in db.scalars(stmt))
    return found


class _SplitRouter:
    """Sends a point pushed for a split trip to the part that covers its time."""

    def __init__(self, db: Session, user_id: str, trips: Iterable[Trip]) -> None:
        self._parts: dict[str, list[Trip]] = {}
        trips = list(trips)
        parents = {t.id for t in trips}
        with_children = (
            set(
                db.scalars(
                    select(Trip.parent_trip_id).where(
                        Trip.user_id == user_id, Trip.parent_trip_id.in_(parents)
                    )
                )
            )
            if parents
            else set()
        )
        for trip in trips:
            if trip.parent_trip_id is None and trip.id not in with_children:
                continue
            self._parts[trip.id] = split_family(db, user_id, trip)

    def route(self, trip_id: str, ts: datetime) -> str | None:
        parts = self._parts.get(trip_id)
        if not parts:
            return trip_id
        if ts < parts[0].started_at:
            return parts[0].id
        if ts > parts[-1].ended_at:
            return parts[-1].id
        for part in parts:
            if part.started_at <= ts <= part.ended_at:
                return part.id
        return None  # in a gap between parts
