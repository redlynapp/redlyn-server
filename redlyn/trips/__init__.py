"""Trips and the sync protocol.

Owns /api/trips, /api/sync (docs/API.md: Sync, Trips). Registers the `trip` record type.
"""

from ..core.syncing import SyncType, register
from ..models import Trip
from .records import apply_trip_push, trip_to_json
from .router import router

register(SyncType("trip", Trip, trip_to_json, apply_trip_push))

__all__ = ["router"]
