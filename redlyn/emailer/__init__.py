"""Email through Resend, starting with the daily summary.

Owns /api/settings/daily-email (docs/API.md: Settings).
"""

from .router import router

__all__ = ["router"]
