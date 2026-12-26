"""The user's time zone and local-day boundaries, shared by every package that counts by day.

Reports, the trips list, the garage, the daily email, month close and the Claude connector all
work in the user's `settings.timezone` (UTC until the app sets it) and count a trip on the local
day it started. They get the zone and the day boundaries from here, so they always agree.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import AppSettings
from .units import zone

UTC_ZONE = ZoneInfo("UTC")


def user_zone(db: Session, user_id: str) -> ZoneInfo:
    """settings.timezone as a zone; UTC when it's unset or not a zone this server knows."""
    return zone(db.scalar(select(AppSettings.timezone).where(AppSettings.user_id == user_id)))


def day_start(day: date, tz: ZoneInfo) -> datetime:
    """The UTC instant of local midnight at the start of `day` (DST-safe)."""
    return datetime.combine(day, time.min, tzinfo=tz).astimezone(UTC)


def day_bounds(first: date, last: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """[start, end) in UTC covering the local dates first..last, both inclusive."""
    return day_start(first, tz), day_start(last + timedelta(days=1), tz)


def local_date(moment: datetime, tz: ZoneInfo) -> date:
    return moment.astimezone(tz).date()
