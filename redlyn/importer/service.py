"""Create trips in short chunks, reuse the sorting engine, and teach from cluster answers."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..core.config import Settings
from ..core.errors import ApiError
from ..core.syncing import merge, touch
from ..core.timestamps import format_utc, parse_utc, utcnow
from ..driving.pushing import begin_write, not_found, soft_delete
from ..driving.scrub import scrub_held_row, unchanged_since
from ..driving.zones import user_zone
from ..models import (
    Car,
    ImportBatch,
    ImportHeldRow,
    ImportPlaceSpot,
    ImportRoute,
    ImportRouteRule,
    ImportTagAction,
    ImportTrip,
    SortingRule,
    Trip,
    User,
    new_id,
)
from ..sorting.service import learn_from_answers, load_book, sort_with_rules
from ..trips import queries as trip_queries
from ..trips.gaps import whole_drive_estimate
from . import clusters, held, queries
from .matching import CarNames, DedupeIndex, is_loop, normalize, route_key, source_key
from .parsing import ParsedFile, ParsedTrip, parse_csv
from .schemas import TagCluster
from .spots import PlaceMatcher

CHUNK_ROWS = 500
"""Rows saved per write transaction. Each chunk holds SQLite's single write lock for a moment
only, so the phone's sync, sign-ins, the push worker and jobs keep working during an import."""


def create_import(
    db: Session,
    user: User,
    settings: Settings,
    data: bytes,
    source: str,
    column_map: dict[str, str],
    cap_micros: int | None,
) -> tuple[ImportBatch, bool, bool]:
    """Returns (batch, created, finished): created is False for a file already imported;
    finished is True when this call saved the batch's last rows (so its AI sorting can start).

    The file is claimed in one short transaction; rows then go in, in order of time, in chunks
    of CHUNK_ROWS, each under its own short lock with duplicates checked again against what's
    saved by then. If the server stops part way, uploading the same file again carries on from
    the last saved chunk (the batch's processedRows).
    """
    digest = hashlib.sha256(data).hexdigest()
    tz = user_zone(db, user.id)
    parsed = parse_csv(data, tz, column_map)  # a bad file makes no batch at all

    begin_write(db, user.id)  # serialize file claims, including concurrent uploads
    batch = db.scalar(
        select(ImportBatch).where(ImportBatch.user_id == user.id, ImportBatch.sha256 == digest)
    )
    created = batch is None
    if created:
        batch = ImportBatch(
            id=new_id(),
            user_id=user.id,
            sha256=digest,
            source=source,
            timezone=tz.key,
            status="importing" if parsed.trips else "sorting",
            total_rows=parsed.total_rows,
            processed_rows=len(parsed.errors),
            errors=parsed.errors,
            column_map=parsed.column_map,
            ai_cap_micros=min(
                settings.import_ai_cost_cap_micros,
                cap_micros if cap_micros is not None else settings.import_ai_cost_cap_micros,
            ),
            imported=0,
            duplicates=0,
            held=0,
        )
        db.add(batch)
    batch_id = batch.id
    db.commit()
    if batch.status != "importing":
        return batch, created, created
    if batch.timezone != tz.key:  # carrying on after the user's time zone changed
        parsed = parse_csv(data, ZoneInfo(batch.timezone), column_map)
    trips = sorted(parsed.trips, key=lambda t: (t.started_at, t.ended_at, t.row_number))

    context = _Context(db, user.id, ZoneInfo(batch.timezone))
    outcome: bool | None = False
    while outcome is False:
        outcome = _import_chunk(db, user.id, batch_id, parsed, trips, context)
    batch = queries.get_batch(db, user.id, batch_id)
    return batch, created, outcome is True


class _Context:
    """What every chunk reuses: names to match and the rules to sort with (read once)."""

    def __init__(self, db: Session, user_id: str, tz: ZoneInfo) -> None:
        self.tz = tz
        self.places = place_matcher(db, user_id)
        cars = db.scalars(select(Car).where(Car.user_id == user_id, Car.deleted_at.is_(None)))
        self.cars = CarNames(cars)
        self.book = load_book(db, user_id)
        self.learned = list(
            db.scalars(select(ImportRouteRule).where(ImportRouteRule.user_id == user_id))
        )


