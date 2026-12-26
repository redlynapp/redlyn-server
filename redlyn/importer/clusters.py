"""Deterministic route groups for import review; IDs change when membership or inputs change.

A cluster is one route (start → end, in that direction, as before), on weekdays or on weekends,
in one time-of-day band, with similar miles. Each end is a saved place when the trip has one,
otherwise its spot (importer.spots): nearby points, or without coordinates nearby house numbers on
one street, so GPS scatter in Everlance's addresses doesn't split a route into singletons.
Grouping only suggests; nothing is tagged until the user answers.
"""

from __future__ import annotations

import hashlib
import json
import math
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from ..models import Trip
from .matching import normalize
from .spots import Spot, SpotIndex

BANDS = (
    (0, 300, "nights"),
    (300, 660, "mornings"),
    (660, 840, "middays"),
    (840, 1080, "afternoons"),
    (1080, 1440, "evenings"),
)
"""Local start times: 00:00-04:59, 05:00-10:59, 11:00-13:59, 14:00-17:59, 18:00-23:59. A work
day's drive in and drive home each fall in one band (07:15-08:00 in, 15:00-15:45 home)."""

MILES_SPREAD = 0.25
"""A cluster's longest drive is at most this much longer than its shortest (or 1 mile): the
same two spots with very different miles is usually a different trip (errands on the way)."""


def day_kind(trip: Trip, tz: ZoneInfo) -> str:
    return "weekday" if trip.started_at.astimezone(tz).weekday() < 5 else "weekend"


def minute(trip: Trip, tz: ZoneInfo) -> int:
    local = trip.started_at.astimezone(tz)
    return local.hour * 60 + local.minute


def band(trip: Trip, tz: ZoneInfo) -> str:
    at = minute(trip, tz)
    return next(name for lo, hi, name in BANDS if lo <= at < hi)


def miles_close(low: float, high: float) -> bool:
    return high - low <= max(0.5, low * 0.10)


def miles_fit(low: float, high: float) -> bool:
    return high - low <= max(1.0, low * MILES_SPREAD)


@dataclass(frozen=True)
class End:
    key: str  # place:<id>, spot:<key> or address:<normalized>
    label: str
    spot: Spot | None = None


def end_of(trip: Trip, which: str, places: dict, index: SpotIndex) -> End | None:
    place_id = getattr(trip, f"{which}_place_id")
    if place_id:
        place = places.get(place_id)
        return End(f"place:{place_id}", place.name if place else "Unknown place")
    address = getattr(trip, f"{which}_address")
    spot = index.spot(
        address, getattr(trip, f"{which}_lat", None), getattr(trip, f"{which}_lon", None)
    )
    if spot is not None:
        return End(f"spot:{spot.key}", spot.label, spot)
    text = normalize(address)
    return End(f"address:{text}", address) if text else None


@dataclass
class Cluster:
    trips: list[Trip] = field(default_factory=list)
    id: str = ""
    start: End | None = None
    end: End | None = None
    day: str = ""
    band: str = ""

    def summary(self, tz: ZoneInfo, batch_id: str, *, unsorted: bool, skip=frozenset()) -> dict:
        trips = (
            [t for t in self.trips if t.tag is None and t.id not in skip]
            if unsorted
            else self.trips
        )
        lo, hi = min(minute(t, tz) for t in trips), max(minute(t, tz) for t in trips)
        start = self.start.label if self.start else "Unknown place"
        end = self.end.label if self.end else "Unknown place"
        return {
            "id": self.id,
            "label": f"{len(trips)} trips like {start} → {end}, {self.day} {self.band}",
            "count": len(trips),
            "totalMiles": math.fsum(t.miles for t in trips),
            "start": start,
            "end": end,
            "startSpot": _spot_json(self.start, batch_id),
            "endSpot": _spot_json(self.end, batch_id),
            "dayKind": self.day,
            "band": self.band,
            "startTime": f"{lo // 60:02}:{lo % 60:02}",
            "endTime": f"{hi // 60:02}:{hi % 60:02}",
            "minMiles": min(t.miles for t in trips),
            "maxMiles": max(t.miles for t in trips),
            "tripIds": [t.id for t in trips],
        }


def _spot_json(end: End | None, batch_id: str) -> dict | None:
    if end is None or end.spot is None:
        return None
    return {
        "id": end.spot.id(batch_id),
        "label": end.spot.label,
        "query": end.spot.query,
        "lat": end.spot.lat,
        "lon": end.spot.lon,
    }


def spot_index(trips: list[Trip]) -> SpotIndex:
    return SpotIndex(
        endpoint
        for t in trips
        for endpoint in (
            (t.start_address, getattr(t, "start_lat", None), getattr(t, "start_lon", None)),
            (t.end_address, getattr(t, "end_lat", None), getattr(t, "end_lon", None)),
        )
    )


def group_trips(
    trips: list[Trip],
    batch_id: str,
    tz: ZoneInfo,
    places: dict | None = None,
    index: SpotIndex | None = None,
) -> list[Cluster]:
    places = places or {}
    index = index or spot_index(trips)
    routes: dict[tuple, list[Trip]] = defaultdict(list)
    ends: dict[str, tuple[End | None, End | None]] = {}
    for trip in trips:
        start, end = end_of(trip, "start", places, index), end_of(trip, "end", places, index)
        ends[trip.id] = (start, end)
        # A missing end stays a singleton, so one answer can't tag unrelated drives.
        route = (start.key, end.key) if start and end else ("trip", trip.id)
        routes[(route, day_kind(trip, tz), band(trip, tz))].append(trip)
    result = []
    for (route, day, part), members in sorted(routes.items()):
        groups: list[Cluster] = []
        for trip in sorted(members, key=lambda t: (t.miles, minute(t, tz), t.id)):
            group = groups[-1] if groups else None
            if group is None or not miles_fit(group.trips[0].miles, trip.miles):
                start, end = ends[trip.id]
                group = Cluster(start=start, end=end, day=day, band=part)
                groups.append(group)
            group.trips.append(trip)
        for group in groups:
            group.trips.sort(key=lambda t: (t.started_at, t.id))
            inputs = [(t.id, minute(t, tz), t.miles) for t in group.trips]
            digest = hashlib.sha256(json.dumps([route, day, part, inputs]).encode()).hexdigest()
            group.id = str(uuid.uuid5(uuid.UUID(batch_id), digest))
            result.append(group)
    return sorted(result, key=lambda g: (-len(g.trips), g.id))
