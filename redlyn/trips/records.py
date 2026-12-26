"""The `trip` sync record type (docs/API.md, Record types: trip)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import Field
from sqlalchemy.orm import Session

from ..core import syncing
from ..core.access import chose_on_device
from ..core.schema import UtcTimestamp
from ..core.syncing import PushChange, PushResult
from ..core.timestamps import format_utc, utcnow
from ..driving import pushing
from ..driving.pushing import FieldsModel, UuidStr, get_own, invalid, not_found, parse_fields
from ..driving.scrub import scrub_trip
from ..models import Car, Place, Trip, User
from ..places.service import live_places, place_at
from .gaps import MAX_GAPS, GapIn, stored_gaps

Tag = Literal["business", "commute", "personal"]
TagSource = Literal["rule", "ai", "user", "calendar", "default"]
MilesSource = Literal["gps", "route", "manual"]
StartTrigger = Literal["motion", "car_audio", "visit", "manual"]

MAX_TRIP_MILES = 10_000.0
MAX_TRIP_LENGTH = timedelta(days=7)
EARLIEST_TRIP = datetime(2000, 1, 1, tzinfo=UTC)
LATEST_TRIP = datetime(2100, 1, 1, tzinfo=UTC)
TRIP_REQUIRED = ("started_at", "ended_at", "miles")
TAG_FIELDS = syncing.TAG_FIELDS

# A change to any of these can change how a trip sorts, so its machine tag is redone.
SORT_INPUTS = frozenset(
    {
        "started_at",
        "ended_at",
        "start_place_id",
        "end_place_id",
        "start_lat",
        "start_lon",
        "end_lat",
        "end_lon",
        "car_id",
    }
)


class TripFields(FieldsModel):
    car_id: UuidStr | None = None
    started_at: UtcTimestamp = None  # type: ignore[assignment]
    ended_at: UtcTimestamp = None  # type: ignore[assignment]
    start_place_id: UuidStr | None = None
    end_place_id: UuidStr | None = None
    start_address: str | None = Field(None, max_length=300)
    end_address: str | None = Field(None, max_length=300)
    start_lat: float | None = Field(None, ge=-90, le=90)
    start_lon: float | None = Field(None, ge=-180, le=180)
    end_lat: float | None = Field(None, ge=-90, le=90)
    end_lon: float | None = Field(None, ge=-180, le=180)
    miles: float = Field(None, ge=0, le=MAX_TRIP_MILES)
    miles_source: MilesSource = None  # type: ignore[assignment]
    estimated_gaps: list[GapIn] | None = Field(None, max_length=MAX_GAPS)
    tag: Tag | None = None
    tag_source: TagSource | None = None
    tag_reason: str | None = Field(None, max_length=500)
    confidence: float | None = Field(None, ge=0, le=1)
    purpose: str | None = Field(None, max_length=300)
    notes: str | None = Field(None, max_length=10_000)
    manual: bool = None  # type: ignore[assignment]
    start_trigger: StartTrigger | None = None


def trip_to_json(trip: Trip) -> dict[str, Any]:
    return {
        "id": trip.id,
        "carId": trip.car_id,
        "deviceId": trip.device_id,
        "startedAt": format_utc(trip.started_at),
        "endedAt": format_utc(trip.ended_at),
        "startPlaceId": trip.start_place_id,
        "startAddress": trip.start_address,
        "startLat": trip.start_lat,
        "startLon": trip.start_lon,
        "endPlaceId": trip.end_place_id,
        "endAddress": trip.end_address,
        "endLat": trip.end_lat,
        "endLon": trip.end_lon,
        "miles": trip.miles,
        "milesSource": trip.miles_source,
        "estimatedGaps": trip.estimated_gaps,
        "tag": trip.tag,
        "tagSource": trip.tag_source,
        "tagReason": trip.tag_reason,
        "confidence": trip.confidence,
        "status": trip.status,
        "purpose": trip.purpose,
        "notes": trip.notes,
        "manual": trip.manual,
        "startTrigger": trip.start_trigger,
        "parentTripId": trip.parent_trip_id,
        "createdAt": format_utc(trip.created_at),
        "updatedAt": format_utc(trip.updated_at),
    }


def apply_trip_push(db: Session, user: User, change: PushChange) -> PushResult:
    row = get_own(db, Trip, user.id, change.id)
    effects = pushing.effects()
    if change.deleted:
        if row is None:
            raise not_found()
        pushing.soft_delete(db, row)
        scrub_trip(db, row, undo=False)  # a tombstone keeps no addresses, text or GPS trail
        effects.trips_deleted.add(row.id)  # the push empties the undo records once, at the end
        return PushResult.deleted()

    values = parse_fields(TripFields, change.fields).sent()
    if "estimated_gaps" in values:
        values["estimated_gaps"] = stored_gaps(values["estimated_gaps"])
    if values.get("miles_source") == "manual":
        # Typed miles: none of it is an estimate any more, whatever the phone sent.
        values["estimated_gaps"] = None
    phone_judged = False
    if values.get("tag_source") == "ai" and chose_on_device(db, user.id):
        phone_judged = _take_phone_verdict(row, values)
    elif (
        values.get("tag_source") == "default"
        and row is None
        and values.get("tag")
        in (
            "personal",
            "commute",
        )
    ):
        # A drive arriving with a default tag it was given on the phone (a move from on-iPhone
        # mode, where the phone sorts): kept, under any sure rule, like a calendar match.
        values["confidence"] = None
    elif values.get("tag_source") in ("rule", "ai", "default"):
        # Only the server makes rule, AI and default tags. A phone sending one back is echoing the
        # server's own record, so the tag fields are ignored like other read-only fields.
        for name in TAG_FIELDS:
            values.pop(name, None)
    elif values.get("tag_source") == "calendar":
        _take_calendar_match(row, values)
    elif any(name in values for name in TAG_FIELDS):
        # The phone only ever answers as the user (docs/API.md, Conflict rules 2 and 3).
        values["tag_source"] = "user"
    pushing.require_owned(db, Car, user.id, values.get("car_id"), "carId")
    pushing.require_owned(db, Place, user.id, values.get("start_place_id"), "startPlaceId")
    pushing.require_owned(db, Place, user.id, values.get("end_place_id"), "endPlaceId")

    created = row is None
    if created:
        missing = [name for name in TRIP_REQUIRED if values.get(name) is None]
        if missing:
            raise invalid(f"{_camel(missing[0])}: Field required")
        row = Trip(
            id=change.id,
            user_id=user.id,
            device_id=change.device_id,
            miles_source="gps",
            manual=False,
            status="needs_answer",
            field_clock={},
        )
        db.add(row)
    before = (row.tag, row.tag_source)
    inputs_before = {name: getattr(row, name) for name in SORT_INPUTS}

    applied = set(syncing.merge(db, row, values, change.updated_at))
    if row.ended_at < row.started_at:
        raise invalid("endedAt: must be at or after startedAt")
    if row.ended_at - row.started_at > MAX_TRIP_LENGTH:
        # A drive is hours, not weeks: a span this long is a broken clock, and sorting it
        # would walk every day of it with the database locked.
        raise invalid("endedAt: a trip can be at most 7 days long")
    if not (row.started_at >= EARLIEST_TRIP and row.ended_at <= LATEST_TRIP):
        raise invalid("startedAt: must be between 2000 and 2100")
    # merge() applies a field whose time ties the stored one even when the value is the same
    # (a retried create, an edit sent twice). Only a sort input whose value really changed
    # means the trip has to be sorted again from scratch (and Claude asked again).
    moved = {name for name in SORT_INPUTS if getattr(row, name) != inputs_before[name]}
    applied |= _link_places(db, user.id, row, values, moved, created)
    moved |= {name for name in SORT_INPUTS if getattr(row, name) != inputs_before[name]}

    if phone_judged and "tag_source" in applied:
        # Whatever the AI guessed here before, this is what counts now, and it's judged against
        # the person's bar and the rules like a tag made here.
        row.ai_guess = None
        effects.trips_to_sort.setdefault(row.id, False)
        effects.fresh_trips.add(row.id)
    if "tag_source" in applied and row.tag_source == "calendar" and row.tag is not None:
        # A match that came after the drive (over a default, say) is checked like one that came
        # with it: a place, rule or spot that knows better takes it back (engine.calendar_may_tag),
        # and the drive gets the sort it would have had (the default, if it had one before).
        effects.trips_to_sort.setdefault(row.id, False)
        effects.fresh_trips.add(row.id)
    if "tag" in applied and row.tag_source == "user" and (row.tag, row.tag_source) != before:
        effects.user_tagged.setdefault(row.id, before)
    if created or moved:
        effects.trips_to_sort[row.id] = effects.trips_to_sort.get(row.id, False) or not created
        effects.fresh_trips.add(row.id)
    elif {"start_address", "end_address"} & applied and (
        row.tag_source in (None, "default")
        or (row.tag_source == "rule" and (row.tag_reason or "").startswith(SPOT_REASON))
    ):
        # An address that came after the drive (Maps was slow): a default or a spot history tag
        # is checked again (a Home Depot by name), and AI gets the look it would have had.
        effects.trips_to_sort.setdefault(row.id, False)
        effects.fresh_trips.add(row.id)
    return PushResult.created(row) if created else PushResult.edited(row, applied)


SPOT_REASON = "You've called drives here "
"""sorting.engine.SPOT_REASON (that package imports this one): how a spot history tag's reason
begins. tests/test_quiet_sorting.py keeps the two the same."""


def _take_phone_verdict(row: Trip | None, values: dict[str, Any]) -> bool:
    """What Apple Intelligence on the phone made of a drive, for an account that chose it (docs/
    API.md, Sorting). Under the person's answer and a sure rule, like a calendar match; otherwise
    the tag fields are ignored like read-only ones. Returns whether it was taken. No tag and no
    confidence means the model looked and said nothing: kept, so the phone doesn't ask it again
    until the drive changes, which clears it like any machine tag."""
    settled = row is not None and (
        row.tag_source == "user" or (row.tag_source == "rule" and row.tag is not None)
    )
    if settled or (values.get("confidence") is None and values.get("tag") is not None):
        for name in TAG_FIELDS:
            values.pop(name, None)
        return False
    return True


def _take_calendar_match(row: Trip | None, values: dict[str, Any]) -> None:
    """A sure calendar match from the phone (docs/API.md, Sorting). The matching runs on the phone,
    so unlike rule and AI tags this one arrives by push. It's a suggestion: it can say Business, or
    be taken back when the drive went on, and it never replaces the person's answer or a tag a rule
    or the AI already gave. A default tag isn't settled: a sure Work match outranks it. Otherwise
    the tag fields are ignored like read-only ones. Sorting checks the match again right after
    (engine.calendar_may_tag) and takes it back when a place, rule or spot says otherwise."""
    tag = values.get("tag")
    settled = (
        row is not None
        and row.tag_source not in ("calendar", "default")
        and (row.tag is not None or row.tag_source == "user")
    )
    if tag not in ("business", None) or settled:
        for name in TAG_FIELDS:
            values.pop(name, None)
    elif tag is None:
        values.update(tag_source=None, tag_reason=None, confidence=None)


def _link_places(
    db: Session,
    user_id: str,
    trip: Trip,
    sent: dict[str, Any],
    applied: set[str],
    created: bool,
) -> set[str]:
    """Link a start or end to the saved place it's inside, unless the phone said which.

    Server-made, so it's stamped now. Returns the fields it changed.
    """
    linked: dict[str, str | None] = {}
    places: list[Place] | None = None
    for end in ("start", "end"):
        if f"{end}_place_id" in sent:
            continue
        moved = {f"{end}_lat", f"{end}_lon"} & applied
        if not (created or moved):
            continue
        if places is None:
            places = live_places(db, user_id)
        place = place_at(places, getattr(trip, f"{end}_lat"), getattr(trip, f"{end}_lon"))
        place_id = place.id if place else None
        if place_id != getattr(trip, f"{end}_place_id"):
            linked[f"{end}_place_id"] = place_id
    if not linked:
        return set()
    return set(syncing.merge(db, trip, linked, utcnow()))


def _camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(part.title() for part in rest)