def _import_chunk(
    db: Session,
    user_id: str,
    batch_id: str,
    parsed: ParsedFile,
    rows: list[ParsedTrip],
    context: _Context,
) -> bool | None:
    """Save the next chunk. True when this call finished the batch, None when another request
    did, False when rows are left."""
    begin_write(db, user_id)
    batch = db.scalar(
        select(ImportBatch)
        .where(ImportBatch.user_id == user_id, ImportBatch.id == batch_id)
        .execution_options(populate_existing=True)
    )
    if batch is None or batch.status != "importing":
        db.rollback()
        return None
    done = batch.processed_rows - len(parsed.errors)
    chunk = rows[done : done + CHUNK_ROWS]
    if chunk:
        _save_rows(db, user_id, batch, chunk, context)
        batch.processed_rows += len(chunk)
    if batch.processed_rows >= batch.total_rows:
        batch.status = "sorting"
        db.commit()
        return True
    db.commit()
    return False


def _save_rows(
    db: Session, user_id: str, batch: ImportBatch, chunk: list[ParsedTrip], context: _Context
) -> None:
    keys = {source_key(item): item for item in chunk}
    seen = set(
        db.scalars(
            select(ImportTrip.source_key).where(
                ImportTrip.user_id == user_id, ImportTrip.source_key.in_(keys)
            )
        )
    ) | set(
        db.scalars(
            select(ImportHeldRow.source_key).where(
                ImportHeldRow.user_id == user_id, ImportHeldRow.source_key.in_(keys)
            )
        )
    )
    answered: list[Trip] = []
    index = DedupeIndex()
    lo = min(t.started_at for t in chunk)
    hi = max(t.ended_at for t in chunk)
    for trip in trip_queries.trips(
        db, [*trip_queries.where(user_id), Trip.started_at <= hi, Trip.ended_at >= lo]
    ):
        index.add(trip)
    for item in chunk:
        key = source_key(item)
        if key in seen:
            batch.duplicates += 1
            continue
        seen.add(key)
        verdict = index.match(item)
        if verdict.kind == "duplicate":
            batch.duplicates += 1
            continue
        if verdict.kind == "possible":
            db.add(
                ImportHeldRow(
                    id=new_id(),
                    user_id=user_id,
                    batch_id=batch.id,
                    row_number=item.row_number,
                    source_key=key,
                    started_at=item.started_at,
                    ended_at=item.ended_at,
                    miles=item.miles,
                    start_address=item.start_address,
                    end_address=item.end_address,
                    start_lat=item.start_lat,
                    start_lon=item.start_lon,
                    end_lat=item.end_lat,
                    end_lon=item.end_lon,
                    route=item.route,
                    route_points=item.route_points,
                    vehicle=item.vehicle,
                    classification=item.classification,
                    notes=item.notes,
                    purpose=item.purpose,
                    miles_source=item.miles_source,
                    estimated_miles=item.estimated_miles,
                    matches=list(verdict.matches),
                    status="held",
                )
            )
            batch.held += 1
            continue
        trip = _new_trip(db, user_id, batch, item, key, context)
        index.add(trip)
        batch.imported += 1
        if trip.tag is not None:
            answered.append(trip)
    _learn_from_file(db, user_id, answered)


def _learn_from_file(db: Session, user_id: str, answered: list[Trip]) -> None:
    """A tag in the file is the user's answer, so it teaches the ordinary saved-place route rules,
    oldest first, like an answer on the phone: they read answers on the same route, with the usual
    confidence ladder, and later drives benefit. Rows on routes without two saved places teach
    nothing: nothing is learned for them that a live drive could use. A row seen before isn't
    here (it was skipped as a duplicate), so uploading a file again doesn't teach twice."""
    if not answered:
        return
    db.flush()
    answered.sort(key=lambda t: (t.started_at, t.id))
    learn_from_answers(db, user_id, {t.id: (None, None) for t in answered}, load_book(db, user_id))


