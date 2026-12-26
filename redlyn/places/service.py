"""Which saved place a point is in, and keeping trips linked to their places."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core import syncing
from ..core.timestamps import utcnow
from ..driving.units import distance_m
from ..models import ImportTrip, Place, Trip

RELINK_DAYS = 90
"""How far back trips are re-linked when a place is created, moved or deleted."""


def live_places(db: Session, user_id: str) -> list[Place]:
    stmt = select(Place).where(Place.user_id == user_id, Place.deleted_at.is_(None))
    return list(db.scalars(stmt))


def place_at(places: Iterable[Place], lat: float | None, lon: float | None) -> Place | None:
    """The saved place this point is inside (the nearest center if several overlap)."""
    if lat is None or lon is None:
        return None
    best: tuple[float, float, str, Place] | None = None
    for place in places:
        if place.deleted_at is not None:
            continue
        d = distance_m(lat, lon, place.lat, place.lon)
        if d <= place.radius_m:
            key = (d, place.radius_m, place.id, place)
            if best is None or key[:3] < best[:3]:
                best = key
    return best[3] if best else None


def place_label(place: Place) -> str:
    """What a trip shows as its address when it starts or ends at a saved place."""
    return place.address or place.name


def relink_trips(db: Session, user_id: str, place_ids: set[str]) -> set[str]:
    """Re-link recent trips after places were created, moved or deleted.

    An endpoint is looked at again when it's linked to one of these places, or when its point
    falls inside one of them. It's linked to the nearest live place containing it (or to none).
    Server writes, so they beat older edits from the phone. Returns the trips whose links changed.
    """
    if not place_ids:
        return set()
    places = live_places(db, user_id)
    changed_places = [p for p in places if p.id in place_ids]
    since = utcnow() - timedelta(days=RELINK_DAYS)
    # Imported drives have their own matching, at any age (importer.relink).
    imported = select(ImportTrip.trip_id).where(ImportTrip.user_id == user_id)
    trips = db.scalars(
        select(Trip).where(
            Trip.user_id == user_id,
            Trip.deleted_at.is_(None),
            Trip.started_at >= since,
            Trip.id.not_in(imported),
        )
    )
    changed: set[str] = set()
    now = utcnow()
    for trip in trips:
        values: dict[str, str | None] = {}
        for end in ("start", "end"):
            linked = getattr(trip, f"{end}_place_id")
            lat, lon = getattr(trip, f"{end}_lat"), getattr(trip, f"{end}_lon")
            inside_changed = lat is not None and _inside_any(changed_places, lat, lon)
            if linked not in place_ids and not inside_changed:
                continue
            if lat is None or lon is None:
                # No point to test: keep the link unless its place is gone.
                best_id = linked if any(p.id == linked for p in places) else None
            else:
                best = place_at(places, lat, lon)
                best_id = best.id if best else None
            if best_id != linked:
                values[f"{end}_place_id"] = best_id
        if values and syncing.merge(db, trip, values, now):
            changed.add(trip.id)
    return changed


def _inside_any(places: Sequence[Place], lat: float, lon: float) -> bool:
    return any(distance_m(lat, lon, p.lat, p.lon) <= p.radius_m for p in places)
