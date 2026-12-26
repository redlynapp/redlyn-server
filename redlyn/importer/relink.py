"""When a saved place changes, imported drives match it again, however old they are.

Live drives re-link for 90 days (places.service.relink_trips), but a catch-up import is years of
history: a daycare named today has to reach last year's drives. The same matching as the import
itself (importer.spots.PlaceMatcher), so a nearby link survives a place being moved or renamed.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core import syncing
from ..core.timestamps import utcnow
from ..models import ImportTrip, Trip
from ..trips import queries as trip_queries
from .service import place_matcher


def relink_imported(db: Session, user_id: str, place_ids: set[str]) -> set[str]:
    """Only ends that are, or now should be, one of these places change. Returns the trips whose
    links changed, for sorting again."""
    if not place_ids:
        return set()
    members = select(ImportTrip.trip_id).where(ImportTrip.user_id == user_id)
    trips = trip_queries.trips(db, [*trip_queries.where(user_id), Trip.id.in_(members)])
    matcher = place_matcher(db, user_id)
    now = utcnow()
    changed: set[str] = set()
    for trip in trips:
        values: dict[str, str | None] = {}
        for end in ("start", "end"):
            linked = getattr(trip, f"{end}_place_id")
            found = matcher.match(
                getattr(trip, f"{end}_address"),
                getattr(trip, f"{end}_lat"),
                getattr(trip, f"{end}_lon"),
            )
            if found != linked and (linked in place_ids or found in place_ids):
                values[f"{end}_place_id"] = found
        if values and syncing.merge(db, trip, values, now):
            changed.add(trip.id)
    return changed
