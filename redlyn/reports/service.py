"""Report numbers: totals by category, car and period; Schedule C lines; the year-end check.

- Every query is scoped to one user (user_id), and works in that user's local dates
  (periods.py): a trip counts on the local day it started.
- Miles are summed at full precision (math.fsum) and never rounded here; the API sends them
  as they are and the app rounds for display.
- Money is worked out in Decimal and rounded half-up to whole cents once per rate period. IRS
  rates are in mills (thousandths of a dollar per mile). A drive uses the rate in force on its
  local date: the user's own rates for that tax year, else Redlyn's built-in IRS rates
  (settings/rates.py). The IRS can change the rate mid-year (2026: 72.5 cents to June 30, 76
  cents from July 1).
- Schedule C, Part IV: Business is line 44a, Commute 44b, Personal 44c ("Other").
  Unanswered miles are on no line until they're sorted.

Trips are read through redlyn.trips.queries and the time zone through driving.zones (the same
helpers the trips list uses), so a report and the app's lists always count the same trips.
"""

from __future__ import annotations

import itertools
import math
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.errors import ApiError
from ..models import Car, MonthClose, Place, Trip, User
from ..settings import rates
from ..settings.rates import RateBook, RatePeriod
from ..trips import queries as trip_queries
from . import odometer
from .periods import (
    Bucket,
    Month,
    Period,
    buckets,
    check_range,
    check_year,
    invalid,
    local_date,
    months_between,
    user_zone,
    utc_bounds,
)

CATEGORIES = ("business", "commute", "personal")
UNANSWERED = "unanswered"
SCHEDULE_C_LINE = {"business": "44a", "commute": "44b", "personal": "44c"}
TAG_LABELS = {"business": "Business", "commute": "Commute", "personal": "Personal"}
UNANSWERED_LABEL = "Needs an answer"
UNKNOWN_CAR_NAME = "Unknown car"


def category_of(tag: str | None) -> str:
    """business, commute or personal; anything else (null, or a value from a newer app) still
    needs a person, so it counts as unanswered."""
    return tag if tag in CATEGORIES else UNANSWERED


def parse_tag(raw: str | None) -> str | None:
    """The optional ?tag= filter. Empty means all."""
    if not raw:
        return None
    if raw not in CATEGORIES:
        raise invalid("tag: Use business, commute or personal.")
    return raw


# Tallies


class Tally:
    """Miles by category and trip counts for one slice of trips."""

    def __init__(self) -> None:
        self._miles: dict[str, list[float]] = {name: [] for name in (*CATEGORIES, UNANSWERED)}
        self.trips = 0
        self.unanswered_trips = 0

    def add(self, tag: str | None, miles: float) -> None:
        category = category_of(tag)
        self._miles[category].append(miles)
        self.trips += 1
        if category == UNANSWERED:
            self.unanswered_trips += 1

    def miles(self, category: str) -> float:
        return math.fsum(self._miles[category])

    @property
    def business(self) -> float:
        return self.miles("business")

    @property
    def commute(self) -> float:
        return self.miles("commute")

    @property
    def personal(self) -> float:
        return self.miles("personal")

    @property
    def unanswered(self) -> float:
        return self.miles(UNANSWERED)

    @property
    def all(self) -> float:
        return math.fsum(itertools.chain.from_iterable(self._miles.values()))

    def snapshot(self) -> dict[str, Any]:
        """The month-close shape: business, commute, personal, unanswered, all, trips."""
        return {
            "business": self.business,
            "commute": self.commute,
            "personal": self.personal,
            "unanswered": self.unanswered,
            "all": self.all,
            "trips": self.trips,
        }


# Trips


@dataclass(frozen=True)
class CarFilter:
    """?carId=: every car (the default), one of the user's cars, or "unknown" (no car)."""

    car_id: str | None = None
    unknown: bool = False

    @property
    def is_all(self) -> bool:
        return self.car_id is None and not self.unknown


ALL_CARS = CarFilter()


def car_filter(db: Session, user_id: str, raw: str | None) -> CarFilter:
    if not raw:
        return ALL_CARS
    if raw == "unknown":
        return CarFilter(unknown=True)
    # A deleted car still has its history, so its trips can still be reported on.
    found = db.scalar(select(Car.id).where(Car.id == raw, Car.user_id == user_id))
    if found is None:
        raise ApiError(404, "not_found", "That car isn't in your garage.")
    return CarFilter(car_id=found)


