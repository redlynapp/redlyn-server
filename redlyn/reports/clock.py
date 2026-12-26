"""The time "now" for reports, month close, the emailer and the jobs, as one dependency.

Routes take `now: Now`. Tests freeze it with
    client.app.dependency_overrides[current_time] = lambda: FROZEN
and call the job runner with an explicit `now`, so nothing depends on the machine's clock.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import Depends

from ..core.timestamps import utcnow


def current_time() -> datetime:
    return utcnow()


Now = Annotated[datetime, Depends(current_time)]
