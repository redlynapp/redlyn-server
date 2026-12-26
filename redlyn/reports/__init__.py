"""Totals, Schedule C lines, the year-end check, exports and month close.

Owns /api/reports, /api/month-closes (docs/API.md: Reports and exports, Month close), and the
monthClose and monthCloseOdometer sync types.

Other packages (the daily email, the Claude connector) use `service` for the numbers, so the
app, the email and the connector always agree.
"""

from ..core.syncing import SyncType, register
from ..models import MonthClose, MonthCloseOdometer
from .month_close import apply_month_close_push, month_close_json, odometer_json
from .router import router

register(SyncType("monthClose", MonthClose, month_close_json, apply_month_close_push))
register(SyncType("monthCloseOdometer", MonthCloseOdometer, odometer_json))

__all__ = ["router"]
