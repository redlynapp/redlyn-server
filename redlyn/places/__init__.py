"""Places and work schedules.

Owns /api/places, /api/work-schedules (docs/API.md: Places and work hours). Registers the
`place` and `workSchedule` record types.
"""

from ..core.syncing import SyncType, register
from ..models import Place, WorkSchedule
from .records import (
    apply_place_push,
    apply_work_schedule_push,
    place_to_json,
    work_schedule_to_json,
)
from .router import router

register(SyncType("place", Place, place_to_json, apply_place_push))
register(
    SyncType(
        "workSchedule",
        WorkSchedule,
        work_schedule_to_json,
        apply_work_schedule_push,
        wire_names={"weekday_mask": "weekdays"},
    )
)

__all__ = ["router"]
