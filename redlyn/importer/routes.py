"""Reading an imported drive's line: GET /api/trips/{id}/route."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..driving.pushing import not_found
from ..models import ImportRoute, Trip
from .mapurl import decode_polyline, simplify


def route_json(db: Session, user_id: str, trip_id: str, max_points: int | None) -> dict:
    """{tripId, timed: false, points: [{lat, lon}]}. A simplified line when asked (a card's map
    doesn't need every point). Not timed: these are never GPS fixes."""
    trip = db.scalar(
        select(Trip).where(Trip.id == trip_id, Trip.user_id == user_id, Trip.deleted_at.is_(None))
    )
    if trip is None:
        raise not_found("That trip doesn't exist.")
    row = db.get(ImportRoute, trip.id)
    points = (decode_polyline(row.polyline) or []) if row is not None else []
    if max_points is not None:
        points = simplify(points, max_points)
    return {
        "tripId": trip.id,
        "timed": False,
        "points": [{"lat": lat, "lon": lon} for lat, lon in points],
    }