@dataclass(frozen=True)
class TripLine:
    """One trip as reports see it. `day` is the local date it started."""

    id: str
    car_id: str | None
    started_at: datetime
    ended_at: datetime
    day: date
    miles: float
    tag: str | None
    purpose: str | None = None
    notes: str | None = None
    start_place_id: str | None = None
    end_place_id: str | None = None
    start_address: str | None = None
    end_address: str | None = None
    start_lat: float | None = None
    start_lon: float | None = None
    end_lat: float | None = None
    end_lon: float | None = None
    miles_source: str = "gps"
    # The part of `miles` that's a map route standing in for missing GPS (trip.estimatedGaps).
    estimated_miles: float | None = None

    @property
    def category(self) -> str:
        return category_of(self.tag)


_TRIP_COLUMNS = (
    Trip.id,
    Trip.car_id,
    Trip.started_at,
    Trip.ended_at,
    Trip.miles,
    Trip.tag,
    Trip.purpose,
    Trip.notes,
    Trip.start_place_id,
    Trip.end_place_id,
    Trip.start_address,
    Trip.end_address,
    Trip.start_lat,
    Trip.start_lon,
    Trip.end_lat,
    Trip.end_lon,
    Trip.miles_source,
    Trip.estimated_gaps,
)


def load_trips(
    db: Session,
    user_id: str,
    first: date,
    last: date,
    zone: ZoneInfo,
    *,
    car: CarFilter = ALL_CARS,
    tag: str | None = None,
) -> list[TripLine]:
    """The user's trips that started on local dates first..last, oldest first. No deleted ones."""
    start, end = utc_bounds(first, last, zone)
    conditions = trip_queries.where(
        user_id, start=start, end=end, car_id=car.car_id, unknown_car=car.unknown, tag=tag
    )
    return [
        TripLine(
            id=row.id,
            car_id=row.car_id,
            started_at=row.started_at,
            ended_at=row.ended_at,
            day=local_date(row.started_at, zone),
            miles=float(row.miles or 0.0),
            tag=row.tag,
            purpose=row.purpose,
            notes=row.notes,
            start_place_id=row.start_place_id,
            end_place_id=row.end_place_id,
            start_address=row.start_address,
            end_address=row.end_address,
            start_lat=row.start_lat,
            start_lon=row.start_lon,
            end_lat=row.end_lat,
            end_lon=row.end_lon,
            miles_source=row.miles_source,
            estimated_miles=(
                sum(gap["routeMiles"] for gap in row.estimated_gaps) if row.estimated_gaps else None
            ),
        )
        for row in trip_queries.columns(db, conditions, *_TRIP_COLUMNS)
    ]


def unanswered_count(db: Session, user_id: str) -> tuple[int, float]:
    """Every trip still waiting for an answer (any date): how many, and their miles."""
    return trip_queries.needs_answer(db, user_id)


# Cars and places


def cars_by_id(db: Session, user_id: str, ids: Iterable[str | None] | None = None) -> dict:
    """The user's cars (deleted ones too: their trips still need a name). All, or just `ids`."""
    stmt = select(Car).where(Car.user_id == user_id)
    if ids is not None:
        wanted = {car_id for car_id in ids if car_id}
        if not wanted:
            return {}
        stmt = stmt.where(Car.id.in_(wanted))
    return {car.id: car for car in db.scalars(stmt)}


def car_name(cars: Mapping[str, Car], car_id: str | None) -> str:
    car = cars.get(car_id) if car_id else None
    return car.name if car is not None else UNKNOWN_CAR_NAME


def car_sort_key(car_id: str | None, name: str) -> tuple[bool, str, str]:
    """Cars by name, with Unknown car last."""
    return (car_id is None, name.casefold(), car_id or "")


def place_names(db: Session, user_id: str, trips: Iterable[TripLine]) -> dict[str, str]:
    ids = {pid for t in trips for pid in (t.start_place_id, t.end_place_id) if pid}
    if not ids:
        return {}
    rows = db.execute(
        select(Place.id, Place.name).where(Place.user_id == user_id, Place.id.in_(ids))
    )
    return {row.id: row.name for row in rows}


