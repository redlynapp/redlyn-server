"""Scheduled jobs: daily email, weekly recall check, reminder due dates, month close.

Owns /api/admin/jobs (docs/API.md: Jobs).
"""

from .router import router

__all__ = ["router"]
