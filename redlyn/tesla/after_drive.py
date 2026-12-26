"""Read a linked Tesla right after a drive, while it's surely still awake.

When the phone syncs a finished drive (POST /api/sync/push; the phone only pushes a drive once
it has ended) in a car linked to a Tesla, the server books one read of that Tesla for 90 seconds
later: a `tesla_after_drive` run booked in job_runs (jobs/base.book), which the scheduler runs on
its next tick after that, so 90 to 150 seconds after the push. It's the main way readings arrive:
the car was just driven, so it's online, and the read is the same never-wake read as everywhere
else (reads.read_vehicle): the summary first, vehicle_data only if it says online.

A read is booked only when all of these hold, checked without calling Tesla:
- Tesla is set up on the server, the account is connected and switched on, and Tesla hasn't asked
  Redlyn to wait past the read's time;
- the drive ended in the last 30 minutes (a drive synced hours late, an import or a trip typed in
  for yesterday doesn't book a read: the car is likely asleep by then);
- its car is linked to a Tesla, and that car has no reading from the last 2 hours;
- today's limits leave room for this read and any already booked (2 calls each);
- this drive never booked a read before: the run key is the trip's id, unique per user in
  job_runs, so a retried push (or the same drive pushed again after an edit) books nothing; and
  no read is already waiting for that car.
The run checks the car, the reading's age and the limits again before calling Tesla, and is never
retried: a failure is kept on the vehicle (`lastError`) like the daily job's.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.config import Settings
from ..core.errors import ApiError
from ..core.timestamps import utcnow
from ..jobs.base import BOOKED, Account, Context, Job, book
from ..models import JobRun, TeslaAccount, TeslaReading, TeslaVehicle, Trip, User
from . import budget
from .client import Tesla
from .reads import Read, read_vehicle
from .security import account_lock
from .vehicles import account_for, match

log = logging.getLogger("redlyn.tesla")

NAME = "tesla_after_drive"
DELAY = timedelta(seconds=90)
RECENT_DRIVE = timedelta(minutes=30)
# A booked read that couldn't run near its time (the server was down) is dropped, not run late.
TOO_LATE = RECENT_DRIVE + timedelta(minutes=15)
FRESH = timedelta(hours=2)
READ_CALLS = 2  # the summary, then vehicle_data


def after_push(state: Any, user_id: str, trip_ids: list[str]) -> None:
    """A background task after a sync push: book reads for the drives that qualify. Never
    raises; a booking that fails only means no read after this drive (the daily one still runs)."""
    if not trip_ids or not state.settings.tesla_enabled:
        return
    try:
        with state.sessionmaker() as db:
            booked = book_reads(db, state.settings, user_id, trip_ids, utcnow())
        if booked:
            log.info("Booked %d Tesla read(s) after a drive for user %s.", len(booked), user_id)
    except Exception:
        log.exception("Couldn't book a Tesla read after a drive for user %s.", user_id)


def book_reads(
    db: Session, settings: Settings, user_id: str, trip_ids: list[str], now: datetime
) -> list[str]:
    """Book a read for each drive that qualifies (see the module docstring). Commits. Returns
    the ids of the drives that booked one."""
    account = account_for(db, user_id)
    if not _ready(settings, account, db.get(User, user_id), now + DELAY):
        return []
    assert account is not None
    booked: list[str] = []
    for trip_id in dict.fromkeys(trip_ids):
        trip = _final_part(db, db.get(Trip, trip_id))
        if not _recent_drive(trip, user_id, now):
            continue
        assert trip is not None and trip.car_id is not None
        vehicle = _vehicle_for(db, user_id, trip.car_id)
        if vehicle is None or _fresh(db, user_id, trip.car_id, now):
            continue
        waiting = _waiting_cars(db, user_id, now)
        if trip.car_id in waiting:
            continue
        if budget.room(db, settings, user_id, now) < READ_CALLS * (len(waiting) + 1):
            continue
        if book(db, NAME, trip.id, user_id, now + DELAY):
            booked.append(trip.id)
    return booked


def _final_part(db: Session, trip: Trip | None) -> Trip | None:
    """The part of a drive that ends last: sorting may have split the pushed drive at a known stop,
    so what was pushed now ends at the stop, maybe long ago, and the car just arrived."""
    if trip is None:
        return None
    parts = db.scalars(
        select(Trip).where(
            Trip.user_id == trip.user_id,
            Trip.parent_trip_id == trip.id,
            Trip.deleted_at.is_(None),
            Trip.ended_at > trip.ended_at,
        )
    ).all()
    return max(parts, key=lambda t: t.ended_at, default=trip)


def run(ctx: Context) -> str:
    """One booked read (the run key is the drive's trip id)."""
    assert ctx.account is not None
    user_id = ctx.user.id
    with account_lock(user_id):
        account = account_for(ctx.db, user_id)
        ctx.db.refresh(ctx.user)
        if not _ready(ctx.settings, account, ctx.user, ctx.now):
            return "Not read: Tesla is disconnected, turned off or asked Redlyn to wait."
        assert account is not None
        trip = ctx.db.get(Trip, ctx.run_key)
        if trip is None or trip.user_id != user_id or trip.deleted_at or trip.car_id is None:
            return "Not read: the drive was deleted or has no car."
        if trip.ended_at < ctx.now - TOO_LATE:
            return "Not read: too long after the drive (the car is likely asleep by now)."
        vehicle = _vehicle_for(ctx.db, user_id, trip.car_id)
        if vehicle is None:
            return "Not read: the drive's car isn't linked to a Tesla."
        if _fresh(ctx.db, user_id, trip.car_id, ctx.now):
            return f"Not read: {vehicle.name} was read in the last 2 hours."
        if budget.room(ctx.db, ctx.settings, user_id, ctx.now) < READ_CALLS:
            return "Not read: today's Tesla limit is used up."
        tesla = Tesla(ctx.db, ctx.http, ctx.settings, account, ctx.now)
        try:
            read = read_vehicle(ctx.db, tesla, vehicle, ctx.account.zone)
        except ApiError as exc:
            vehicle.last_error = exc.message
            account.last_error = exc.message
            ctx.db.commit()
            return f"Couldn't read {vehicle.name}: {exc.message}"
        return describe(vehicle, read)


def describe(vehicle: TeslaVehicle, read: Read) -> str:
    if read.reading is not None:
        return f"Read {vehicle.name}: {read.reading.odometer:,.1f} mi."
    if read.unlinked:
        return f"Not saved: {vehicle.name}'s garage car changed during the read."
    if read.fell_asleep:
        return f"{vehicle.name} went to sleep before it could be read; left it alone."
    return f"{vehicle.name} is {read.state}; left it alone."


def _ready(
    settings: Settings, account: TeslaAccount | None, user: User | None, at: datetime
) -> bool:
    return bool(
        settings.tesla_enabled
        and account is not None
        and account.refresh_token
        and user is not None
        and user.disabled_at is None
        and not (account.retry_after and account.retry_after > at)
    )


def _recent_drive(trip: Trip | None, user_id: str, now: datetime) -> bool:
    return (
        trip is not None
        and trip.user_id == user_id
        and trip.deleted_at is None
        and trip.car_id is not None
        and now - RECENT_DRIVE <= trip.ended_at <= now + timedelta(minutes=5)
    )


def _vehicle_for(db: Session, user_id: str, car_id: str) -> TeslaVehicle | None:
    """The Tesla linked to this garage car, if its VIN still matches (vehicles.match)."""
    for vehicle in db.scalars(
        select(TeslaVehicle).where(TeslaVehicle.user_id == user_id, TeslaVehicle.car_id == car_id)
    ):
        match(db, vehicle)
        if vehicle.car_id == car_id:
            return vehicle
    db.commit()  # keep a stale link match() just cleared
    return None


def _fresh(db: Session, user_id: str, car_id: str, now: datetime) -> bool:
    return (
        db.scalar(
            select(TeslaReading.id)
            .where(
                TeslaReading.user_id == user_id,
                TeslaReading.car_id == car_id,
                TeslaReading.deleted_at.is_(None),
                TeslaReading.read_at > now - FRESH,
            )
            .limit(1)
        )
        is not None
    )


def _waiting_cars(db: Session, user_id: str, now: datetime) -> set[str]:
    """The cars of drives whose read is booked and hasn't run yet (ignoring bookings that
    never ran, such as with the scheduler off)."""
    keys = select(JobRun.run_key).where(
        JobRun.job == NAME,
        JobRun.user_id == user_id,
        JobRun.status == BOOKED,
        JobRun.started_at > now - TOO_LATE,
    )
    return set(
        db.scalars(
            select(Trip.car_id).where(
                Trip.user_id == user_id, Trip.id.in_(keys), Trip.car_id.is_not(None)
            )
        )
    )


def _never_due(now: datetime, account: Account | None) -> str | None:
    return None  # only booked runs, never on the clock


def _always(db: Session, settings: Settings, account: Account | None, now: datetime) -> bool:
    return True


JOB = Job(
    NAME,
    per_user=True,
    due=_never_due,
    eligible=_always,
    run=run,
    description="Reads a linked Tesla about 90 seconds after a drive ends, without waking it.",
)
