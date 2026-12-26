"""The review's ways to finish the pile: the commute and commute-stop cards, a whole day, a
supply store, a whole town, and everything left. Each shows what it would do first, is the user's
own tap, never changes a drive already answered, and has one Undo. They teach no rules.

Cards, days and everything left work on one batch; a store or a town is the same place in every
import, so those cover all the user's batches (Undo lives in the batch it was done from).
"""

from __future__ import annotations

import math
import uuid
from collections import Counter, defaultdict
from datetime import date
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.errors import ApiError
from ..core.timestamps import format_utc
from ..driving.pushing import invalid, not_found
from ..models import Car, ImportBatch, ImportTrip, Trip
from ..trips import queries as trip_queries
from . import held, queries, service
from .schemas import ConfirmCard, MarkTheRest, TagDrives
from .spots import Town, town_of

TOWN_REPEAT = 3
"""Trips left in a town before review suggests the whole town."""


def _car_names(db: Session, user_id: str) -> dict[str, str]:
    return {c.id: c.name for c in db.scalars(select(Car).where(Car.user_id == user_id))}


def _end(trip: Trip, which: str, places: dict) -> str:
    place = places.get(getattr(trip, f"{which}_place_id"))
    return place.name if place else getattr(trip, f"{which}_address") or "Unknown place"


def _drive(trip: Trip, places: dict, cars: dict) -> dict:
    return {
        "id": trip.id,
        "startedAt": format_utc(trip.started_at),
        "endedAt": format_utc(trip.ended_at),
        "miles": trip.miles,
        "start": _end(trip, "start", places),
        "end": _end(trip, "end", places),
        "carName": cars.get(trip.car_id),
    }


def _group(trips: list[Trip], places: dict, cars: dict) -> dict:
    return {
        "count": len(trips),
        "totalMiles": math.fsum(t.miles for t in trips),
        "drives": [_drive(t, places, cars) for t in trips],
    }


def _all_imported(db: Session, user_id: str) -> list[Trip]:
    members = select(ImportTrip.trip_id).where(ImportTrip.user_id == user_id)
    trips = trip_queries.trips(db, [*trip_queries.where(user_id), Trip.id.in_(members)])
    return sorted(trips, key=lambda t: (t.started_at, t.id))


def _is_home_work(trip: Trip, places: dict) -> bool:
    start, end = places.get(trip.start_place_id), places.get(trip.end_place_id)
    return bool(start and end and {start.kind, end.kind} == {"home", "work"})


def _chosen(offered: list[Trip], trip_ids: list[str] | None, default: list[Trip]) -> list[Trip]:
    if trip_ids is None:
        return default
    wanted = set(trip_ids)
    if not wanted <= {t.id for t in offered}:
        raise ApiError(409, "conflict", "Some of those drives changed. Refresh and try again.")
    return [t for t in offered if t.id in wanted]


def _group_id(batch: ImportBatch, name: str) -> str:
    return str(uuid.uuid5(uuid.UUID(batch.id), name))


# --- The cards ----------------------------------------------------------------------------------


def _card(trips: list[Trip], place_of, places: dict, cars: dict) -> dict:
    lines: dict[str, list[Trip]] = defaultdict(list)
    for trip in trips:
        lines[place_of(trip)].append(trip)
    return {
        **_group(trips, places, cars),
        "places": sorted(
            (
                {
                    "placeId": place_id,
                    "name": places[place_id].name if place_id in places else "Unknown place",
                    "count": len(members),
                    "miles": math.fsum(t.miles for t in members),
                }
                for place_id, members in lines.items()
            ),
            key=lambda line: (-line["count"], line["name"]),
        ),
    }


def cards(db: Session, batch: ImportBatch) -> dict:
    found = held.compute(db, batch.user_id, batch.id)
    places, cars = queries.places(db, batch.user_id), _car_names(db, batch.user_id)

    def work_end(trip: Trip) -> str:
        start = places.get(trip.start_place_id)
        return (
            trip.end_place_id if start is not None and start.kind == "home" else trip.start_place_id
        )

    return {
        "commute": _card(found.commute, work_end, places, cars),
        "stops": _card(found.stops, lambda t: found.stop_of[t.id], places, cars),
    }


