"""Joining two trips into one (POST /api/trips/{id}/join), the inverse of a split.

Drive detection sometimes cuts one real drive in two (a phone call at a red light ends the
first; the second starts seconds later, a few meters on). Joining folds the later trip into the
earlier one and deletes it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session, aliased

from ..core import syncing
from ..core.errors import ApiError
from ..core.timestamps import utcnow
from ..driving.scrub import scrub_trip
from ..driving.units import distance_miles
from ..models import ImportTrip, Trip, TripPoint
from .records import MAX_TRIP_LENGTH, MAX_TRIP_MILES

TAG_NAMES = {"business": "Business", "commute": "Commute", "personal": "Personal"}


@dataclass(frozen=True)
class JoinResult:
    trip: Trip  # the joined trip (the one that started first; it keeps its id)
    removed_id: str  # the other trip, now deleted
    created: bool  # False when this exact join had already been made (a retry)
    resort: bool = False  # neither trip had a user tag: the caller sorts the joined trip


def join_trips(
    db: Session,
    a: Trip,
    b: Trip,
    *,
    keep_tag_from: str | None = None,
    now: datetime | None = None,
) -> JoinResult:
    """Fold two of a user's trips into one. `a` and `b` are the user's own rows (the caller
    checks the owner); either may be deleted only when this join was already made.

    - The survivor is the trip that starts first (then the one that ends first, then the lower
      id). It keeps its id; the other (the absorbed trip) is deleted like a pushed delete (a
      tombstone that keeps no location data), after its parentTripId is set to the survivor.
      Other trips' parent links aren't touched.
    - Times: the earlier start and the later end. The start (place, address, coordinates) comes
      from the trip that starts first, the end from the trip that ends last.
    - Points: the absorbed trip's points move to the survivor; a second the survivor already has
      keeps the survivor's point.
    - Miles: both trips' miles plus the straight line from the first trip's end to the second
      trip's start (when all four coordinates are known and the second starts at or after the
      first ends). milesSource: `manual` if either was, `gps` if both were, else `route`.
      estimatedGaps: both trips' (the joined miles include them).
    - carId: the survivor's, or the absorbed trip's when the survivor has none. deviceId,
      startTrigger and parentTripId stay the survivor's. manual: only if both were.
    - Tag and purpose: a user's tag is kept (the whole unit: tag, tagSource, tagReason,
      confidence), and a purpose that's set. Two different user tags, or two different
      purposes, are a `409 tag_conflict` unless `keep_tag_from` names the trip whose answer
      wins (its user tag if it has one, else the other's; its purpose if set, else the other's).
      With no user tag on either, the machine tag is cleared and `resort` asks the caller to
      sort the joined trip with the rules.
    - Notes: the survivor's, with the absorbed trip's added on a new line when they differ.
    - `409 conflict` for the same trip twice, or a joined drive over 7 days (or 10,000 miles).
    - A retry after the join was made (either id first) returns the same survivor, changing
      nothing. Any other deleted trip is a 404.
    - Every survivor field that changed is stamped at `now`, so pull sends the new version and
      later edits from the phone still merge by time. The caller begins the write and commits.
    """
    if keep_tag_from is not None and keep_tag_from not in (a.id, b.id):
        raise ApiError(422, "invalid_request", "keepTagFrom: must be one of the two trips' ids")
    if a.deleted_at is not None or b.deleted_at is not None:
        for survivor, absorbed in ((a, b), (b, a)):
            if survivor.deleted_at is None and join_survivor(db, absorbed) is survivor:
                return JoinResult(survivor, absorbed.id, created=False)
        raise ApiError(404, "not_found", "That trip doesn't exist.")
    if a.id == b.id:
        raise ApiError(409, "conflict", "That's the same trip twice. Choose two different drives.")
    # Imported drives have their own line, review and AI budget, and a drive cut in two by a phone
    # call isn't what they are. The app doesn't offer it.
    imported = select(ImportTrip.trip_id).where(ImportTrip.trip_id.in_((a.id, b.id))).limit(1)
    if db.scalar(imported) is not None:
        raise ApiError(409, "conflict", "Imported drives can't be joined.")

    survivor, absorbed = sorted((a, b), key=lambda t: (t.started_at, t.ended_at, t.id))
    last = absorbed if absorbed.ended_at > survivor.ended_at else survivor
    if last.ended_at - survivor.started_at > MAX_TRIP_LENGTH:
        raise ApiError(409, "conflict", "Joined, these drives would be more than 7 days long.")
    miles = survivor.miles + absorbed.miles + _connector_miles(survivor, absorbed)
    if miles > MAX_TRIP_MILES:
        raise ApiError(409, "conflict", "Joined, these drives would be over 10,000 miles.")

    keep = {survivor.id: survivor, absorbed.id: absorbed}.get(keep_tag_from or "")
    values = _tag_values(survivor, absorbed, keep)
    resort = "tag" not in values  # neither has a user tag: the rules sort the joined drive
    if resort:
        values.update(tag=None, tag_source=None, tag_reason=None, confidence=None)

    values.update(
        ended_at=last.ended_at,
        end_place_id=last.end_place_id,
        end_address=last.end_address,
        end_lat=last.end_lat,
        end_lon=last.end_lon,
        miles=miles,
        miles_source=_miles_source(survivor, absorbed),
        estimated_gaps=_estimated_gaps(survivor, absorbed),
        car_id=survivor.car_id or absorbed.car_id,
        manual=survivor.manual and absorbed.manual,
        notes=_notes(survivor.notes, absorbed.notes),
    )
    # The survivor starts first, so its start (and start fields) already are the joined start.
    now = now or utcnow()
    changed = [name for name, value in values.items() if getattr(survivor, name) != value]
    for name in changed:
        setattr(survivor, name, values[name])
    if any(name in syncing.TAG_FIELDS for name in changed):
        # A tag unit changes together.
        changed.extend(name for name in syncing.TAG_FIELDS if name not in changed)
    survivor.status = "sorted" if survivor.tag else "needs_answer"
    # The joined trip's tag is a user's or none, and AI's guess was about one half of it.
    survivor.ai_guess = None
    syncing.touch(db, survivor, changed, now)

    db.flush()
    duplicate = aliased(TripPoint)
    db.execute(
        delete(TripPoint).where(
            TripPoint.trip_id == absorbed.id,
            TripPoint.ts.in_(select(duplicate.ts).where(duplicate.trip_id == survivor.id)),
        )
    )
    db.execute(
        update(TripPoint).where(TripPoint.trip_id == absorbed.id).values(trip_id=survivor.id)
    )

    absorbed.parent_trip_id = survivor.id
    absorbed.deleted_at = now
    scrub_trip(db, absorbed)  # a tombstone keeps no addresses, text or GPS trail
    syncing.touch(db, absorbed, ["parent_trip_id", "deleted_at"], now)
    db.flush()
    return JoinResult(survivor, absorbed.id, created=True, resort=resort)


def join_survivor(db: Session, trip: Trip) -> Trip | None:
    """The live trip a join folded this deleted trip into, or None.

    A trip absorbed by a join is deleted, points at the survivor with parentTripId, and lies
    inside the survivor's time. (A split's deleted second part points at its first part too,
    but starts after it ends.) A survivor that was itself joined into another trip later is
    followed to the trip that holds the drive now.
    """
    seen = {trip.id}
    current = trip
    while current.deleted_at is not None and current.parent_trip_id not in (None, *seen):
        parent = db.get(Trip, current.parent_trip_id)
        if (
            parent is None
            or parent.user_id != trip.user_id
            or not (parent.started_at <= current.started_at and current.ended_at <= parent.ended_at)
        ):
            return None
        if parent.deleted_at is None:
            return parent
        seen.add(parent.id)
        current = parent
    return None


def _connector_miles(first: Trip, second: Trip) -> float:
    """The straight line across the gap between the two drives, when it can be measured."""
    ends = (first.end_lat, first.end_lon, second.start_lat, second.start_lon)
    if any(value is None for value in ends) or second.started_at < first.ended_at:
        return 0.0
    return distance_miles(*ends)  # type: ignore[arg-type]


def _estimated_gaps(first: Trip, second: Trip) -> list[dict[str, object]] | None:
    """Both drives' filled gaps: the joined miles are their miles added up, gaps included."""
    gaps = [*(first.estimated_gaps or ()), *(second.estimated_gaps or ())]
    return sorted(gaps, key=lambda gap: str(gap["startedAt"])) or None


