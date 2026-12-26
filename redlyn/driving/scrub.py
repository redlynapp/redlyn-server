"""Deleted drives and places keep no location data.

A delete is a tombstone (the row stays so the delete can sync to every phone), but a tombstone
only needs its id, its owner, `deleted_at` and its change number. Everything that says where
someone was (addresses, coordinates, the GPS trail, the places it linked to) and the free text
(purpose, notes, the tag's reason) is cleared the moment it's deleted, so a deleted drive to a
clinic isn't still in the database and every backup. Columns that can't be empty (times, miles,
a place's name and position) are kept or zeroed.

Other tables hold copies: the undo records of import review and of "Sort the old ones" (a drive's
tag reason and purpose, a place as it was), the spots of an import attached to a place, the label
of work hours made for one, and an imported row that waited as a possible duplicate. A delete
empties those copies too, and an answered duplicate row keeps only its fingerprint. The cleanup
job runs scrub_tombstones() and scrub_copies() for what was deleted or answered before this was
in place. A drive that's kept is its own record: it still says where it went.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Collection

from sqlalchemy import delete, func, or_, select, text, update
from sqlalchemy.orm import Session

from ..core import syncing
from ..models import (
    ImportHeldRow,
    ImportPlaceSpot,
    ImportRoute,
    ImportTagAction,
    Place,
    SortingBatch,
    Trip,
    TripPoint,
    WorkSchedule,
)

TRIP_CLEARED = (
    "start_place_id",
    "start_address",
    "start_lat",
    "start_lon",
    "end_place_id",
    "end_address",
    "end_lat",
    "end_lon",
    "purpose",
    "notes",
    "tag_reason",
    "estimated_gaps",
)
PLACE_CLEARED = {"name": "", "lat": 0.0, "lon": 0.0, "address": None, "notes": None}
HELD_CLEARED = {
    "start_address": None,
    "end_address": None,
    "start_lat": None,
    "start_lon": None,
    "end_lat": None,
    "end_lon": None,
    "route": None,
    "route_points": None,
    "vehicle": "",
    "classification": "",
    "notes": None,
    "purpose": None,
}


def scrub_trip(db: Session, trip: Trip, *, undo: bool = True) -> None:
    """Clear a deleted trip's places, addresses, text and GPS points. `undo=False`: the caller
    empties the undo records itself, once for many trips (forget_trips_undo)."""
    for name in TRIP_CLEARED:
        setattr(trip, name, None)
    db.execute(delete(TripPoint).where(TripPoint.trip_id == trip.id))
    db.execute(delete(ImportRoute).where(ImportRoute.trip_id == trip.id))
    if undo:
        forget_trips_undo(db, trip.user_id, [trip.id])


# A deleted drive can't be put back, so an undo record keeps only that it had it: an empty entry,
# which Undo counts and leaves alone. In SQL, and once for all the drives of a push, so a big
# import's record isn't read into memory or written again for every drive deleted. An entry in a
# shape nothing here writes is left as it is.
_EMPTY_REVIEW_ENTRIES = text(
    """
    UPDATE import_tag_actions SET trips = (
        SELECT json_group_object(entry.key, json(
            CASE WHEN entry.key IN (SELECT value FROM json_each(:trip_ids)) THEN '{}'
                 WHEN entry.type IN ('object', 'array') THEN entry.value
                 ELSE json_quote(entry.value) END))
          FROM json_each(import_tag_actions.trips) AS entry
    )
    WHERE user_id = :user_id AND EXISTS (
        SELECT 1 FROM json_each(import_tag_actions.trips) AS entry
         WHERE entry.key IN (SELECT value FROM json_each(:trip_ids)) AND entry.value != '{}'
    )
    """
)
_SORTED_TRIP = "CASE WHEN entry.type = 'object' THEN json_extract(entry.value, '$.id') END"
_EMPTY_SORTED = f"json_object('id', {_SORTED_TRIP}, 'before', json('{{}}'), 'after', json('{{}}'))"
_HAS_SORTED_DATA = f"CASE WHEN entry.type = 'object' THEN json(entry.value) != {_EMPTY_SORTED} END"
_EMPTY_SORTING_ENTRIES = text(
    f"""
    UPDATE sorting_batches SET entries = (
        SELECT json_group_array(json(
            CASE WHEN {_SORTED_TRIP} IN (SELECT value FROM json_each(:trip_ids))
                 THEN {_EMPTY_SORTED}
                 WHEN entry.type IN ('object', 'array') THEN entry.value
                 ELSE json_quote(entry.value) END))
          FROM json_each(sorting_batches.entries) AS entry
    )
    WHERE user_id = :user_id AND EXISTS (
        SELECT 1 FROM json_each(sorting_batches.entries) AS entry
         WHERE {_SORTED_TRIP} IN (SELECT value FROM json_each(:trip_ids)) AND {_HAS_SORTED_DATA}
    )
    """
)
_DELETED_IN_UNDO = text(
    f"""
    SELECT trips.user_id, trips.id
      FROM import_tag_actions, json_each(import_tag_actions.trips) AS entry
      JOIN trips ON trips.id = entry.key
     WHERE trips.deleted_at IS NOT NULL AND entry.value != '{{}}'
    UNION
    SELECT trips.user_id, trips.id
      FROM sorting_batches, json_each(sorting_batches.entries) AS entry
      JOIN trips ON trips.id = {_SORTED_TRIP}
     WHERE trips.deleted_at IS NOT NULL AND {_HAS_SORTED_DATA}
    """
)


def forget_trips_undo(db: Session, user_id: str, trip_ids: Collection[str]) -> None:
    """Empty deleted drives' entries in the person's undo records."""
    if not trip_ids:
        return
    db.flush()
    which = {"user_id": user_id, "trip_ids": json.dumps(sorted(trip_ids))}
    db.execute(_EMPTY_REVIEW_ENTRIES, which)
    db.execute(_EMPTY_SORTING_ENTRIES, which)


def scrub_place(db: Session, place: Place) -> None:
    """Clear a deleted place's name, position, address and notes, and the copies of them: the
    import spots attached to it, what import review's Undo kept of it, its name on the work hours
    made for it, and its name in the reasons other undo records kept."""
    name = place.name
    for column, value in PLACE_CLEARED.items():
        setattr(place, column, value)
    db.flush()
    db.execute(
        delete(ImportPlaceSpot)
        .where(ImportPlaceSpot.place_id == place.id)
        .execution_options(synchronize_session=False)
    )
    _clear_hours_label(db, [place.id], name)
    _forget_places_undo(db, [place.id])
    _forget_name_undo(db, place.user_id, name)


# The drives "This is Home" linked can't go back once the place is gone (deleting it unlinked and
# sorted them again), so all that's left to keep is how many there were.
_EMPTY_PLACE_ACTIONS = text(
    """
    UPDATE import_tag_actions SET
        place = json_remove(place, '$.placeAfter'),
        trips = (SELECT json_group_object(entry.key, json('{}'))
                   FROM json_each(import_tag_actions.trips) AS entry)
    WHERE kind = 'place'
      AND json_extract(place, '$.placeId') IN (SELECT value FROM json_each(:place_ids))
      AND (json_type(place, '$.placeAfter') IS NOT NULL OR EXISTS (
           SELECT 1 FROM json_each(import_tag_actions.trips) AS entry WHERE entry.value != '{}'))
    """
)


def _forget_places_undo(db: Session, place_ids: Collection[str]) -> int:
    done = db.execute(_EMPTY_PLACE_ACTIONS, {"place_ids": json.dumps(list(place_ids))})
    return done.rowcount  # type: ignore[attr-defined]


def _clear_hours_label(db: Session, place_ids: Collection[str], name: str | None = None) -> int:
    """Work hours made for a workplace in import review are labelled with its name, and the label
    is shown on the phone and sent to AI. The hours stay; the phone learns the label is gone. A
    label the person typed themselves stays too."""
    given = select(
        func.substr(func.json_extract(ImportTagAction.place, "$.placeAfter.name"), 1, 80)
    ).where(
        ImportTagAction.kind == "place",
        func.json_extract(ImportTagAction.place, "$.scheduleId") == WorkSchedule.id,
    )
    named = [WorkSchedule.label.in_(given)]
    if name:
        named.append(WorkSchedule.label == name[:80])
    schedules = db.scalars(
        select(WorkSchedule).where(
            WorkSchedule.place_id.in_(place_ids), WorkSchedule.label.is_not(None), or_(*named)
        )
    ).all()
    for schedule in schedules:
        schedule.label = None
        if schedule.deleted_at is None:
            syncing.touch(db, schedule, ["label"])
    db.flush()
    return len(schedules)


def _forget_name_undo(db: Session, user_id: str, name: str) -> None:
    """A drive's reason can name the place ("Home → Clinic..."). Undo puts tags back without one."""
    if not name.strip():
        return
    named = re.compile(rf"(?<!\w){re.escape(name)}(?!\w)")
    spelled = {json.dumps(name)[1:-1], json.dumps(name, ensure_ascii=False)[1:-1]}
    for model, stored, reason in (
        (ImportTagAction, ImportTagAction.trips, "tag_reason"),
        (SortingBatch, SortingBatch.entries, "tagReason"),
    ):
        rows = db.scalars(
            select(model)
            .where(model.user_id == user_id, or_(*(func.instr(stored, s) > 0 for s in spelled)))
            .execution_options(populate_existing=True)
        ).all()
        for row in rows:
            kept = copy.deepcopy(getattr(row, stored.key))
            for entry in kept.values() if isinstance(kept, dict) else kept:
                for half in ("before", "after"):
                    state = entry.get(half) if isinstance(entry, dict) else None
                    if isinstance(state, dict) and named.search(str(state.get(reason) or "")):
                        del state[reason]
            setattr(row, stored.key, kept)
    db.flush()