def confirm_card(db: Session, batch: ImportBatch, body: ConfirmCard) -> dict:
    found = held.compute(db, batch.user_id, batch.id)
    group = found.commute if body.kind == "commute" else found.stops
    chosen = _chosen(group, body.trip_ids, group)
    picked = {t.id for t in chosen}
    unticked = [t.id for t in group if t.id not in picked]
    members = (
        db.scalars(
            select(ImportTrip).where(
                ImportTrip.user_id == batch.user_id, ImportTrip.trip_id.in_(unticked)
            )
        ).all()
        if unticked
        else []
    )
    reason = (
        "You confirmed this as your commute in import review."
        if body.kind == "commute"
        else "You confirmed this as a commute stop leg in import review."
    )
    return service.tag_many(
        db,
        batch,
        chosen,
        "commute",
        reason,
        _group_id(batch, f"card:{body.kind}"),
        declined=members,
    )


# --- One day ------------------------------------------------------------------------------------


def _day(db: Session, batch: ImportBatch, day: date) -> tuple[list[Trip], dict, dict, dict]:
    tz = ZoneInfo(batch.timezone)
    trips = [
        t
        for t in queries.batch_trips(db, batch.user_id, batch.id)
        if t.started_at.astimezone(tz).date() == day
    ]
    trips.sort(key=lambda t: (t.started_at, t.id))
    places = queries.places(db, batch.user_id)
    on_cards = held.compute(db, batch.user_id, batch.id).ids
    drives, kept = [], Counter(answered=0, commutes=0)
    for trip in trips:
        if trip.id in on_cards or _is_home_work(trip, places) or trip.tag == "commute":
            kept["commutes"] += 1
        elif trip.tag is not None:
            kept["answered"] += 1
        else:
            drives.append(trip)
    return drives, dict(kept), places, _car_names(db, batch.user_id)


def day_preview(db: Session, batch: ImportBatch, day: date) -> dict:
    drives, kept, places, cars = _day(db, batch, day)
    return {"date": day.isoformat(), **_group(drives, places, cars), "left": kept}


def mark_day(db: Session, batch: ImportBatch, day: date, body: TagDrives) -> dict:
    drives, _kept, _places, _cars = _day(db, batch, day)
    return service.tag_many(
        db,
        batch,
        _chosen(drives, body.trip_ids, drives),
        "business",
        "You marked this day Business in import review.",
        _group_id(batch, f"day:{day.isoformat()}"),
    )


# --- A supply store -----------------------------------------------------------------------------


def _store(db: Session, batch: ImportBatch, place_id: str):
    places = queries.places(db, batch.user_id)
    store = places.get(place_id)
    if store is None:
        raise not_found("That place doesn't exist.")
    if store.kind != "store":
        raise invalid("placeId: Only a place saved as a store can be set to Business this way.")
    on_cards = held.compute(db, batch.user_id).ids
    to_store, with_clients, from_store = [], [], []
    for trip in _all_imported(db, batch.user_id):
        if trip.tag is not None or trip.id in on_cards:
            continue
        leaves, arrives = trip.start_place_id == store.id, trip.end_place_id == store.id
        if not (leaves or arrives):
            continue
        other = places.get(trip.end_place_id if leaves else trip.start_place_id)
        if other is not None and other.kind == "client" and other.id != store.id:
            with_clients.append(trip)
        elif arrives:
            to_store.append(trip)
        else:
            from_store.append(trip)
    return store, to_store, with_clients, from_store, places


def store_preview(db: Session, batch: ImportBatch, place_id: str) -> dict:
    store, to_store, with_clients, from_store, places = _store(db, batch, place_id)
    cars = _car_names(db, batch.user_id)
    return {
        "placeId": store.id,
        "name": store.name,
        "toStore": _group(to_store, places, cars),
        "withClients": _group(with_clients, places, cars),
        "fromStore": _group(from_store, places, cars),
    }


def mark_store(db: Session, batch: ImportBatch, place_id: str, body: TagDrives) -> dict:
    store, to_store, with_clients, from_store, _places = _store(db, batch, place_id)
    offered = to_store + with_clients
    return service.tag_many(
        db,
        batch,
        _chosen(offered + from_store, body.trip_ids, offered),
        "business",
        f"You set {store.name} to Business in import review.",
        _group_id(batch, f"store:{store.id}"),
    )


# --- A whole town -------------------------------------------------------------------------------


