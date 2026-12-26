"""Per-user settings, IRS rates, account changes, connections and export.

Owns /api/settings, /api/account, /api/connections, /api/export (docs/API.md: Settings).
Registers the `settings` and `irsRate` record types.
"""

from ..core.syncing import SyncType, register
from ..models import AppSettings, IrsRate
from .records import apply_irs_rate_push, apply_settings_push, irs_rate_to_json, settings_to_json
from .router import router

register(SyncType("settings", AppSettings, settings_to_json, apply_settings_push))
register(
    SyncType(
        "irsRate",
        IrsRate,
        irs_rate_to_json,
        apply_irs_rate_push,
        wire_names={"business_rate_mills": "businessRate"},
    )
)

__all__ = ["router"]
