"""Odometer readings and estimates, for the year-end check, the mileage log and the daily email.

A car's known readings come from:
- month close: the photo taken on the 1st, counted as the end of the month it closes, or, when
  it says when it was taken (`measuredAt`, a month closed late), at that moment;
- service records with an odometer, on their date;
- fuel fill-ups with an odometer, at the moment of the fill-up;
- the Tesla link's daily reading (tesla/), at the moment it was read;
- the car's baseline (`odometerBaseline` on `odometerBaselineOn`, or the day the car was added).

A reading dated D is taken as the odometer at the end of day D. A reading with a time (a fill-up,
a late month close, a Tesla reading) is carried to the end of its day with the miles tracked
after it that day, so a 9 AM fill-up isn't mistaken for the evening's odometer. The estimate at
the end of a day is the reading on that day if there is one; else the latest earlier reading
plus the miles Redlyn tracked since; else the next reading minus the miles tracked before it.
So the gap between odometer miles and tracked miles only shows up between real readings, never
from an estimate.

Tracked miles come from redlyn.trips.queries, like everywhere else.

Note: the garage's live estimate (garage/odometer.py, GET /api/garage/status) counts a dated
reading from the start of its day, this one from the end of it (a year-end check asks "what did
it read when the day was over"). They only differ for drives on the day of a reading.
"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.errors import ApiError
from ..models import Car, FuelFillup, MonthClose, MonthCloseOdometer, ServiceRecord
from ..trips import queries as trip_queries
from .periods import Month, local_date


@dataclass(frozen=True, order=True)
class Reading:
    on: date
    odometer: float
    source: str  # month_close | service | fuel | tesla | baseline


def readings_for_cars(
    db: Session, user_id: str, car_ids: Iterable[str], zone: ZoneInfo
) -> dict[str, list[Reading]]:
    """Every known reading per car, oldest first."""
    ids = set(car_ids)
    found: dict[str, list[Reading]] = defaultdict(list)
    if not ids:
        return found

    for car in db.scalars(select(Car).where(Car.user_id == user_id, Car.id.in_(ids))):
        if car.odometer_baseline is not None:
            on = car.odometer_baseline_on or local_date(car.created_at, zone)
            found[car.id].append(Reading(on, float(car.odometer_baseline), "baseline"))

    def end_of_day(car_id: str, at: datetime) -> tuple[date, float]:
        """A timed reading as the odometer at the end of its local day."""
        on = local_date(at, zone)
        midnight = datetime.combine(on + timedelta(days=1), time.min, tzinfo=zone).astimezone(UTC)
        return on, trip_queries.car_miles(db, user_id, car_id, at, midnight)

    month_rows = db.execute(
        select(
            MonthCloseOdometer.car_id,
            MonthCloseOdometer.odometer,
            MonthCloseOdometer.measured_at,
            MonthClose.month,
        )
        .join(MonthClose, MonthClose.id == MonthCloseOdometer.month_close_id)
        .where(
            MonthCloseOdometer.user_id == user_id,
            MonthClose.user_id == user_id,
            MonthCloseOdometer.deleted_at.is_(None),
            MonthClose.deleted_at.is_(None),
            MonthCloseOdometer.car_id.in_(ids),
        )
    )
    for row in month_rows:
        try:
            month = Month.parse(row.month)
        except ApiError:  # only the server writes months, so this never happens; skip it if so
            continue
        if row.measured_at is not None:
            on, after = end_of_day(row.car_id, row.measured_at)
            found[row.car_id].append(Reading(on, float(row.odometer) + after, "month_close"))
            continue
        found[row.car_id].append(Reading(month.last, float(row.odometer), "month_close"))

    service_rows = db.execute(
        select(ServiceRecord.car_id, ServiceRecord.performed_on, ServiceRecord.odometer).where(
            ServiceRecord.user_id == user_id,
            ServiceRecord.deleted_at.is_(None),
            ServiceRecord.odometer.is_not(None),
            ServiceRecord.car_id.in_(ids),
        )
    )
    for row in service_rows:
        found[row.car_id].append(Reading(row.performed_on, float(row.odometer), "service"))

    fuel_rows = db.execute(
        select(FuelFillup.car_id, FuelFillup.filled_at, FuelFillup.odometer).where(
            FuelFillup.user_id == user_id,
            FuelFillup.deleted_at.is_(None),
            FuelFillup.odometer.is_not(None),
            FuelFillup.car_id.in_(ids),
        )
    )
    for row in fuel_rows:
        on, after = end_of_day(row.car_id, row.filled_at)
        found[row.car_id].append(Reading(on, float(row.odometer) + after, "fuel"))

    from ..tesla.records import readings as tesla_readings

    for row in tesla_readings(db, user_id, ids):
        on, after = end_of_day(row.car_id, row.read_at)
        found[row.car_id].append(Reading(on, row.odometer + after, "tesla"))

    for readings in found.values():
        readings.sort()
    return found


class MileageLine:
    """A car's tracked miles by local date, to answer "how far between these two days?"."""

    def __init__(self, dated_miles: Iterable[tuple[date, float]]) -> None:
        by_day: dict[date, list[float]] = defaultdict(list)
        for day, miles in dated_miles:
            by_day[day].append(miles)
        self._days = sorted(by_day)
        running = 0.0
        self._totals: list[float] = []
        for day in self._days:
            running += math.fsum(by_day[day])
            self._totals.append(running)

    def through(self, day: date) -> float:
        """Miles on days up to and including `day`."""
        index = bisect_right(self._days, day)
        return self._totals[index - 1] if index else 0.0

    def between(self, after: date, through: date) -> float:
        """Miles on days after `after`, up to and including `through`."""
        if through <= after:
            return 0.0
        return self.through(through) - self.through(after)

    def __bool__(self) -> bool:
        return bool(self._days)


def mileage_lines(
    db: Session, user_id: str, car_ids: Iterable[str], zone: ZoneInfo
) -> dict[str, MileageLine]:
    ids = set(car_ids)
    if not ids:
        return {}
    dated: dict[str, list[tuple[date, float]]] = defaultdict(list)
    for car_id, started_at, miles in trip_queries.miles_by_car(db, user_id, ids):
        dated[car_id].append((local_date(started_at, zone), miles))
    return {car_id: MileageLine(dated.get(car_id, ())) for car_id in ids}


def estimate_at_end_of(day: date, readings: list[Reading], line: MileageLine) -> float | None:
    """The odometer at the end of `day`, or None with no readings at all."""
    if not readings:
        return None
    days = [reading.on for reading in readings]
    exact = [reading.odometer for reading in readings if reading.on == day]
    if exact:
        return max(exact)
    before = bisect_left(days, day)
    if before:
        earlier = readings[before - 1]
        return earlier.odometer + line.between(earlier.on, day)
    later = readings[0]
    return max(0.0, later.odometer - line.between(day, later.on))