def _new_trip(db, user_id, batch, item, key, context: _Context, *, ai: bool = True) -> Trip:
    classification = normalize(item.classification)
    # Everlance "Work" may be a W-2 job. Only exact Redlyn categories are trusted.
    tag = classification if classification in ("business", "personal", "commute") else None
    notes = item.notes
    if item.classification and tag is None and classification != "unclassified":
        notes = "\n".join(filter(None, [notes, f"Imported classification: {item.classification}"]))
    car_id = context.cars.get(item.vehicle)
    if item.vehicle and car_id is None:
        notes = "\n".join(filter(None, [notes, f"Imported vehicle: {item.vehicle}"]))
    trip = Trip(
        id=new_id(),
        user_id=user_id,
        started_at=item.started_at,
        ended_at=item.ended_at,
        start_address=item.start_address,
        end_address=item.end_address,
        start_lat=item.start_lat,
        start_lon=item.start_lon,
        end_lat=item.end_lat,
        end_lon=item.end_lon,
        start_place_id=context.places.match(item.start_address, item.start_lat, item.start_lon),
        end_place_id=context.places.match(item.end_address, item.end_lat, item.end_lon),
        miles=item.miles,
        miles_source=item.miles_source or "manual",
        estimated_gaps=whole_drive_estimate(item.started_at, item.ended_at, item.estimated_miles),
        car_id=car_id,
        notes=notes,
        purpose=item.purpose,
        manual=True,
        tag=tag,
        tag_source="user" if tag else None,
        tag_reason="Classification from the imported CSV." if tag else None,
        status="sorted" if tag else "needs_answer",
        field_clock={},
    )
    db.add(trip)
    touch(db, trip, _TRIP_FIELDS)
    member = ImportTrip(
        trip_id=trip.id,
        user_id=user_id,
        batch_id=batch.id,
        row_number=item.row_number,
        commute_declined=False,
        source_key=key,
    )
    outcome = sort_with_rules(
        db, trip, context.book, allow_split=False, pair=None, import_row=member
    )
    if outcome.needs_ai and trip.tag is None:
        _sort_address_rule(db, trip, context.learned, context.tz, context.book.ask_below)
    member.ai_pending = ai and outcome.needs_ai and trip.tag is None
    db.add(member)
    if item.route:
        db.add(
            ImportRoute(
                trip_id=trip.id,
                user_id=user_id,
                polyline=item.route,
                points=item.route_points or 0,
            )
        )
    return trip


_TRIP_FIELDS = (
    "started_at",
    "ended_at",
    "start_address",
    "end_address",
    "start_lat",
    "start_lon",
    "end_lat",
    "end_lon",
    "start_place_id",
    "end_place_id",
    "miles",
    "miles_source",
    "estimated_gaps",
    "car_id",
    "notes",
    "purpose",
    "manual",
    "tag",
    "tag_source",
    "tag_reason",
    "confidence",
    "status",
)


def place_matcher(db: Session, user_id: str) -> PlaceMatcher:
    """Saved places by name, address, nearby address (importer.spots) and review spots."""
    places = queries.places(db, user_id)
    attached = db.scalars(select(ImportPlaceSpot).where(ImportPlaceSpot.user_id == user_id))
    return PlaceMatcher(places.values(), [a for a in attached if a.place_id in places])


def _sort_address_rule(db, trip, rules, tz, ask_below):
    key = route_key(trip)
    if key is None or is_loop(trip):
        return
    minute = clusters.minute(trip, tz)
    matches = [
        r
        for r in rules
        if r.route_key == key
        and r.timezone == tz.key
        and r.day_kind == clusters.day_kind(trip, tz)
        and r.start_minute <= minute <= r.end_minute
        and r.min_miles <= trip.miles <= r.max_miles
    ]
    tags = {r.tag for r in matches}
    if len(tags) == 1:
        merge(
            db,
            trip,
            {
                "tag": tags.pop() if ask_below <= 0.99 else None,
                "tag_source": "rule",
                "tag_reason": "Matches a route you tagged in import review.",
                "confidence": 0.99,
            },
            utcnow(),
        )


