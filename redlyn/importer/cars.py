"""Bulk car corrections and suggestions based on confirmed or natively recorded drives."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.syncing import merge
from ..core.timestamps import utcnow
from ..driving.pushing import not_found
from ..driving.zones import day_bounds
from ..models import Car, ImportBatch, ImportTrip, Trip
from ..sorting.service import load_book, sort_with_rules
from ..trips import queries as trip_queries
from . import clusters, queries, service
from .schemas import AssignCar


def assign(db: Session, batch: ImportBatch, body: AssignCar) -> int:
    car = db.scalar(
        select(Car).where(
            Car.user_id == batch.user_id, Car.id == body.car_id, Car.deleted_at.is_(None)
        )
    )
    if car is None:
        raise not_found("That car doesn't exist.")
    if body.cluster_id:
        trips = service.get_cluster(db, batch, body.cluster_id).trips
    else:
        trips = queries.batch_trips(db, batch.user_id, batch.id)
        if body.trip_ids is not None:
            wanted = set(body.trip_ids)
            trips = [t for t in trips if t.id in wanted]
            if {t.id for t in trips} != wanted:
                raise not_found("One of those trips isn't in this import.")
        else:
            lo, hi = day_bounds(body.from_date, body.to_date, ZoneInfo(batch.timezone))
            trips = [t for t in trips if lo <= t.started_at < hi]
    ids = {t.id for t in trips}
    members = db.scalars(
        select(ImportTrip).where(
            ImportTrip.user_id == batch.user_id, ImportTrip.batch_id == batch.id
        )
    )
    for member in members:
        if member.trip_id in ids:
            member.car_confirmed = True
    book = load_book(db, batch.user_id)
    for trip in trips:
        if trip.car_id != car.id:
            merge(db, trip, {"car_id": car.id}, utcnow())
            sort_with_rules(db, trip, book, reset=True, allow_split=False)
    db.commit()
    return len(trips)


def suggestions(db: Session, batch: ImportBatch) -> list[dict]:
    tz = ZoneInfo(batch.timezone)
    cars = {
        c.id: c
        for c in db.scalars(
            select(Car).where(Car.user_id == batch.user_id, Car.deleted_at.is_(None))
        )
    }
    unconfirmed = select(ImportTrip.trip_id).where(
        ImportTrip.user_id == batch.user_id, ImportTrip.car_confirmed.is_(False)
    )
    history = trip_queries.trips(
        db, [*trip_queries.where(batch.user_id), Trip.car_id.in_(cars), Trip.id.not_in(unconfirmed)]
    )
    places = queries.places(db, batch.user_id)
    # Routes by saved place or spot, the way review groups them, so a drive recorded by the
    # phone or confirmed in another batch counts for the same route at a nearby address.
    index = clusters.spot_index(queries.batch_trips(db, batch.user_id, batch.id))
    patterns = {}
    for trip in history:
        start = clusters.end_of(trip, "start", places, index)
        end = clusters.end_of(trip, "end", places, index)
        if start and end:
            key = (start.key, end.key, clusters.day_kind(trip, tz))
            patterns.setdefault(key, []).append(trip)
    result = []
    for group in service.all_clusters(db, batch):
        first = group.trips[0]
        if group.start is None or group.end is None:
            continue
        lo = min(clusters.minute(t, tz) for t in group.trips)
        hi = max(clusters.minute(t, tz) for t in group.trips)
        members = {t.id for t in group.trips}
        evidence = [
            t
            for t in patterns.get((group.start.key, group.end.key, group.day), [])
            if t.id not in members
            and lo - 45 <= clusters.minute(t, tz) <= hi + 45
            and clusters.miles_close(min(t.miles, first.miles), max(t.miles, first.miles))
        ]
        counts = Counter(t.car_id for t in evidence)
        if not counts:
            continue
        car_id, count = counts.most_common(1)[0]
        confidence = count / (len(evidence) + 2)  # small samples should stay modest
        if count < 3 or confidence < 0.6:
            continue
        route = f"{group.start.label} → {group.end.label}"
        result.append(
            {
                "clusterId": group.id,
                "carId": car_id,
                "carName": cars[car_id].name,
                "confidence": round(confidence, 4),
                "evidenceTrips": len(evidence),
                "matchingTrips": count,
                "tripCount": len(group.trips),
                "reason": f"{count} of {len(evidence)} confirmed {clusters.day_kind(first, tz)} "
                f"{route} drives near this time used {cars[car_id].name}.",
            }
        )
    return sorted(result, key=lambda s: (-s["tripCount"], -s["confidence"], s["clusterId"]))


@dataclass(frozen=True)
class OdometerCheck:
    available: bool = False
    observed_miles: float | None = None
    reason: str = "Tesla odometer cross-check isn't connected yet."


class OdometerCrossCheck(Protocol):
    """What a cross-check would be: given the owner and car, it returns evidence, never assigns."""

    def check(
        self, *, user_id: str, car_id: str, start: datetime, end: datetime
    ) -> OdometerCheck: ...


class TeslaOdometerStub:
    def check(self, *, user_id: str, car_id: str, start: datetime, end: datetime) -> OdometerCheck:
        return OdometerCheck()
