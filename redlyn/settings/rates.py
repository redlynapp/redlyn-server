"""Which IRS business rate is in force on a day, and the periods an `irsRate` record holds.

For a local date in tax year Y:
1. the user's own rate for Y (their newest live `irsRate` record for Y), whose periods cover the
   whole year, January 1 to December 31, with no gaps or overlaps (checked when it's saved);
2. otherwise Redlyn's built-in IRS rates (irs_defaults.py);
3. otherwise no rate: the deduction for those miles is $0 and the year is in `missingRates`.

A trip's deduction uses the rate on the local date it started in the user's time zone (the same
day reports count it on), so a drive at 11:50 PM on June 30, 2026 in Los Angeles is a 72.5-cent
mile even though it's already July 1 in UTC.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import IrsRate
from .irs_defaults import irs_periods

Source = Literal["user", "irs", "none"]

MAX_PERIODS = 12
"""A year split more ways than months is a typing mistake, not a rate schedule."""


@dataclass(frozen=True)
class RatePeriod:
    """A run of local dates (both inclusive) with one rate. `mills` is None when there's no
    rate for these days."""

    start: date
    end: date
    mills: int | None
    source: Source

    def __contains__(self, day: date) -> bool:
        return self.start <= day <= self.end


# --- Stored periods ---------------------------------------------------------------------------
# irs_rates.periods holds [{"from": "2026-01-01", "to": "2026-06-30", "mills": 725}, ...].


def whole_year(year: int, mills: int) -> list[dict[str, Any]]:
    """The stored form of one rate for a whole tax year."""
    return [{"from": f"{year:04d}-01-01", "to": f"{year:04d}-12-31", "mills": mills}]


def stored_periods(row: IrsRate) -> list[tuple[date, date, int]]:
    """A record's periods as (start, end, mills), oldest first. A record without readable
    periods (written before they existed) is its business rate for the whole year."""
    found: list[tuple[date, date, int]] = []
    for item in row.periods or ():
        try:
            start = date.fromisoformat(item["from"])
            end = date.fromisoformat(item["to"])
            mills = int(item["mills"])
        except (KeyError, TypeError, ValueError):
            continue
        found.append((start, end, mills))
    if not found:
        return [(date(row.tax_year, 1, 1), date(row.tax_year, 12, 31), row.business_rate_mills)]
    return sorted(found)


def check_year_periods(year: int, periods: Sequence[tuple[date, date, int]]) -> str | None:
    """Why these periods can't be a tax year's rates, or None if they can.

    They must be in `year`, run from January 1 to December 31, and follow each other day after
    day: no overlaps and no gaps, so every day of the year has exactly one rate.
    """
    if not periods:
        return "Send at least one period."
    if len(periods) > MAX_PERIODS:
        return f"Use at most {MAX_PERIODS} periods in a year."
    ordered = sorted(periods)
    for start, end, _ in ordered:
        if end < start:
            return f"{start.isoformat()} to {end.isoformat()}: the end is before the start."
        if start.year != year or end.year != year:
            return f"Every period must be in {year}, the record's taxYear."
    if ordered[0][0] != date(year, 1, 1):
        return f"The first period must start on {year}-01-01."
    if ordered[-1][1] != date(year, 12, 31):
        return f"The last period must end on {year}-12-31."
    for (_, end, _), (start, _, _) in zip(ordered, ordered[1:], strict=False):
        if start <= end:
            return f"Periods overlap on {start.isoformat()}."
        if start != end + timedelta(days=1):
            gap_end = start - timedelta(days=1)
            return (
                f"{(end + timedelta(days=1)).isoformat()} to {gap_end.isoformat()} has no rate. "
                "Leave no gaps."
            )
    return None


# --- The rates in force -----------------------------------------------------------------------


@dataclass(frozen=True)
class RateBook:
    """Each asked-for tax year's rates, January 1 to December 31 with no gaps."""

    years: Mapping[int, tuple[RatePeriod, ...]]

    def periods(self, year: int) -> tuple[RatePeriod, ...]:
        found = self.years.get(year)
        if found is None:
            raise KeyError(f"tax year {year} wasn't loaded")
        return found

    def on(self, day: date) -> RatePeriod:
        """The rate period holding a local date."""
        periods = self.periods(day.year)
        index = bisect_right([period.start for period in periods], day) - 1
        return periods[index]

    def missing(self, year: int) -> bool:
        """True when some day of the year has no rate."""
        return any(period.mills is None for period in self.periods(year))


def user_records(db: Session, user_id: str, years: Iterable[int]) -> dict[int, IrsRate]:
    """The user's record for each tax year that has one. Two for a year (made on two phones
    before they synced): the most recently changed wins."""
    wanted = set(years)
    if not wanted:
        return {}
    stmt = (
        select(IrsRate)
        .where(
            IrsRate.user_id == user_id,
            IrsRate.deleted_at.is_(None),
            IrsRate.tax_year.in_(wanted),
        )
        .order_by(IrsRate.updated_at, IrsRate.created_at, IrsRate.id)
    )
    return {row.tax_year: row for row in db.scalars(stmt)}


def year_periods(year: int, record: IrsRate | None) -> tuple[RatePeriod, ...]:
    """A tax year's rates, every day covered: the user's record, else the IRS table, with any
    day neither covers as a period with no rate."""
    if record is not None:
        given = [RatePeriod(s, e, m, "user") for s, e, m in stored_periods(record)]
    else:
        given = [RatePeriod(p.start, p.end, p.mills, "irs") for p in irs_periods(year)]
    return _fill(year, given)


def _fill(year: int, given: list[RatePeriod]) -> tuple[RatePeriod, ...]:
    """The periods clipped to the year, earliest first, with gaps as no-rate periods. Records
    are checked when saved, so clipping and gaps only matter for data from somewhere else."""
    first, last = date(year, 1, 1), date(year, 12, 31)
    result: list[RatePeriod] = []
    cursor = first
    for period in sorted(given, key=lambda p: (p.start, p.end)):
        start, end = max(period.start, cursor), min(period.end, last)
        if end < start:
            continue
        if start > cursor:
            result.append(RatePeriod(cursor, start - timedelta(days=1), None, "none"))
        result.append(RatePeriod(start, end, period.mills, period.source))
        cursor = end + timedelta(days=1)
        if cursor > last:
            break
    if cursor <= last:
        result.append(RatePeriod(cursor, last, None, "none"))
    return tuple(result)


def rate_book(db: Session, user_id: str, years: Iterable[int]) -> RateBook:
    wanted = sorted(set(years))
    records = user_records(db, user_id, wanted)
    return RateBook({year: year_periods(year, records.get(year)) for year in wanted})


def rate_on(db: Session, user_id: str, day: date) -> RatePeriod:
    """The rate in force for one user on one local date."""
    return rate_book(db, user_id, [day.year]).on(day)