def batch_json(db: Session, batch: ImportBatch) -> dict:
    trips = queries.batch_trips(db, batch.user_id, batch.id)
    return {
        "id": batch.id,
        "source": batch.source,
        "status": batch.status,
        "timezone": batch.timezone,
        "totalRows": batch.total_rows,
        "processedRows": batch.processed_rows,
        "imported": batch.imported,
        "duplicates": batch.duplicates,
        "possibleDuplicates": batch.held,
        "errorCount": len(batch.errors),
        "errors": batch.errors,
        "columnMap": batch.column_map,
        "needsAnswer": sum(t.tag is None for t in trips),
        "ai": {
            "capUsd": batch.ai_cap_micros / 1_000_000,
            "reservedUsd": batch.ai_reserved_micros / 1_000_000,
            "spentUsd": batch.ai_spent_micros / 1_000_000,
            "processedTrips": batch.ai_processed,
            "calls": batch.ai_calls,
            "stopReason": batch.ai_stop_reason,
        },
        "createdAt": format_utc(batch.created_at),
        "updatedAt": format_utc(batch.updated_at),
    }


# --- Possible duplicates ---------------------------------------------------------------------


def held_json(db: Session, row: ImportHeldRow) -> dict:
    matches = (
        trip_queries.trips(db, [*trip_queries.where(row.user_id), Trip.id.in_(row.matches)])
        if row.matches
        else []
    )
    return {
        "id": row.id,
        "row": row.row_number,
        "status": row.status,
        "startedAt": format_utc(row.started_at),
        "endedAt": format_utc(row.ended_at),
        "miles": row.miles,
        "startAddress": row.start_address,
        "endAddress": row.end_address,
        "vehicle": row.vehicle or None,
        "classification": row.classification or None,
        "tripId": row.trip_id,
        "matches": [
            {
                "id": t.id,
                "startedAt": format_utc(t.started_at),
                "endedAt": format_utc(t.ended_at),
                "miles": t.miles,
                "startAddress": t.start_address,
                "endAddress": t.end_address,
                "tag": t.tag,
            }
            for t in sorted(matches, key=lambda t: (t.started_at, t.id))
        ],
    }


def held_row(db: Session, batch: ImportBatch, row_id: str) -> ImportHeldRow:
    row = db.scalar(
        select(ImportHeldRow).where(
            ImportHeldRow.user_id == batch.user_id,
            ImportHeldRow.batch_id == batch.id,
            ImportHeldRow.id == row_id,
        )
    )
    if row is None:
        raise not_found("That row isn't waiting in this import.")
    return row


def resolve_held(db: Session, batch: ImportBatch, row: ImportHeldRow, action: str) -> bool:
    """Add the row as a trip, or skip it for good. Returns whether a trip was added. Repeating
    the same choice is a no-op; changing it afterwards isn't allowed (the trip exists, or the
    row was dropped). Either way the row's own copy of the drive's details goes."""
    wanted = "added" if action == "add" else "skipped"
    if row.status == wanted:
        return False
    if row.status != "held":
        raise ApiError(409, "conflict", f"This row was already {row.status}.")
    row.status = wanted
    batch.held = max(0, batch.held - 1)
    if action == "add":
        # Added by hand after the import's AI pass: it waits in review for an answer.
        context = _Context(db, batch.user_id, ZoneInfo(batch.timezone))
        trip = _new_trip(db, batch.user_id, batch, row, row.source_key, context, ai=False)
        row.trip_id = trip.id
        if trip.tag is not None:
            _learn_from_file(db, batch.user_id, [trip])
        batch.imported += 1
    else:
        batch.duplicates += 1
    scrub_held_row(row)
    db.commit()
    return action == "add"