def unchanged_since(saved: dict | None, now: dict) -> bool:
    """For Undo: whether a drive is still as an undo record's "after" left it. An emptied entry
    never is; a reason that named a deleted place is no longer there to compare."""
    return bool(saved) and all(now.get(name) == value for name, value in saved.items())


def scrub_held_row(row: ImportHeldRow) -> None:
    """An imported row the person added or skipped: its trip has the details, or nobody needs
    them. The fingerprint (source_key), times and miles stay, so a later file with the same row
    still knows it."""
    for name, value in HELD_CLEARED.items():
        setattr(row, name, value)


def scrub_copies(db: Session) -> int:
    """Clear the copies kept from before deletes and answers cleared them. Returns how many
    records it changed. The caller commits."""
    held = db.execute(
        update(ImportHeldRow)
        .where(
            ImportHeldRow.status != "held",
            or_(*(getattr(ImportHeldRow, k).is_distinct_from(v) for k, v in HELD_CLEARED.items())),
        )
        .values(HELD_CLEARED)
        .execution_options(synchronize_session=False)
    ).rowcount
    gone = list(db.scalars(select(Place.id).where(Place.deleted_at.is_not(None))))
    spots = db.execute(
        delete(ImportPlaceSpot)
        .where(ImportPlaceSpot.place_id.in_(select(Place.id).where(Place.deleted_at.is_not(None))))
        .execution_options(synchronize_session=False)
    ).rowcount
    labels = _clear_hours_label(db, gone)
    places = _forget_places_undo(db, gone)
    trips: dict[str, list[str]] = {}
    for user_id, trip_id in db.execute(_DELETED_IN_UNDO):
        trips.setdefault(user_id, []).append(trip_id)
    for user_id, trip_ids in trips.items():
        forget_trips_undo(db, user_id, trip_ids)
    return held + spots + labels + places + sum(map(len, trips.values()))


