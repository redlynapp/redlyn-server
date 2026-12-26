"""Calendar periods in a user's own time zone: date ranges, report buckets and months.

Reports work in local dates ("2026-10-01" to "2026-10-31" in America/Los_Angeles). A trip
counts on the local day it started, so the boundaries are local midnights, turned into UTC
instants for the query. Daylight-saving days are 23 or 25 hours long and still count as one day.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.orm import Session

from ..core.errors import ApiError
from ..driving import zones

Bucket = Literal["day", "week", "month", "none"]

MIN_YEAR = 1900
MAX_YEAR = 2999
MAX_BUCKETS = 1000
"""A day-by-day report is fine for a couple of years; past this, ask for a bigger bucket."""

UTC_ZONE = ZoneInfo("UTC")

_MONTH = re.compile(r"^(\d{4})-(\d{2})$")


def invalid(message: str) -> ApiError:
    return ApiError(422, "invalid_request", message)


# Time zones


def zone_named(name: str | None) -> ZoneInfo:
    """The zone for an IANA name, or UTC when it's missing or not a zone this server knows."""
    if not name:
        return UTC_ZONE
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return UTC_ZONE


def user_zone(db: Session, user_id: str) -> ZoneInfo:
    """The zone reports, the daily email and month close use: settings.timezone (default UTC),
    the same one the trips list and the garage use (driving/zones.py)."""
    return zones.user_zone(db, user_id)


def local_date(moment: datetime, zone: ZoneInfo) -> date:
    return moment.astimezone(zone).date()


def day_start_utc(day: date, zone: ZoneInfo) -> datetime:
    """The UTC instant of local midnight at the start of `day`."""
    return zones.day_start(day, zone)


def utc_bounds(first: date, last: date, zone: ZoneInfo) -> tuple[datetime, datetime]:
    """[start, end) in UTC covering the local dates first..last, both inclusive."""
    return zones.day_bounds(first, last, zone)


# Ranges


def check_range(first: date, last: date) -> None:
    for name, day in (("from", first), ("to", last)):
        check_year(day.year, name)
    if last < first:
        raise invalid("to: The end date is before the start date.")


def check_year(year: int, name: str = "year") -> None:
    if not MIN_YEAR <= year <= MAX_YEAR:
        raise invalid(f"{name}: Use a date between {MIN_YEAR} and {MAX_YEAR}.")


@dataclass(frozen=True)
class Period:
    """Local dates start..end, both inclusive."""

    start: date
    end: date

    def __contains__(self, day: date) -> bool:
        return self.start <= day <= self.end


def buckets(first: date, last: date, kind: Bucket) -> list[Period]:
    """Every day, week (Monday to Sunday) or month touching first..last, clipped to the range.

    Empty periods are included, so a chart gets a bar for every day. "none" gives no buckets.
    """
    if kind == "none":
        return []
    periods: list[Period] = []
    start = first
    while start <= last:
        if kind == "day":
            end = start
        elif kind == "week":
            end = start + timedelta(days=6 - start.weekday())
        else:
            end = start.replace(day=calendar.monthrange(start.year, start.month)[1])
        end = min(end, last)
        periods.append(Period(start, end))
        if len(periods) > MAX_BUCKETS:
            raise invalid(
                f"bucket: That's more than {MAX_BUCKETS} {kind}s. "
                "Pick a shorter range or a bigger bucket."
            )
        start = end + timedelta(days=1)
    return periods


# Months


@dataclass(frozen=True, order=True)
class Month:
    year: int
    month: int

    @classmethod
    def parse(cls, text: str, name: str = "month") -> Month:
        match = _MONTH.match(text or "")
        if not match or not 1 <= int(match.group(2)) <= 12:
            raise invalid(f"{name}: Use YYYY-MM, like 2026-10.")
        month = cls(int(match.group(1)), int(match.group(2)))
        check_year(month.year, name)
        return month

    @classmethod
    def of(cls, day: date) -> Month:
        return cls(day.year, day.month)

    @property
    def key(self) -> str:
        return f"{self.year:04d}-{self.month:02d}"

    @property
    def first(self) -> date:
        return date(self.year, self.month, 1)

    @property
    def last(self) -> date:
        return date(self.year, self.month, calendar.monthrange(self.year, self.month)[1])

    @property
    def label(self) -> str:
        """ "October 2026"."""
        return f"{calendar.month_name[self.month]} {self.year}"

    def next(self) -> Month:
        return Month(self.year + (self.month == 12), self.month % 12 + 1)

    def previous(self) -> Month:
        return Month(self.year - (self.month == 1), (self.month - 2) % 12 + 1)

    def has_ended(self, now: datetime, zone: ZoneInfo) -> bool:
        """True once the first moment of the next month has passed in `zone`."""
        return local_date(now, zone) >= self.next().first

    def __str__(self) -> str:
        return self.key


def months_between(first: Month, last: Month) -> list[Month]:
    months = []
    month = first
    while month <= last:
        months.append(month)
        month = month.next()
    return months


def years_between(first: date, last: date) -> list[int]:
    return list(range(first.year, last.year + 1))