# --- Review ---------------------------------------------------------------------------------


def all_clusters(db: Session, batch: ImportBatch) -> list[clusters.Cluster]:
    trips = queries.batch_trips(db, batch.user_id, batch.id)
    return clusters.group_trips(
        trips, batch.id, ZoneInfo(batch.timezone), queries.places(db, batch.user_id)
    )


def get_cluster(db: Session, batch: ImportBatch, cluster_id: str) -> clusters.Cluster:
    found = next((c for c in all_clusters(db, batch) if c.id == cluster_id), None)
    if found is None:
        raise not_found("That cluster changed or doesn't exist. Refresh the review.")
    return found


_TAG_STATE = ("tag", "tag_source", "tag_reason", "confidence", "purpose", "status")
_RULE_STATE = ("times_seen", "last_seen_at", "start_minute", "end_minute", "enabled")


def tag_cluster(
    db: Session, batch: ImportBatch, cluster_id: str, body: TagCluster
) -> tuple[int, str | None]:
    """Tag the cluster's unanswered trips (or only body.trip_ids of them), learn from the
    answer, and keep a record of every change for Undo. Returns (tagged, undo id)."""
    group = get_cluster(db, batch, cluster_id)
    members = {t.id for t in group.trips}
    if body.trip_ids is not None:
        chosen = set(body.trip_ids)
        if not chosen <= members:
            raise ApiError(
                409, "conflict", "Some of those trips aren't in this route any more. Refresh."
            )
        targets = [t for t in group.trips if t.id in chosen]
    else:
        targets = list(group.trips)
    answered = {}
    trips_before = {}
    now = utcnow()
    on_cards = held.compute(db, batch.user_id, batch.id).ids
    for trip in targets:
        if trip.tag is not None or trip.id in on_cards:
            continue  # a single-trip answer made since review always survives
        answered[trip.id] = (trip.tag, trip.tag_source)
        trips_before[trip.id] = {name: getattr(trip, name) for name in _TAG_STATE}
        values = {
            "tag": body.tag,
            "tag_source": "user",
            "confidence": 1.0,
            "tag_reason": "You tagged this route in import review.",
        }
        if "purpose" in body.model_fields_set:
            values["purpose"] = body.purpose
        merge(db, trip, values, now)
    if not answered:
        db.commit()
        return 0, None
    rules_before = _rule_states(db, batch.user_id)
    book = load_book(db, batch.user_id)
    learn_from_answers(db, batch.user_id, answered, book)
    tagged = [t for t in targets if t.id in answered]
    route_rules = _learn_address_rules(db, batch, tagged, body.tag)
    db.flush()
    rules_after = _rule_states(db, batch.user_id)
    action = ImportTagAction(
        id=new_id(),
        user_id=batch.user_id,
        batch_id=batch.id,
        kind="tag",
        cluster_id=cluster_id,
        seq=next_seq(db, batch),
        tag=body.tag,
        trips={
            trip.id: {
                "before": _jsonable(trips_before[trip.id]),
                "after": _jsonable({name: getattr(trip, name) for name in _TAG_STATE}),
                "stamp": (trip.field_clock or {}).get("tag"),
            }
            for trip in tagged
        },
        rules={
            "created": sorted(set(rules_after) - set(rules_before)),
            "changed": {
                rule_id: {"before": rules_before[rule_id], "after": state}
                for rule_id, state in rules_after.items()
                if rule_id in rules_before and rules_before[rule_id] != state
            },
            "afterCreated": {
                rule_id: state
                for rule_id, state in rules_after.items()
                if rule_id not in rules_before
            },
            "routeRules": [rule.id for rule in route_rules],
        },
        route_rule_id=route_rules[0].id if route_rules else None,
    )
    db.add(action)
    db.commit()
    return len(answered), action.id