def scrub_tombstones(db: Session) -> int:
    """Scrub tombstones that still hold data (deleted before scrubbing on delete). Returns how
    many trips and places it cleared. The caller commits."""
    trip_has_data = or_(
        *(getattr(Trip, name).is_not(None) for name in TRIP_CLEARED),
        Trip.id.in_(select(TripPoint.trip_id)),
        Trip.id.in_(select(ImportRoute.trip_id)),
    )
    trip_ids = list(db.scalars(select(Trip.id).where(Trip.deleted_at.is_not(None), trip_has_data)))
    for start in range(0, len(trip_ids), 500):
        chunk = trip_ids[start : start + 500]
        db.execute(delete(TripPoint).where(TripPoint.trip_id.in_(chunk)))
        db.execute(delete(ImportRoute).where(ImportRoute.trip_id.in_(chunk)))
        db.execute(
            update(Trip).where(Trip.id.in_(chunk)).values({name: None for name in TRIP_CLEARED})
        )
    place_has_data = or_(
        Place.name != "",
        Place.lat != 0.0,
        Place.lon != 0.0,
        Place.address.is_not(None),
        Place.notes.is_not(None),
    )
    places = db.execute(
        update(Place).where(Place.deleted_at.is_not(None), place_has_data).values(PLACE_CLEARED)
    ).rowcount
    return len(trip_ids) + places
