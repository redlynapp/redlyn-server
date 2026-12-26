"""Splitting a trip in two at a stop (POST /api/trips/{id}/split, and the commute-stop rule)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, update
from sqlalchemy.orm import Session

from ..core import syncing
from ..core.errors import ApiError
from ..core.timestamps import utcnow
from ..models import Trip, TripPoint
from ..places.service import live_places, place_at, place_label
from .gaps import (
    added_miles,
    gaps_after,
    gaps_before,
    is_whole_drive_mark,
    split_whole_drive_mark,
)
from .points import route_miles, trip_points

# Every field a new trip gets, so the second part's whole record is stamped as one write.
_TRIP_FIELDS = (
    "car_id",
    "device_id",
    "started_at",
    "ended_at",
    "start_place_id",
    "start_address",
    "start_lat",
    "start_lon",
    "end_place_id",
    "end_address",
    "end_lat",
    "end_lon",
    "miles",
    "miles_source",
    "estimated_gaps",
    "tag",
    "tag_source",
    "tag_reason",
    "confidence",
    "status",
    "purpose",
    "notes",
    "manual",
    "start_trigger",
    "parent_trip_id",
)


@dataclass(frozen=True)
class SplitResult:
    first: Trip
    second: Trip
    created: bool  # False when this exact split had already been made (a retry)


def split_trip(
    db: Session,
    trip: Trip,
    *,
    at: datetime,
    new_trip_id: str,
    resume_at: datetime | None = None,
    keep_user_tag: bool = True,
    preserve_miles: bool = False,
    now: datetime | None = None,
) -> SplitResult:
    """Cut `trip` at `at`; the second part starts at `resume_at` (default `at`).

    - Points after resume_at move to the new trip; points between at and resume_at are dropped.
    - Each part's miles come from its own points when both have at least two and the route has
      all arrived; otherwise the original miles are split by time (the stop's share is dropped
      either way).
    - preserve_miles (a split the rules made at a known stop): the parts share the drive's own
      recorded miles, in the proportion measured above, so an automatic split never changes the
      drive's total. Once the whole route is in, both parts are marked `route` (worked out) so
      late points can't change them; before that they keep the drive's source and are measured
      again from their points as the rest of the route arrives.
    - The new trip copies the car, device and how it was measured, and points back with
      parentTripId. Both parts are untagged unless the original had a user tag (then both keep
      it). The caller sorts them.
    - `now` stamps the split's changes. A caller that goes on writing to the parts (the
      commute-stop split: miles, tags) passes the time it uses for those writes, so a second
      ticking over in between can't make its own later writes look older than the split's.
    """
    resume_at = resume_at or at
    existing = db.get(Trip, new_trip_id)
    if existing is not None:
        if (
            existing.user_id == trip.user_id
            and existing.parent_trip_id == trip.id
            and existing.deleted_at is None
        ):
            return SplitResult(trip, existing, created=False)
        raise ApiError(409, "conflict", "That newTripId is already used by another trip.")
    if not trip.started_at < at < trip.ended_at:
        raise ApiError(409, "conflict", "The split time has to be inside the trip.")
    if not at <= resume_at < trip.ended_at:
        raise ApiError(
            409, "conflict", "resumeAt has to be at or after the split time and before the end."
        )

    points = trip_points(db, trip.id)
    before = [p for p in points if p.ts <= at]
    after = [p for p in points if p.ts >= resume_at]
    # A filled gap goes with the part it's in; one the cut falls inside is lost, along with its
    # estimate, since neither part has both of its ends.
    first_gaps = gaps_before(trip.estimated_gaps, at)
    second_gaps = gaps_after(trip.estimated_gaps, resume_at)
    first_miles, second_miles, measured = _miles(trip, before, after, at, resume_at)
    if measured:
        first_miles += added_miles(first_gaps)
        second_miles += added_miles(second_gaps)
    if preserve_miles:
        # A split the rules made keeps the drive's recorded total: sparse GPS, or the time
        # spent at the stop, must not change it. The legs' lengths only set each part's share.
        both = first_miles + second_miles
        share = first_miles / both if both > 0 else 0.5
        first_miles = trip.miles * share
        second_miles = trip.miles - first_miles
    freeze = preserve_miles and measured
    if is_whole_drive_mark(trip.estimated_gaps):
        first_gaps, second_gaps = split_whole_drive_mark(
            trip.estimated_gaps,
            (trip.started_at, at, first_miles),
            (resume_at, trip.ended_at, second_miles),
        )

    now = now or utcnow()
    user_tag = keep_user_tag and trip.tag_source == "user"
    places = live_places(db, trip.user_id)

    second = Trip(id=new_trip_id, user_id=trip.user_id, field_clock={})
    second.car_id = trip.car_id
    second.device_id = trip.device_id
    second.started_at = resume_at
    second.ended_at = trip.ended_at
    _set_end(second, "start", after[0] if after else None, places)
    second.end_place_id = trip.end_place_id
    second.end_address = trip.end_address
    second.end_lat, second.end_lon = trip.end_lat, trip.end_lon
    second.miles = second_miles
    second.miles_source = "route" if freeze else trip.miles_source
    second.estimated_gaps = second_gaps or None
    if user_tag:
        second.tag, second.tag_source = trip.tag, trip.tag_source
        second.tag_reason, second.confidence = trip.tag_reason, trip.confidence
        second.purpose = trip.purpose
    else:
        second.tag = second.tag_source = second.tag_reason = second.confidence = None
        second.purpose = None
    second.status = "sorted" if second.tag else "needs_answer"
    second.notes = None
    second.manual = trip.manual
    second.start_trigger = None
    second.parent_trip_id = trip.id
    db.add(second)
    syncing.touch(db, second, _TRIP_FIELDS, now)

    first_values: dict[str, object] = {"ended_at": at, "miles": first_miles}
    if freeze:
        first_values["miles_source"] = "route"
    if trip.estimated_gaps:
        first_values["estimated_gaps"] = first_gaps or None
    end_point = before[-1] if before else None
    first_values.update(_end_values("end", end_point, places))
    changed = list(first_values)
    for name, value in first_values.items():
        setattr(trip, name, value)
    if not user_tag and trip.tag_source is not None:
        trip.tag = trip.tag_source = trip.tag_reason = trip.confidence = None
        trip.status = "needs_answer"
        changed.extend(syncing.TAG_FIELDS)
    syncing.touch(db, trip, changed, now)

    db.flush()
    db.execute(
        update(TripPoint)
        .where(TripPoint.trip_id == trip.id, TripPoint.ts >= resume_at)
        .values(trip_id=second.id)
    )
    db.execute(
        delete(TripPoint).where(
            TripPoint.trip_id == trip.id, TripPoint.ts > at, TripPoint.ts < resume_at
        )
    )
    return SplitResult(trip, second, created=True)


def _miles(
    trip: Trip,
    before: list[TripPoint],
    after: list[TripPoint],
    at: datetime,
    resume_at: datetime,
) -> tuple[float, float, bool]:
    """(first, second, measured): the parts' miles, and whether they came from the whole route
    (False: shared by time, because a part has too few points or the route isn't all in)."""
    first = route_miles(before)
    second = route_miles(after)
    if first is not None and second is not None and _route_is_in(trip, after):
        return first, second, True
    total = (trip.ended_at - trip.started_at).total_seconds()
    first_share = (at - trip.started_at).total_seconds() / total
    second_share = (trip.ended_at - resume_at).total_seconds() / total
    return trip.miles * first_share, trip.miles * second_share, False


ROUTE_END_SLACK = timedelta(minutes=2)
"""A drive's points have all arrived once the newest is this close to its end."""


def _route_is_in(trip: Trip, after: list[TripPoint]) -> bool:
    """Whether the drive's GPS points have all arrived. The phone sends a long drive's route in
    batches after the trip itself, oldest first, so a split (above all the commute-stop rule,
    which runs as soon as the trip lands) can see only the start of it. Measuring the parts from
    part of the route would freeze too few miles; until the route reaches the drive's end, the
    drive's own miles are shared by time instead, and each part is measured again from its
    points as the rest arrive."""
    return bool(after) and after[-1].ts >= trip.ended_at - ROUTE_END_SLACK


def _end_values(end: str, point: TripPoint | None, places: list) -> dict[str, object]:
    if point is None:
        return {
            f"{end}_lat": None,
            f"{end}_lon": None,
            f"{end}_place_id": None,
            f"{end}_address": None,
        }
    place = place_at(places, point.lat, point.lon)
    return {
        f"{end}_lat": point.lat,
        f"{end}_lon": point.lon,
        f"{end}_place_id": place.id if place else None,
        f"{end}_address": place_label(place) if place else None,
    }


def _set_end(trip: Trip, end: str, point: TripPoint | None, places: list) -> None:
    for name, value in _end_values(end, point, places).items():
        setattr(trip, name, value)