def _towns(db: Session, batch: ImportBatch) -> tuple[dict[str, list[Trip]], dict[str, str], dict]:
    """Drives left per town key, either end in the town. Answered drives, drives on a card and
    Home <-> Work drives are never part of a town."""
    places = queries.places(db, batch.user_id)
    on_cards = held.compute(db, batch.user_id).ids
    drives: dict[str, list[Trip]] = defaultdict(list)
    names: dict[str, Counter[str]] = defaultdict(Counter)
    for trip in _all_imported(db, batch.user_id):
        if trip.tag is not None or trip.id in on_cards or _is_home_work(trip, places):
            continue
        ends: set[Town] = {
            town for a in (trip.start_address, trip.end_address) if (town := town_of(a))
        }
        for key in {town.key for town in ends}:
            drives[key].append(trip)
        for town in ends:
            names[town.key][town.name] += 1
    return (
        drives,
        {k: min(c.items(), key=lambda item: (-item[1], item[0]))[0] for k, c in names.items()},
        places,
    )


def towns(db: Session, batch: ImportBatch) -> dict:
    drives, names, places = _towns(db, batch)
    # Everything touching Home's town isn't a town's business: don't suggest it, but it can be
    # picked (the preview shows what that means).
    own = {
        town.key
        for place in places.values()
        if place.kind in ("home", "work") and (town := town_of(place.address))
    }
    items = [
        {
            "id": _group_id(batch, f"town:{key}"),
            "name": names[key],
            "count": len(members),
            "totalMiles": math.fsum(t.miles for t in members),
            "suggested": len(members) >= TOWN_REPEAT and key not in own,
        }
        for key, members in drives.items()
    ]
    items.sort(key=lambda item: (not item["suggested"], -item["count"], item["name"]))
    return {"items": items}


def _town(db: Session, batch: ImportBatch, town_id: str):
    drives, names, places = _towns(db, batch)
    for key, members in drives.items():
        if _group_id(batch, f"town:{key}") == town_id:
            return names[key], members, places
    raise not_found("Nothing is left in that town. Refresh the review.")


def town_preview(db: Session, batch: ImportBatch, town_id: str) -> dict:
    name, members, places = _town(db, batch, town_id)
    cars = _car_names(db, batch.user_id)
    return {"id": town_id, "name": name, **_group(members, places, cars)}


def mark_town(db: Session, batch: ImportBatch, town_id: str, body: TagDrives) -> dict:
    name, members, _places = _town(db, batch, town_id)
    return service.tag_many(
        db,
        batch,
        _chosen(members, body.trip_ids, members),
        "business",
        f"You marked everything in {name} Business in import review.",
        _group_id(batch, f"town:{town_id}"),
    )


# --- Everything left ----------------------------------------------------------------------------


def _left(db: Session, batch: ImportBatch) -> tuple[list[Trip], int]:
    on_cards = held.compute(db, batch.user_id, batch.id).ids
    trips = [t for t in queries.batch_trips(db, batch.user_id, batch.id) if t.tag is None]
    return [t for t in trips if t.id not in on_cards], sum(t.id in on_cards for t in trips)


def left_preview(db: Session, batch: ImportBatch) -> dict:
    trips, on_cards = _left(db, batch)
    tz = ZoneInfo(batch.timezone)
    cars = _car_names(db, batch.user_id)
    groups: dict[tuple[int, str | None], list[Trip]] = defaultdict(list)
    for trip in trips:
        groups[(trip.started_at.astimezone(tz).year, trip.car_id)].append(trip)
    lines = [
        {
            "year": year,
            "carId": car_id,
            "carName": cars.get(car_id),
            "count": len(members),
            "miles": math.fsum(t.miles for t in members),
        }
        for (year, car_id), members in groups.items()
    ]
    lines.sort(key=lambda line: (line["year"], line["carName"] or "", line["carId"] or ""))
    return {
        "count": len(trips),
        "totalMiles": math.fsum(t.miles for t in trips),
        "groups": lines,
        "notIncluded": {"onCards": on_cards},
    }


def mark_left(db: Session, batch: ImportBatch, body: MarkTheRest) -> dict:
    trips, _on_cards = _left(db, batch)
    if len(trips) != body.count:
        raise ApiError(409, "conflict", "What's left changed since the preview. Look again.")
    return service.tag_many(
        db,
        batch,
        trips,
        "personal",
        "You marked everything left Personal in import review.",
        _group_id(batch, "everything-left"),
    )
