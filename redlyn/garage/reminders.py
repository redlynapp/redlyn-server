"""When reminders come due ("oil every 5,000 mi or 6 months"), worked out against the odometer.

**Next due** (stored as next_due_on / next_due_odometer, read-only on the wire):
- by date: `dueOn`, and last done + `everyMonths` (from the day the reminder was made if it
  was never done);
- by miles: `dueOdometer`, and last done odometer + `everyMiles`. Never done: the odometer
  estimate when it was last done (if only the day is known) or when the reminder was made.
- `dueOn` and `dueOdometer` are one-offs: met once done at or past them, or done any time after
  they were set (finishing early counts). A "last done" sent along when the reminder is made is
  history, not a completion.
Whichever comes first is due; both are reported.

**How close**: days left against the user's local today, miles left against the car's odometer
estimate now. Overdue once either goes below zero. For sorting and "due within N days", a miles
reminder gets an estimated day from how far the car usually goes in a day.

The daily `reminders` job (jobs package) calls recompute_all(); garage writes call recompute()
for what they touched. Stored values change (and sync) only when they really change.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.syncing import touch
from ..core.timestamps import parse_utc, utcnow
from ..models import Car, Document, Reminder
from . import odometer
from .common import add_months, day_start, local_date, local_today, user_zone


@dataclass
class CarFacts:
    """Odometer facts for one car, worked out at most once per request."""

    car: Car
    known: list[odometer.Reading]
    _now: float | None = None
    _now_done: bool = False
    _rate: float | None = None
    _rate_done: bool = False

    def odometer_now(self, db: Session, tz: ZoneInfo) -> float | None:
        if not self._now_done:
            self._now = odometer.estimate(db, self.car, tz, known=self.known)
            self._now_done = True
        return self._now

    def daily_rate(self, db: Session, tz: ZoneInfo) -> float | None:
        if not self._rate_done:
            self._rate = odometer.daily_miles(db, self.car, tz, known=self.known)
            self._rate_done = True
        return self._rate


@dataclass
class Facts:
    """Per-request cache of car facts, keyed by car id."""

    db: Session
    tz: ZoneInfo
    cars: dict[str, CarFacts | None] = field(default_factory=dict)

    def for_car(self, car_id: str | None, user_id: str) -> CarFacts | None:
        if car_id is None:
            return None
        if car_id not in self.cars:
            car = self.db.get(Car, car_id)
            if car is None or car.user_id != user_id:
                self.cars[car_id] = None
            else:
                self.cars[car_id] = CarFacts(car, odometer.readings(self.db, car, self.tz))
        return self.cars[car_id]


def next_due(reminder: Reminder, facts: Facts) -> tuple[date | None, float | None]:
    db, tz = facts.db, facts.tz
    made_at = reminder.created_at or utcnow()

    dates: list[date] = []
    if reminder.due_on is not None and not (
        (reminder.last_done_on is not None and reminder.last_done_on >= reminder.due_on)
        or _done_since_set(reminder, "due_on")
    ):
        dates.append(reminder.due_on)
    if reminder.every_months:
        base_day = reminder.last_done_on or local_date(made_at, tz)
        dates.append(add_months(base_day, reminder.every_months))

    odos: list[float] = []
    if reminder.due_odometer is not None and not (
        (
            reminder.last_done_odometer is not None
            and reminder.last_done_odometer >= reminder.due_odometer
        )
        or _done_since_set(reminder, "due_odometer")
    ):
        odos.append(reminder.due_odometer)
    car = facts.for_car(reminder.car_id, reminder.user_id)
    if reminder.every_miles and car is not None:
        base = reminder.last_done_odometer
        if base is None:
            anchor = (
                day_start(reminder.last_done_on, tz)
                if reminder.last_done_on is not None
                else made_at
            )
            estimated = odometer.estimate(db, car.car, tz, at=anchor, known=car.known)
            base = round(estimated, 1) if estimated is not None else None
        if base is not None:
            odos.append(base + reminder.every_miles)

    return (min(dates) if dates else None, min(odos) if odos else None)


def _done_since_set(reminder: Reminder, due_field: str) -> bool:
    """A one-off due point is met once it's been done after the point was set (finishing the
    timing belt a week early counts). A "last done" sent together with the due point, when the
    reminder was made, is history and doesn't count. Uses each field's last-changed time."""
    if reminder.last_done_on is None and reminder.last_done_odometer is None:
        return False
    clock = reminder.field_clock or {}
    set_at = clock.get(due_field)
    done = [clock[name] for name in ("last_done_on", "last_done_odometer") if clock.get(name)]
    if set_at is None or not done:
        return False
    return max(parse_utc(stamp) for stamp in done) > parse_utc(set_at)


def recompute(db: Session, reminder: Reminder, facts: Facts | None = None) -> bool:
    """Store the reminder's next due date and odometer. True if they changed."""
    facts = facts or Facts(db, user_zone(db, reminder.user_id))
    due_on, due_odo = next_due(reminder, facts)
    if (due_on, due_odo) == (reminder.next_due_on, reminder.next_due_odometer):
        return False
    reminder.next_due_on = due_on
    reminder.next_due_odometer = due_odo
    touch(db, reminder, ["next_due_on", "next_due_odometer"])
    return True


