"""Optional, read-only Tesla Fleet API connection and daily odometer readings."""

from ..core.syncing import SyncType, register
from ..models import TeslaReading
from .records import reading_json
from .router import router

register(SyncType("teslaReading", TeslaReading, reading_json))

__all__ = ["router"]