def location_label(
    place_name: str | None, address: str | None, lat: float | None, lon: float | None
) -> str:
    """How a log names a trip's end: the saved place, else the address, else the coordinates."""
    if place_name:
        return place_name
    if address:
        return address
    if lat is not None and lon is not None:
        return f"{lat:.5f}, {lon:.5f}"
    return ""


def trip_from(trip: TripLine, places: Mapping[str, str]) -> str:
    return location_label(
        places.get(trip.start_place_id or ""), trip.start_address, trip.start_lat, trip.start_lon
    )


def trip_to(trip: TripLine, places: Mapping[str, str]) -> str:
    return location_label(
        places.get(trip.end_place_id or ""), trip.end_address, trip.end_lat, trip.end_lon
    )


# IRS rates and the deduction


def rate_book(db: Session, user_id: str, years: Iterable[int]) -> RateBook:
    """The rate in force on every day of these tax years (settings/rates.py): the user's own
    rates for a year, else Redlyn's built-in IRS rates, else none."""
    return rates.rate_book(db, user_id, years)


def mileage_cents(miles: float, rate_mills: int) -> int:
    """miles x rate, in whole cents, rounded half-up. repr() keeps 412.3 as 412.3, not 412.29..."""
    exact = Decimal(repr(miles)) * Decimal(rate_mills) / Decimal(10)
    return int(exact.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def dollars(cents: int) -> float:
    return cents / 100


def rate_dollars(mills: int) -> float:
    return mills / 1000


@dataclass(frozen=True)
class PeriodDeduction:
    """Business miles on the days one rate was in force (clipped to the report's range)."""

    start: date
    end: date
    business_miles: float
    rate_mills: int | None  # None: no rate for these days
    amount_cents: int
    source: str  # "user" (their own rate), "irs" (built in) or "none"


@dataclass(frozen=True)
class YearDeduction:
    tax_year: int
    business_miles: float
    # The rate when one rate covers all of the year's business miles here; None when the IRS
    # changed it during the range (see `periods`) or when there's no rate.
    rate_mills: int | None
    amount_cents: int
    periods: list[PeriodDeduction]

    @property
    def missing(self) -> bool:
        return any(period.rate_mills is None for period in self.periods)

    @property
    def rates(self) -> list[int]:
        """The distinct rates used, in date order."""
        return list(dict.fromkeys(p.rate_mills for p in self.periods if p.rate_mills is not None))


@dataclass(frozen=True)
class Deduction:
    amount_cents: int
    by_year: list[YearDeduction]
    missing_rates: list[int]


def deduction_for(
    business: Iterable[tuple[date, float]], book: RateBook, first: date, last: date
) -> Deduction:
    """The standard mileage deduction for business drives: (local date, miles) each.

    Each drive is priced at the rate in force on its local date. Miles are added up per rate
    period and each period is rounded to the cent once, then the periods are added: one line
    per tax year with business drives in first..last, oldest first, each with its periods.
    Days with no rate count as $0 and put their year in missing_rates.
    """
    miles: dict[tuple[int, date], list[float]] = defaultdict(list)
    periods: dict[tuple[int, date], RatePeriod] = {}
    for day, trip_miles in business:
        period = book.on(day)
        key = (day.year, period.start)
        miles[key].append(trip_miles)
        periods[key] = period

    by_year: list[YearDeduction] = []
    for year, keys in itertools.groupby(sorted(miles), key=lambda key: key[0]):
        lines = []
        for key in keys:
            period = periods[key]
            total = math.fsum(miles[key])
            cents = mileage_cents(total, period.mills) if period.mills is not None else 0
            lines.append(
                PeriodDeduction(
                    max(period.start, first),
                    min(period.end, last),
                    total,
                    period.mills,
                    cents,
                    period.source,
                )
            )
        used = {line.rate_mills for line in lines}
        single = next(iter(used)) if len(used) == 1 else None
        by_year.append(
            YearDeduction(
                year,
                math.fsum(line.business_miles for line in lines),
                single,
                sum(line.amount_cents for line in lines),
                lines,
            )
        )
    missing = [line.tax_year for line in by_year if line.missing]
    return Deduction(sum(line.amount_cents for line in by_year), by_year, missing)


def trip_deduction(trip: TripLine, book: RateBook) -> tuple[int, int] | None:
    """A business drive's own rate and deduction, (mills, cents), for its line in the CSV.
    None for other drives and for days with no rate. A period's total is rounded once, so the
    drives' cents can add up to a cent or two away from it."""
    if trip.category != "business":
        return None
    period = book.on(trip.day)
    if period.mills is None:
        return None
    return period.mills, mileage_cents(trip.miles, period.mills)


# Totals


@dataclass
class CarTally:
    car_id: str | None
    name: str
    tally: Tally


@dataclass
class TotalsReport:
    first: date
    last: date
    zone: ZoneInfo
    totals: Tally
    by_car: list[CarTally]
    buckets: list[tuple[Period, Tally]]
    deduction: Deduction


def totals_report(
    db: Session,
    user_id: str,
    first: date,
    last: date,
    *,
    bucket: Bucket = "none",
    car: CarFilter = ALL_CARS,
    zone: ZoneInfo | None = None,
) -> TotalsReport:
    """GET /api/reports/totals, and the running totals in the daily email."""
    check_range(first, last)
    zone = zone or user_zone(db, user_id)
    periods = buckets(first, last, bucket)
    starts = [period.start for period in periods]
    per_bucket = [Tally() for _ in periods]
    totals = Tally()
    per_car: dict[str | None, Tally] = {}
    business: list[tuple[date, float]] = []

    for trip in load_trips(db, user_id, first, last, zone, car=car):
        totals.add(trip.tag, trip.miles)
        per_car.setdefault(trip.car_id, Tally()).add(trip.tag, trip.miles)
        if periods:
            per_bucket[bisect_right(starts, trip.day) - 1].add(trip.tag, trip.miles)
        if trip.category == "business":
            business.append((trip.day, trip.miles))

    book = rate_book(db, user_id, {day.year for day, _ in business})
    deduction = deduction_for(business, book, first, last)
    cars = cars_by_id(db, user_id, per_car)
    by_car = [CarTally(car_id, car_name(cars, car_id), tally) for car_id, tally in per_car.items()]
    by_car.sort(key=lambda c: car_sort_key(c.car_id, c.name))
    return TotalsReport(
        first, last, zone, totals, by_car, list(zip(periods, per_bucket, strict=True)), deduction
    )


def month_snapshot(db: Session, user_id: str, month: Month, zone: ZoneInfo) -> dict[str, Any]:
    """A month's totals, as frozen into a monthClose."""
    tally = Tally()
    for trip in load_trips(db, user_id, month.first, month.last, zone):
        tally.add(trip.tag, trip.miles)
    return tally.snapshot()


# Schedule C


@dataclass
class Vehicle:
    car_id: str | None
    name: str
    placed_in_service_on: date | None
    tally: Tally


@dataclass
class ScheduleC:
    year: int
    vehicles: list[Vehicle]
    unanswered_trips: int
    missing_rate: bool


def schedule_c(db: Session, user_id: str, year: int, zone: ZoneInfo | None = None) -> ScheduleC:
    """Lines 43 and 44a-c for each vehicle driven in `year` (Schedule C Part IV covers one
    vehicle; with more, the same lines go on Form 4562 Part V). Trips with no car get an
    "Unknown car" block so nothing goes missing; the app asks the user to pick the car."""
    check_year(year)
    zone = zone or user_zone(db, user_id)
    per_car: dict[str | None, Tally] = {}
    unanswered = 0
    for trip in load_trips(db, user_id, date(year, 1, 1), date(year, 12, 31), zone):
        per_car.setdefault(trip.car_id, Tally()).add(trip.tag, trip.miles)
        unanswered += trip.category == UNANSWERED
    cars = cars_by_id(db, user_id, per_car)
    vehicles = [
        Vehicle(
            car_id,
            car_name(cars, car_id),
            cars[car_id].placed_in_service_on if car_id in cars else None,
            tally,
        )
        for car_id, tally in per_car.items()
    ]
    vehicles.sort(key=lambda v: car_sort_key(v.car_id, v.name))
    missing_rate = rate_book(db, user_id, [year]).missing(year)
    return ScheduleC(year, vehicles, unanswered, missing_rate)


# Year-end check


@dataclass
class CarYear:
    car_id: str
    name: str
    odometer_start: float | None
    odometer_end: float | None
    tracked_miles: float

    @property
    def odometer_miles(self) -> float | None:
        if self.odometer_start is None or self.odometer_end is None:
            return None
        return self.odometer_end - self.odometer_start

    @property
    def gap_miles(self) -> float | None:
        miles = self.odometer_miles
        return None if miles is None else miles - self.tracked_miles


@dataclass
class YearEnd:
    year: int
    ready: bool
    unanswered_trips: int
    months_not_closed: list[str]
    missing_rate: bool
    cars: list[CarYear] = field(default_factory=list)


def year_end(db: Session, user: User, year: int, now: datetime) -> YearEnd:
    """The Dec 31 check: is the year ready for taxes?

    Ready means the year is over, no trip in it still needs an answer, every month the user
    was driving with Redlyn is closed, and the year's IRS rate is set. The months that need
    closing run from when the account was made (or the first trip in the year, if earlier) to
    December, or to the current month while the year is still going.

    Per car: the odometer at the start and end of the year (from month-close photos, service
    records, fill-ups or the car's baseline; see odometer.py), the miles Redlyn tracked, and
    the gap between the two: miles driven that Redlyn didn't see.
    """
    check_year(year)
    zone = user_zone(db, user.id)
    today = local_date(now, zone)
    year_first, year_last = date(year, 1, 1), date(year, 12, 31)
    year_over = today > year_last

    trips = load_trips(db, user.id, year_first, year_last, zone)
    unanswered = sum(trip.category == UNANSWERED for trip in trips)

    started = local_date(user.created_at, zone)
    if trips and trips[0].day < started:
        started = trips[0].day
    first_month = Month.of(max(started, year_first))
    last_month = Month(year, 12) if year_over else Month.of(today)
    needed = months_between(first_month, last_month) if started <= year_last else []
    closed = set(
        db.scalars(
            select(MonthClose.month).where(
                MonthClose.user_id == user.id,
                MonthClose.deleted_at.is_(None),
                MonthClose.closed_at.is_not(None),
                MonthClose.month.like(f"{year:04d}-%"),
            )
        )
    )
    not_closed = [month.key for month in needed if month.key not in closed]
    missing_rate = rate_book(db, user.id, [year]).missing(year)

    cars = _year_cars(db, user.id, year, trips, zone, today)
    return YearEnd(
        year=year,
        ready=year_over and unanswered == 0 and not not_closed and not missing_rate,
        unanswered_trips=unanswered,
        months_not_closed=not_closed,
        missing_rate=missing_rate,
        cars=cars,
    )


def _year_cars(
    db: Session, user_id: str, year: int, trips: list[TripLine], zone: ZoneInfo, today: date
) -> list[CarYear]:
    """Cars driven in the year, plus every car the user had on the road that year (a car
    nobody tracked, like a partner's, shows up with all of its miles as the gap)."""
    year_first, year_last = date(year, 1, 1), date(year, 12, 31)
    tracked: dict[str, list[float]] = defaultdict(list)
    for trip in trips:
        if trip.car_id:
            tracked[trip.car_id].append(trip.miles)

    cars = cars_by_id(db, user_id)
    chosen = []
    for car in cars.values():
        on_the_road = (
            car.deleted_at is None
            and (car.sold_on is None or car.sold_on >= year_first)
            and local_date(car.created_at, zone) <= year_last
        )
        if car.id in tracked or on_the_road:
            chosen.append(car)
    if not chosen:
        return []

    ids = [car.id for car in chosen]
    readings = odometer.readings_for_cars(db, user_id, ids, zone)
    lines = odometer.mileage_lines(db, user_id, ids, zone)
    end_day = min(year_last, today)
    result = []
    for car in chosen:
        car_readings = readings.get(car.id, [])
        line = lines.get(car.id, odometer.MileageLine([]))
        result.append(
            CarYear(
                car_id=car.id,
                name=car.name,
                odometer_start=odometer.estimate_at_end_of(
                    year_first - timedelta(days=1), car_readings, line
                ),
                odometer_end=odometer.estimate_at_end_of(end_day, car_readings, line),
                tracked_miles=math.fsum(tracked.get(car.id, ())),
            )
        )
    result.sort(key=lambda c: car_sort_key(c.car_id, c.name))
    return result