def recompute_for_car(db: Session, user_id: str, car_id: str | None) -> int:
    """After a car's odometer data changed: its reminders' miles anchors may move."""
    if car_id is None:
        return 0
    rows = db.scalars(
        select(Reminder).where(
            Reminder.user_id == user_id, Reminder.car_id == car_id, Reminder.deleted_at.is_(None)
        )
    )
    facts = Facts(db, user_zone(db, user_id))
    return sum(recompute(db, row, facts) for row in rows)


def recompute_all(db: Session, user_id: str) -> int:
    """Every live reminder of one user. For the daily `reminders` job. The caller commits."""
    rows = db.scalars(
        select(Reminder).where(Reminder.user_id == user_id, Reminder.deleted_at.is_(None))
    )
    facts = Facts(db, user_zone(db, user_id))
    return sum(recompute(db, row, facts) for row in rows)


def follow_document(db: Session, document: Document) -> None:
    """Expiry reminders follow their document: renewing the registration moves the reminder."""
    if document.expires_on is None:
        return
    rows = db.scalars(
        select(Reminder).where(
            Reminder.user_id == document.user_id,
            Reminder.document_id == document.id,
            Reminder.kind == "document",
            Reminder.deleted_at.is_(None),
        )
    )
    facts = Facts(db, user_zone(db, document.user_id))
    for row in rows:
        if row.due_on != document.expires_on:
            row.due_on = document.expires_on
            touch(db, row, ["due_on"])
        recompute(db, row, facts)


# --- How close is it -------------------------------------------------------------------------


@dataclass(frozen=True)
class Due:
    reminder: Reminder
    next_due_on: date | None
    next_due_odometer: float | None
    days_left: int | None
    miles_left: float | None
    overdue: bool
    due_by: date | None  # the day it's due, or our best guess for a miles reminder
    snoozed: bool

    @property
    def active(self) -> bool:
        return bool(self.reminder.enabled) and not self.snoozed


def due(reminder: Reminder, facts: Facts, today: date) -> Due:
    """How close one reminder is, from its stored next due values."""
    db, tz = facts.db, facts.tz
    due_on, due_odo = reminder.next_due_on, reminder.next_due_odometer
    days_left = (due_on - today).days if due_on is not None else None

    miles_left: float | None = None
    by_miles: date | None = None
    car = facts.for_car(reminder.car_id, reminder.user_id)
    if due_odo is not None and car is not None:
        now = car.odometer_now(db, tz)
        if now is not None:
            miles_left = round(due_odo - now, 1)
            if miles_left <= 0:
                by_miles = today
            else:
                by_miles = _projected_day(today, miles_left, car.daily_rate(db, tz))

    candidates = [d for d in (due_on, by_miles) if d is not None]
    overdue = (days_left is not None and days_left < 0) or (
        miles_left is not None and miles_left < 0
    )
    snoozed = reminder.snoozed_until is not None and reminder.snoozed_until > today
    return Due(
        reminder=reminder,
        next_due_on=due_on,
        next_due_odometer=due_odo,
        days_left=days_left,
        miles_left=miles_left,
        overdue=overdue,
        due_by=min(candidates) if candidates else None,
        snoozed=snoozed,
    )


MAX_PROJECTION_DAYS = 5 * 366
"""A miles reminder further off than this at the car's pace gets no guessed day: a pace from a
short, thin history (one 0.1-mile drive) would put it centuries out, past any real date."""


def _projected_day(today: date, miles_left: float, rate: float | None) -> date | None:
    """The day a miles reminder comes due at `rate` miles a day, if that's a usable guess."""
    if not rate or rate <= 0 or not math.isfinite(rate):
        return None
    days = miles_left / rate
    if not math.isfinite(days) or days > MAX_PROJECTION_DAYS:
        return None
    return today + timedelta(days=math.ceil(days))


def soonest_first(items: list[Due]) -> list[Due]:
    """Enabled before disabled; then by due day; miles-only ones without a guess by miles left."""

    def key(item: Due) -> tuple:
        return (
            not item.reminder.enabled,
            item.due_by is None,
            item.due_by or date.max,
            item.miles_left if item.miles_left is not None else math.inf,
            item.reminder.title.lower(),
            item.reminder.id,
        )

    return sorted(items, key=key)


def list_due(
    db: Session,
    user_id: str,
    *,
    car_id: str | None = None,
    within_days: int | None = None,
    facts: Facts | None = None,
) -> list[Due]:
    """The user's live reminders, soonest due first. `within_days` keeps the active ones due by
    then (overdue included)."""
    facts = facts or Facts(db, user_zone(db, user_id))
    today = local_today(facts.tz)
    stmt = select(Reminder).where(Reminder.user_id == user_id, Reminder.deleted_at.is_(None))
    if car_id is not None:
        stmt = stmt.where(Reminder.car_id == car_id)
    items = [due(row, facts, today) for row in db.scalars(stmt)]
    if within_days is not None:
        horizon = today + timedelta(days=within_days)
        items = [i for i in items if i.active and i.due_by is not None and i.due_by <= horizon]
    return soonest_first(items)