def _miles_source(a: Trip, b: Trip) -> str:
    sources = {a.miles_source, b.miles_source}
    if "manual" in sources:
        return "manual"
    return "gps" if sources == {"gps"} else "route"


def _notes(kept: str | None, added: str | None) -> str | None:
    if not (added or "").strip() or added == kept:
        return kept
    if not (kept or "").strip():
        return added
    return f"{kept}\n{added}"


def _tag_values(survivor: Trip, absorbed: Trip, keep: Trip | None) -> dict[str, object]:
    """The joined trip's user tag unit and purpose (only the fields that come from one of the
    trips; a missing "tag" means neither trip has a user tag). Raises 409 tag_conflict when the
    trips disagree and `keep` doesn't say whose answer wins."""
    both = (survivor, absorbed)
    tags_differ = all(_user_tagged(t) for t in both) and survivor.tag != absorbed.tag
    purposes_differ = all(_purpose(t) for t in both) and _purpose(survivor) != _purpose(absorbed)
    if keep is None and (tags_differ or purposes_differ):
        raise ApiError(
            409, "tag_conflict", _conflict_message(survivor, absorbed, tags_differ, purposes_differ)
        )

    # Whose answer comes first: the trip the user chose, else the survivor.
    order = (keep, absorbed if keep is survivor else survivor) if keep is not None else both
    values: dict[str, object] = {}
    owner = next((t for t in order if _user_tagged(t)), None)
    if owner is not None:
        values.update(
            tag=owner.tag,
            tag_source=owner.tag_source,
            tag_reason=owner.tag_reason,
            confidence=owner.confidence,
        )
    source = next((t for t in order if _purpose(t)), survivor)
    values["purpose"] = source.purpose
    return values


def _user_tagged(trip: Trip) -> bool:
    return trip.tag_source == syncing.USER


def _purpose(trip: Trip) -> str:
    return (trip.purpose or "").strip()


def _conflict_message(
    survivor: Trip, absorbed: Trip, tags_differ: bool, purposes_differ: bool
) -> str:
    def tag(trip: Trip) -> str:
        return TAG_NAMES.get(trip.tag or "", "Needs an answer")

    parts = []
    if tags_differ:
        parts.append(f"answers ({tag(survivor)} and {tag(absorbed)})")
    if purposes_differ:
        parts.append(f'purposes ("{_purpose(survivor)}" and "{_purpose(absorbed)}")')
    return f"These drives have different {' and '.join(parts)}. Choose which one to keep."
