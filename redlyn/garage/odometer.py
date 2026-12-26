"""What a car's odometer says, from what Redlyn knows.

A **reading** is a real odometer number at a moment: the car's baseline, a service record, a
fill-up, or a month-close photo. The **estimate** at a moment is the latest reading at or before
it plus the tracked trip miles since (docs/API.md, GET /api/garage/status). Before the first
reading, it works backwards from the earliest one instead, so a reminder made before the baseline
was entered still gets an anchor.

A month close counts from when its reading was taken (`measuredAt`, a month closed late), else
from the start of the 1st. Date-only readings (baseline, service) count from the start of that
local
day: on the day someone enters a baseline, their later drives that day are counted, and nothing
before it exists yet.

Tracked miles come from the trips package (redlyn.trips.queries.car_miles).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.timestamps import utcnow
from ..models import Car, FuelFillup, MonthClose, MonthCloseOdometer, ServiceRecord
from ..trips import queries as trip_queries
from .common import add_months, day_start


@dataclass(frozen=True)
class Reading:
    at: datetime  # aware UTC
    odometer: float
    source: str  # baseline | service | fillup | month_close


def readings(db: Session, car: Car, tz: ZoneInfo) -> list[Reading]:
    """Every odometer reading for the car, oldest first."""
    out: list[Reading] = []
    if car.odometer_baseline is not None:
        at = (
            day_start(car.odometer_baseline_on, tz)
            if car.odometer_baseline_on is not None
            else car.created_at
        )
        out.append(Reading(at, car.odometer_baseline, "baseline"))

    services = db.execute(
        select(ServiceRecord.performed_on, ServiceRecord.odometer).where(
            ServiceRecord.user_id == car.user_id,
            ServiceRecord.car_id == car.id,
            ServiceRecord.deleted_at.is_(None),
            ServiceRecord.odometer.is_not(None),
        )
    )
    out.extend(Reading(day_start(on, tz), odo, "service") for on, odo in services)

    fillups = db.execute(
        select(FuelFillup.filled_at, FuelFillup.odometer).where(
            FuelFillup.user_id == car.user_id,
            FuelFillup.car_id == car.id,
            FuelFillup.deleted_at.is_(None),
            FuelFillup.odometer.is_not(None),
        )
    )
    out.extend(Reading(at, odo, "fillup") for at, odo in fillups)

    closes = db.execute(
        select(MonthClose.month, MonthCloseOdometer.odometer, MonthCloseOdometer.measured_at)
        .join(MonthClose, MonthClose.id == MonthCloseOdometer.month_close_id)
        .where(
            MonthCloseOdometer.user_id == car.user_id,
            MonthCloseOdometer.car_id == car.id,
            MonthCloseOdometer.deleted_at.is_(None),
            MonthClose.deleted_at.is_(None),
        )
    )
    for month, odo, measured_at in closes:
        if measured_at is not None:
            out.append(Reading(measured_at, odo, "month_close"))
            continue
        first = _first_of_next_month(month)
        if first is not None:
            out.append(Reading(day_start(first, tz), odo, "month_close"))

    from ..tesla.records import readings as tesla_readings

    out.extend(
        Reading(r.read_at, r.odometer, "tesla") for r in tesla_readings(db, car.user_id, [car.id])
    )
    out.sort(key=lambda r: (r.at, r.odometer))
    return out


def trip_miles(db: Session, car: Car, start: datetime | None, end: datetime | None) -> float:
    """Tracked miles for this car from trips that started in [start, end)."""
    return trip_queries.car_miles(db, car.user_id, car.id, start, end)


def estimate(
    db: Session,
    car: Car,
    tz: ZoneInfo,
    *,
    at: datetime | None = None,
    known: list[Reading] | None = None,
) -> float | None:
    """The odometer at `at` (default now), or None when there's no reading at all."""
    at = at or utcnow()
    known = readings(db, car, tz) if known is None else known
    if not known:
        return None
    before = [r for r in known if r.at <= at]
    if before:
        latest = max(before, key=lambda r: (r.at, r.odometer))
        return latest.odometer + trip_miles(db, car, latest.at, at)
    earliest = min(known, key=lambda r: (r.at, -r.odometer))
    return max(0.0, earliest.odometer - trip_miles(db, car, at, earliest.at))


def daily_miles(
    db: Session, car: Car, tz: ZoneInfo, *, known: list[Reading] | None = None
) -> float | None:
    """How far the car goes in a typical day, for guessing when a miles reminder comes due.

    Odometer readings at least two weeks apart in the last year win (they count every driver);
    otherwise tracked trips over the last 90 days. None when there's nothing to go on.
    """
    now = utcnow()
    known = readings(db, car, tz) if known is None else known
    recent = [r for r in known if r.at >= now - timedelta(days=365) and r.at <= now]
    if len(recent) >= 2:
        first, last = recent[0], recent[-1]
        days = (last.at - first.at).total_seconds() / 86_400
        if days >= 14 and last.odometer > first.odometer:
            return (last.odometer - first.odometer) / days
    tracked = trip_miles(db, car, now - timedelta(days=90), now)
    return tracked / 90 if tracked > 0 else None


def _first_of_next_month(month: str) -> date | None:
    try:
        year, number = (int(part) for part in month.split("-"))
        return add_months(date(year, number, 1), 1)
    except (ValueError, TypeError):
        return None