def tag_many(
    db: Session,
    batch: ImportBatch,
    trips: Iterable[Trip],
    tag: str,
    reason: str,
    group_id: str,
    *,
    declined: Iterable[ImportTrip] = (),
) -> dict:
    """The review's bulk answers (a card, a day, a store, a town, everything left): the user's
    answer on trips still unanswered, and one Undo. Teaches no rules: "this day was Business"
    says nothing about the route. Trips answered since the preview are skipped. Returns the reply:
    {tagged, tripIds, undoId}; undoId is None when nothing changed."""
    now = utcnow()
    changed: dict[str, dict] = {}
    for trip in trips:
        # A trip put back to "needs an answer" has no tag and source user: this is the answer to it.
        if trip.tag is not None or trip.deleted_at is not None:
            continue
        before = _jsonable({name: getattr(trip, name) for name in _TAG_STATE})
        merge(
            db,
            trip,
            {"tag": tag, "tag_source": "user", "confidence": 1.0, "tag_reason": reason},
            now,
        )
        changed[trip.id] = {
            "before": before,
            "after": _jsonable({name: getattr(trip, name) for name in _TAG_STATE}),
            "stamp": (trip.field_clock or {}).get("tag"),
        }
    declined = list(declined)
    for member in declined:
        member.commute_declined = True
    if not changed and not declined:
        db.commit()
        return {"tagged": 0, "tripIds": [], "undoId": None}
    action = ImportTagAction(
        id=new_id(),
        user_id=batch.user_id,
        batch_id=batch.id,
        kind="tag",
        cluster_id=group_id,
        seq=next_seq(db, batch),
        tag=tag,
        trips=changed,
        rules={"declined": [member.trip_id for member in declined]},
    )
    db.add(action)
    db.commit()
    return {"tagged": len(changed), "tripIds": list(changed), "undoId": action.id}


def next_seq(db: Session, batch: ImportBatch) -> int:
    last = db.scalar(
        select(func.max(ImportTagAction.seq)).where(
            ImportTagAction.user_id == batch.user_id, ImportTagAction.batch_id == batch.id
        )
    )
    return (last or 0) + 1


def undo_tag(db: Session, batch: ImportBatch, undo_id: str) -> dict:
    """Put back what one review action changed. For a cluster tag: the trips' answers, the
    sorting rules it made or changed, and its import route rules; for "This is Home" on a spot,
    importer.spot_places.undo. Only the newest action in the batch can be undone. A trip or
    rule edited again since keeps that later edit."""
    action = db.scalar(
        select(ImportTagAction).where(
            ImportTagAction.user_id == batch.user_id,
            ImportTagAction.batch_id == batch.id,
            ImportTagAction.id == undo_id,
        )
    )
    if action is None:
        raise not_found("There's nothing to undo for that.")
    if action.undone_at is not None:
        return {"restored": 0, "rulesRestored": 0, "kept": 0}
    newest = db.scalar(
        select(ImportTagAction.id)
        .where(
            ImportTagAction.user_id == batch.user_id,
            ImportTagAction.batch_id == batch.id,
            ImportTagAction.undone_at.is_(None),
        )
        .order_by(ImportTagAction.seq.desc())
        .limit(1)
    )
    if newest != action.id:
        raise ApiError(409, "conflict", "Only the last route you tagged can be undone.")
    if action.kind == "place":
        from . import spot_places  # it uses this module's helpers

        return spot_places.undo(db, batch, action)
    now = utcnow()
    restored = kept = 0
    for trip_id, saved in action.trips.items():
        trip = db.scalar(select(Trip).where(Trip.user_id == batch.user_id, Trip.id == trip_id))
        current = _jsonable({name: getattr(trip, name) for name in _TAG_STATE}) if trip else None
        if (
            trip is None
            or trip.deleted_at is not None
            or not unchanged_since(saved.get("after"), current)
            or (trip.field_clock or {}).get("tag") != saved["stamp"]
        ):
            kept += 1
            continue
        before = saved["before"]
        for name in _TAG_STATE:
            setattr(trip, name, before.get(name))
        touch(db, trip, _TAG_STATE, now)
        restored += 1
    rules_restored = 0
    states = _rule_states(db, batch.user_id)
    for rule_id in action.rules.get("created", []):
        rule = db.get(SortingRule, rule_id)
        if (
            rule is not None
            and rule.user_id == batch.user_id
            and states.get(rule_id) == action.rules.get("afterCreated", {}).get(rule_id)
        ):
            soft_delete(db, rule)
            rules_restored += 1
    for rule_id, change in action.rules.get("changed", {}).items():
        rule = db.get(SortingRule, rule_id)
        if rule is None or rule.user_id != batch.user_id or states.get(rule_id) != change["after"]:
            continue
        before = change["before"]
        changed = [name for name in _RULE_STATE if before[name] != change["after"][name]]
        for name in changed:
            value = before[name]
            if name == "last_seen_at" and value is not None:
                value = parse_utc(value)
            setattr(rule, name, value)
        touch(db, rule, changed, now)
        rules_restored += 1
    for trip_id in action.rules.get("declined", []):
        member = db.get(ImportTrip, trip_id)
        if member is not None and member.user_id == batch.user_id:
            member.commute_declined = False
    for rule_id in action.rules.get("routeRules", [action.route_rule_id]):
        route_rule = db.get(ImportRouteRule, rule_id) if rule_id else None
        if route_rule is not None and route_rule.user_id == batch.user_id:
            db.delete(route_rule)
    action.undone_at = now
    db.commit()
    return {"restored": restored, "rulesRestored": rules_restored, "kept": kept}


