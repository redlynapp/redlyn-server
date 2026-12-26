"""MPG and fuel cost per mile, by the full-tank method.

A **stretch** runs from one full-tank fill-up to the next. Its gallons are everything put in
after the first full tank, up to and including the next one (partial fills in between count:
that fuel was burned in the stretch too). Its miles, in order of preference (docs/API.md, GET
/api/fuel/stats):
1. the odometer difference, when both full tanks have a reading;
2. the trip meter: each fill-up's `trip_miles` is the miles on the tank that ran out there, so
   the stretch is the sum over every fill-up after the first, when each one has it;
3. the tracked trip miles between them.
MPG = miles / gallons. Fill-ups are put in date order first, so ones entered out of order (an
old stack of receipts scanned after newer fill-ups) land where they belong.

A stretch is left out, rather than guessed, when a fill-up in it has no gallons, when the
odometer goes backwards, or when no miles were tracked. Fill-ups before the first full tank only
set the starting line. Electric cars have no MPG.

A lost receipt counts two tanks' miles against one tank's gallons, so a stretch can read about
double. A stretch far above the car's usual stays in the miles but is left out of average MPG,
last MPG and cost per mile (mpg_left_out). `mpg_confirmed` on the closing fill-up says it's right
and counts it.

For a date range, fill-ups, gallons and spend are what was bought in the range; miles, MPG and
cost per mile come from the stretches that end in it.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from statistics import median

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..garage.odometer import trip_miles
from ..models import Car, FuelFillup

MAX_MPG = 1000
"""A generous sanity ceiling, not an efficiency target. Above this, the readings need fixing.
Keep the fill-ups, but omit the implausible stretch from MPG and cost-per-mile estimates."""

USUAL_FACTOR = 1.6
"""A tank above this many times the car's usual is left out: a lost receipt makes about double,
and a highway tank stays under this."""
MIN_OTHER_TANKS = 3
"""How many other tanks it takes to have a usual, the median of them."""
CEILINGS = {"gas": 70.0, "diesel": 70.0, "hybrid": 90.0}
"""With too little history: what a car can plausibly get in a tank."""
DEFAULT_CEILING = 90.0
"""The same, when the car's fuel type isn't known."""


def mpg_left_out(
    mpgs: Sequence[float], confirmed: Sequence[bool], fuel_type: str | None
) -> list[str | None]:
    """Why each tank is left out of the average ("above_usual" or "above_ceiling"), or None when
    it counts. A plug-in hybrid can read anything after miles on the charger, so it isn't judged."""
    if fuel_type == "plugin_hybrid":
        return [None] * len(mpgs)
    ceiling = CEILINGS.get(fuel_type or "", DEFAULT_CEILING)
    reasons: list[str | None] = []
    for index, mpg in enumerate(mpgs):
        others = [*mpgs[:index], *mpgs[index + 1 :]]
        if confirmed[index]:
            reasons.append(None)
        elif len(others) >= MIN_OTHER_TANKS:
            reasons.append("above_usual" if mpg > median(others) * USUAL_FACTOR else None)
        else:
            reasons.append("above_ceiling" if mpg > ceiling else None)
    return reasons


@dataclass(frozen=True)
class Stretch:
    start: FuelFillup
    end: FuelFillup
    miles: float
    gallons: float
    cost_cents: int | None  # None when a fill-up in it has no total
    measured_by: str  # odometer | trip_meter | trips
    left_out: str | None = None  # above_usual | above_ceiling: not in average MPG or cost per mile

    @property
    def mpg(self) -> float:
        return self.miles / self.gallons


@dataclass(frozen=True)
class FuelStats:
    fillups: int
    gallons: float | None
    spend: float | None
    miles: float | None
    mpg: float | None
    cost_per_mile: float | None
    last_mpg: float | None


