"""Fuel fill-ups, MPG, receipt reading and receipts sent in by an assistant.

Owns /api/fuel, /api/ingest/fuel (docs/API.md: Fuel); registers the `fuelFillup` sync type.
"""

from ..core import syncing
from .router import router
from .sync import SYNC_TYPES

for _sync_type in SYNC_TYPES:
    syncing.register(_sync_type)

__all__ = ["router"]
