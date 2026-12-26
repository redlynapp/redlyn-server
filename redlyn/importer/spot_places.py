"""Review action "This is Home / Work / Daycare / a client..." on a spot of import endpoints.

The phone picks one of the user's places, or makes a new one first (at the spot's center when the
export had coordinates; otherwise it geocodes the spot's address with Apple Maps, or the user pins
it on the map, and the server sends addresses nowhere) and pushes it through sync. Then:

- the spot (a center and radius, or a hash of its street or name and area and a house-number
  range) is attached to the place, so later imports there link to it too
  (importer.spots.PlaceMatcher);
- every live imported trip, in any batch, with an unlinked end in the spot is linked to the
  place and sorted again by the rules (a commute through it waits on the review's card). A user's
  own answer is never changed, and nothing is sent to AI;
- one Undo (POST .../undo) puts all of it back: the links and tags of trips not changed again
  since, the attachment, and the place itself if it was made for this and hasn't changed.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.errors import ApiError
from ..core.syncing import PushChange, merge, touch
from ..core.timestamps import utcnow
from ..driving import pushing
from ..driving.pushing import not_found, soft_delete
from ..driving.scrub import unchanged_since
from ..driving.units import distance_m
from ..models import (
    ImportPlaceSpot,
    ImportTagAction,
    ImportTrip,
    Place,
    Trip,
    User,
    WorkSchedule,
    new_id,
)
from ..places.records import apply_place_push
from ..sorting.service import after_push, load_book, sort_with_rules
from ..trips import queries as trip_queries
from . import clusters, queries
from .schemas import AttachSpot
from .service import _TAG_STATE, _jsonable, next_seq, place_matcher
from .spots import Spot, parse

_LINKS = ("start_place_id", "end_place_id")
_LINK_STATE = (*_LINKS, *_TAG_STATE)
_PLACE_STATE = ("name", "kind", "lat", "lon", "radius_m", "address", "notes", "deleted_at")


def find_spot(db: Session, batch, spot_id: str) -> Spot:
    trips = queries.batch_trips(db, batch.user_id, batch.id)
    found = next((s for s in clusters.spot_index(trips).spots() if s.id(batch.id) == spot_id), None)
    if found is None:
        raise not_found("That spot changed or doesn't exist. Refresh the review.")
    return found


def in_spot(address: str | None, lat: float | None, lon: float | None, spot: Spot) -> bool:
    if spot.lat is not None:
        return (
            lat is not None
            and lon is not None
            and distance_m(lat, lon, spot.lat, spot.lon) <= spot.radius_m
        )
    if lat is not None and lon is not None:
        return False
    endpoint = parse(address)
    if endpoint is None or endpoint.area_key != spot.area_key:
        return False
    if spot.anchor is None:
        return endpoint.number is None
    return endpoint.number is not None and spot.lo <= endpoint.number <= spot.hi


def attach(db: Session, batch, spot_id: str, body: AttachSpot) -> dict:
    spot = find_spot(db, batch, spot_id)
    user_id = batch.user_id
    place = db.scalar(
        select(Place).where(
            Place.user_id == user_id, Place.id == body.place_id, Place.deleted_at.is_(None)
        )
    )
    if place is None:
        raise not_found("That place doesn't exist. Sync and try again.")
    same = db.scalars(
        select(ImportPlaceSpot).where(
            ImportPlaceSpot.user_id == user_id,
            ImportPlaceSpot.area_key == spot.area_key,
            ImportPlaceSpot.lo.is_(None) if spot.lo is None else ImportPlaceSpot.lo == spot.lo,
            ImportPlaceSpot.lat.is_(None) if spot.lat is None else ImportPlaceSpot.lat == spot.lat,
            ImportPlaceSpot.lon.is_(None) if spot.lon is None else ImportPlaceSpot.lon == spot.lon,
        )
    ).all()
    if any(a.place_id != place.id and a.place_id in queries.places(db, user_id) for a in same):
        raise ApiError(409, "conflict", "This spot is already one of your other places.")
    if any(a.place_id == place.id for a in same):
        return {
            "placeId": place.id,
            "linked": 0,
            "tripIds": [],
            "undoId": None,
            "needsWorkHours": False,
        }

    attachment = ImportPlaceSpot(
        id=new_id(),
        user_id=user_id,
        place_id=place.id,
        area_key=spot.area_key,
        lo=spot.lo,
        hi=spot.hi,
        lat=spot.lat,
        lon=spot.lon,
        radius_m=spot.radius_m,
    )
    db.add(attachment)
    db.flush()
    schedule, needs_hours = _cover_work_place(db, user_id, place)
    matcher = place_matcher(db, user_id)
    book = load_book(db, user_id)
    now = utcnow()
    changed: dict[str, dict] = {}
    already = 0  # recent drives a new place's circle already picked up when it synced
    for trip in _imported_trips(db, user_id):
        values = {}
        there = False
        for end in ("start", "end"):
            address = getattr(trip, f"{end}_address")
            lat, lon = getattr(trip, f"{end}_lat"), getattr(trip, f"{end}_lon")
            if getattr(trip, f"{end}_place_id") == place.id and in_spot(address, lat, lon, spot):
                there = True
                continue
            if (
                getattr(trip, f"{end}_place_id") is None
                and in_spot(address, lat, lon, spot)
                and matcher.match(address, lat, lon) == place.id
            ):
                values[f"{end}_place_id"] = place.id
        if not values:
            already += there
            continue
        before = _state(trip, _LINK_STATE)
        merge(db, trip, values, now)
        sort_with_rules(db, trip, book, reset=True, allow_split=False, pair=None)
        changed[trip.id] = {
            "before": before,
            "after": _state(trip, _LINK_STATE),
            "stamps": {name: (trip.field_clock or {}).get(name) for name in _LINKS},
        }
    action = ImportTagAction(
        id=new_id(),
        user_id=user_id,
        batch_id=batch.id,
        kind="place",
        cluster_id=spot_id,
        seq=next_seq(db, batch),
        tag="",
        trips=changed,
        rules={},
        place={
            "placeId": place.id,
            "spotId": attachment.id,
            "placeIsNew": body.place_is_new,
            "placeAfter": _state(place, _PLACE_STATE),
            "scheduleId": schedule.id if schedule else None,
        },
    )
    db.add(action)
    db.commit()
    return {
        "placeId": place.id,
        "linked": len(changed) + already,
        "tripIds": list(changed),
        "undoId": action.id,
        "needsWorkHours": needs_hours,
    }


def undo(db: Session, batch, action: ImportTagAction) -> dict:
    """Undo one "This is Home": called by service.undo_tag for the newest action."""
    now = utcnow()
    restored = kept = 0
    for trip_id, saved in action.trips.items():
        trip = db.scalar(select(Trip).where(Trip.user_id == batch.user_id, Trip.id == trip_id))
        if (
            trip is None
            or trip.deleted_at is not None
            or not unchanged_since(saved.get("after"), _state(trip, _LINK_STATE))
            or any((trip.field_clock or {}).get(k) != v for k, v in saved["stamps"].items())
        ):
            kept += 1
            continue
        for name in _LINK_STATE:
            setattr(trip, name, saved["before"].get(name))
        touch(db, trip, _LINK_STATE, now)
        restored += 1
    info = action.place or {}
    attachment = db.get(ImportPlaceSpot, info.get("spotId") or "")
    if attachment is not None and attachment.user_id == batch.user_id:
        db.delete(attachment)
    schedule = db.get(WorkSchedule, info.get("scheduleId") or "")
    if schedule is not None and schedule.user_id == batch.user_id:
        soft_delete(db, schedule)
    place_removed = False
    place = db.get(Place, info.get("placeId") or "")
    if (
        info.get("placeIsNew")
        and place is not None
        and place.user_id == batch.user_id
        and place.deleted_at is None
        and _state(place, _PLACE_STATE) == info.get("placeAfter")
    ):
        # Through the same path as a delete from the phone: its trips are unlinked and sorted
        # again, and rules for it (a commute stop) go with it.
        user = db.get(User, batch.user_id)
        with pushing.push_context() as ctx:
            apply_place_push(
                db, user, PushChange(type="place", id=place.id, updated_at=now, deleted=True)
            )
            ctx.keep_pending()
            after_push(db, user, ctx.effects, [])
        # The phone's re-link only looks at recent drives; imported ones can be years old.
        book = load_book(db, batch.user_id)
        for trip in _imported_trips(db, batch.user_id):
            ends = {
                f"{end}_place_id": None
                for end in ("start", "end")
                if getattr(trip, f"{end}_place_id") == place.id
            }
            if ends:
                merge(db, trip, ends, now)
                sort_with_rules(db, trip, book, reset=True, allow_split=False, pair=None)
        place_removed = True
    action.undone_at = now
    db.commit()
    return {"restored": restored, "rulesRestored": 0, "kept": kept, "placeRemoved": place_removed}


_SCHEDULE_FIELDS = (
    "label",
    "place_id",
    "weekday_mask",
    "start_time",
    "end_time",
    "timezone",
    "grace_minutes",
)


def _cover_work_place(db: Session, user_id: str, place: Place):
    """A spot named as another work place: the commute rule only reads schedules, and a schedule
    pointed at the first Work place doesn't cover a second. So the second gets the same hours (the
    user can change them in Settings). Returns (the new schedule or None, whether work hours
    are missing altogether)."""
    if place.kind != "work":
        return None, False
    schedules = db.scalars(
        select(WorkSchedule)
        .where(WorkSchedule.user_id == user_id, WorkSchedule.deleted_at.is_(None))
        .order_by(WorkSchedule.created_at, WorkSchedule.id)
    ).all()
    if not schedules:
        return None, True
    if any(s.place_id in (None, place.id) for s in schedules):
        return None, False
    first = schedules[0]
    copy = WorkSchedule(
        id=new_id(),
        user_id=user_id,
        label=place.name[:80],
        place_id=place.id,
        weekday_mask=first.weekday_mask,
        start_time=first.start_time,
        end_time=first.end_time,
        timezone=first.timezone,
        grace_minutes=first.grace_minutes,
        field_clock={},
    )
    db.add(copy)
    touch(db, copy, _SCHEDULE_FIELDS)
    db.flush()
    return copy, False


def _imported_trips(db: Session, user_id: str) -> list[Trip]:
    members = select(ImportTrip.trip_id).where(ImportTrip.user_id == user_id)
    return trip_queries.trips(db, [*trip_queries.where(user_id), Trip.id.in_(members)])


def _state(row, names) -> dict:
    return _jsonable({name: getattr(row, name) for name in names})