def _rule_states(db: Session, user_id: str) -> dict[str, dict]:
    db.flush()
    return {
        rule.id: _jsonable({name: getattr(rule, name) for name in _RULE_STATE})
        for rule in db.scalars(
            select(SortingRule).where(
                SortingRule.user_id == user_id, SortingRule.deleted_at.is_(None)
            )
        )
    }


def _jsonable(values: dict) -> dict:
    return {
        name: format_utc(value) if hasattr(value, "tzinfo") and value is not None else value
        for name, value in values.items()
    }


MAX_ROUTE_RULES = 50
"""Route rules one cluster tag can teach: a cluster of nearby spots holds several exact
address routes, and each learns its own (largest first)."""


def _learn_address_rules(db, batch, trips: Iterable[Trip], tag) -> list[ImportRouteRule]:
    """Import route rules for the address-only routes among the tagged trips, one per exact
    route (start and end address, or saved place), so a later CSV's drive on a route the user
    answered is sorted the same way. Saved-place routes learn ordinary sorting rules instead."""
    routes: dict[str, list[Trip]] = {}
    for trip in trips:
        key = route_key(trip)
        by_address = key is not None and not (trip.start_place_id and trip.end_place_id)
        if by_address and not is_loop(trip):
            routes.setdefault(key, []).append(trip)
    ordered = sorted(routes.items(), key=lambda item: (-len(item[1]), item[0]))
    return [
        _learn_address_rule(db, batch, key, members, tag)
        for key, members in ordered[:MAX_ROUTE_RULES]
    ]


def _learn_address_rule(db, batch, key: str, trips: list[Trip], tag) -> ImportRouteRule:
    first = trips[0]
    tz = ZoneInfo(batch.timezone)
    lo, hi = min(t.miles for t in trips), max(t.miles for t in trips)
    pad = max(0.5, lo * 0.1)
    rule = ImportRouteRule(
        id=new_id(),
        user_id=batch.user_id,
        route_key=key,
        timezone=tz.key,
        day_kind=clusters.day_kind(first, tz),
        start_minute=max(0, min(clusters.minute(t, tz) for t in trips) - 30),
        end_minute=min(1439, max(clusters.minute(t, tz) for t in trips) + 30),
        min_miles=max(0, lo - pad),
        max_miles=hi + pad,
        tag=tag,
    )
    db.add(rule)
    return rule