def live_fillups(db: Session, car: Car) -> list[FuelFillup]:
    rows = db.scalars(
        select(FuelFillup).where(
            FuelFillup.user_id == car.user_id,
            FuelFillup.car_id == car.id,
            FuelFillup.deleted_at.is_(None),
        )
    )
    return sorted(rows, key=_order)


def stretches(db: Session, car: Car, fillups: list[FuelFillup]) -> list[Stretch]:
    out: list[Stretch] = []
    anchor: FuelFillup | None = None
    pending: list[FuelFillup] = []
    for fill in sorted(fillups, key=_order):
        if anchor is None:
            if fill.is_full_tank:
                anchor = fill
            continue
        pending.append(fill)
        if fill.is_full_tank:
            stretch = _measure(db, car, anchor, pending)
            if stretch is not None:
                out.append(stretch)
            anchor, pending = fill, []
    reasons = mpg_left_out(
        [s.mpg for s in out], [bool(s.end.mpg_confirmed) for s in out], car.fuel_type
    )
    return [replace(s, left_out=reason) for s, reason in zip(out, reasons, strict=True)]


def stats(
    db: Session,
    car: Car,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
) -> FuelStats:
    """Fuel numbers for fill-ups in [start, end) (UTC; None = open)."""
    fills = live_fillups(db, car)

    def inside(fill: FuelFillup) -> bool:
        return (start is None or fill.filled_at >= start) and (end is None or fill.filled_at < end)

    bought = [f for f in fills if inside(f)]
    measured = [s for s in stretches(db, car, fills) if inside(s.end)]

    gallons = [f.gallons for f in bought if f.gallons is not None]
    spend = [f.total_cents for f in bought if f.total_cents is not None]
    miles = sum(s.miles for s in measured)
    electric = car.fuel_type == "electric"
    counted = [s for s in measured if s.left_out is None]
    mpg = (
        sum(s.miles for s in counted) / sum(s.gallons for s in counted)
        if counted and not electric
        else None
    )
    costed = [s for s in counted if s.cost_cents is not None]
    costed_miles = sum(s.miles for s in costed)
    cost_per_mile = (
        sum(s.cost_cents for s in costed) / 100 / costed_miles if costed and costed_miles else None
    )
    last = counted[-1].mpg if counted and not electric else None
    return FuelStats(
        fillups=len(bought),
        gallons=round(sum(gallons), 3) if gallons else None,
        spend=round(sum(spend) / 100, 2) if spend else None,
        miles=round(miles, 3) if measured else None,
        mpg=round(mpg, 1) if mpg is not None else None,
        cost_per_mile=round(cost_per_mile, 3) if cost_per_mile is not None else None,
        last_mpg=round(last, 1) if last is not None else None,
    )


def _measure(db: Session, car: Car, start: FuelFillup, between: list[FuelFillup]) -> Stretch | None:
    if any(f.gallons is None for f in between):
        return None
    gallons = sum(f.gallons for f in between)  # type: ignore[misc]  # checked above
    if gallons <= 0:
        return None
    end = between[-1]
    if start.odometer is not None and end.odometer is not None:
        miles, measured_by = end.odometer - start.odometer, "odometer"
    elif all(f.trip_miles is not None for f in between):
        miles, measured_by = sum(f.trip_miles for f in between), "trip_meter"  # type: ignore[misc]
    else:
        miles, measured_by = trip_miles(db, car, start.filled_at, end.filled_at), "trips"
    if miles <= 0:
        return None
    mpg = miles / gallons
    if not math.isfinite(mpg) or mpg > MAX_MPG:
        return None
    costs = [f.total_cents for f in between]
    cost = sum(costs) if all(c is not None for c in costs) else None  # type: ignore[arg-type]
    return Stretch(start, end, miles, gallons, cost, measured_by)


def _order(fill: FuelFillup) -> tuple:
    return (fill.filled_at, fill.odometer if fill.odometer is not None else -1.0, fill.id)
