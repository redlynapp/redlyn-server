"""The one way Redlyn reads a Tesla's odometer, shared by the daily job, the read after a drive
(after_drive.py) and "Read odometer now" (POST /api/tesla/vehicles/{id}/read).

It never wakes the car:
1. GET /api/1/vehicles/{vin}, the vehicle summary. Tesla answers it from its own servers with the
   car's connectivity state; it doesn't wake the car
   (https://developer.tesla.com/docs/fleet-api/endpoints/vehicle-endpoints#vehicle).
2. Only when that summary says `online`: GET .../vehicle_data for vehicle_state and charge_state,
   from a car that's already awake. A car that fell asleep in between answers 408 and is left
   alone; nothing retries it.

The client has no wake_up or command call at all and refuses any Fleet path but the vehicle list,
the summary and vehicle_data (client.read_only), so nothing here can wake a car or send it
anything.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.http import UpstreamFailed
from ..core.syncing import touch
from ..garage.reminders import recompute_for_car
from ..models import TeslaReading, TeslaVehicle, new_id
from .client import Tesla, bad_reply
from .vehicles import match, vehicle_state

READING_FIELDS = ["car_id", "read_on", "read_at", "odometer", "battery_level", "charging_state"]


@dataclass(frozen=True)
class Read:
    """What one read found. `reading` is set only when the car was online and read."""

    state: str  # online | asleep | offline | unknown (vehicles.vehicle_state)
    reading: TeslaReading | None = None
    # The car went to sleep between the summary and vehicle_data (Tesla's 408).
    fell_asleep: bool = False
    # The garage car was sold, deleted or re-VINned during the request: nothing was saved.
    unlinked: bool = False


def read_vehicle(db: Session, tesla: Tesla, vehicle: TeslaVehicle, zone: ZoneInfo) -> Read:
    """Check the car's state, then read it only if it's online. Call under account_lock, with
    the vehicle linked (vehicle.car_id set). Commits. Raises ApiError for Tesla, budget and
    sign-in problems (the caller decides what to keep); a 408 from vehicle_data is not an error."""
    data = tesla.vehicle(vehicle.vin).get("response")
    if not isinstance(data, dict):
        raise bad_reply()
    vehicle.state = vehicle_state(data)
    vehicle.checked_at = tesla.now
    # Tesla answered: an older connection or vehicle problem is over.
    vehicle.last_error = tesla.account.last_error = None
    db.commit()
    if vehicle.state != "online":
        return Read(vehicle.state)
    car_id = vehicle.car_id
    try:
        data = tesla.reading(vehicle.vin).get("response")
    except UpstreamFailed as exc:
        if exc.status_code != 408:
            raise
        # Tesla answers 408 for a car it can't reach (asleep or offline). Leave it be: no retry,
        # no wake-up; it's read next time it's awake.
        vehicle.state = "asleep"
        db.commit()
        return Read("asleep", fell_asleep=True)
    # A sync push may have sold, deleted or changed this car during the HTTP call.
    match(db, vehicle)
    if vehicle.car_id != car_id or car_id is None:
        db.commit()
        return Read(vehicle.state, unlinked=True)
    reading = store(db, vehicle, data, zone, tesla.now)
    db.commit()
    return Read("online", reading)


def store(
    db: Session, vehicle: TeslaVehicle, data: object, zone: ZoneInfo, now: datetime
) -> TeslaReading:
    """Keep the odometer, battery level, charging state and when it was read; drop the rest.

    One reading per car per local day: a later read the same day (after another drive) updates
    that day's reading, so it always holds the newest odometer. Doesn't commit."""
    if not isinstance(data, dict):
        raise bad_reply()
    state, charge = data.get("vehicle_state"), data.get("charge_state")
    if not isinstance(state, dict) or not isinstance(charge, dict):
        raise bad_reply()
    odo = state.get("odometer")  # Fleet API reports miles, regardless of the car's display units.
    if (
        isinstance(odo, bool)
        or not isinstance(odo, (int, float))
        or not math.isfinite(odo)
        or odo < 0
    ):
        raise bad_reply()
    at = now
    if state.get("timestamp") is not None:
        try:
            stamp = state["timestamp"]
            if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
                raise ValueError
            at = datetime.fromtimestamp(stamp / 1000, UTC).replace(microsecond=0)
        except (ValueError, TypeError, OverflowError, OSError):
            raise bad_reply() from None
        if at > now + timedelta(minutes=2) or at < now - timedelta(days=1):
            raise bad_reply()
        at = min(at, now)
    battery, charging = charge.get("battery_level"), charge.get("charging_state")
    if battery is not None and (type(battery) is not int or not 0 <= battery <= 100):
        raise bad_reply()
    if charging is not None and (not isinstance(charging, str) or len(charging) > 32):
        raise bad_reply()
    day = at.astimezone(zone).date()
    values = {
        "read_at": at,
        "odometer": float(odo),
        "battery_level": battery,
        "charging_state": charging,
    }
    reading = db.scalar(
        select(TeslaReading).where(
            TeslaReading.user_id == vehicle.user_id,
            TeslaReading.car_id == vehicle.car_id,
            TeslaReading.read_on == day,
        )
    )
    if reading is None:
        reading = TeslaReading(
            id=new_id(), user_id=vehicle.user_id, car_id=vehicle.car_id, read_on=day, **values
        )
        db.add(reading)
        touch(db, reading, READING_FIELDS)
    elif reading.read_at < at:
        changed = [name for name, value in values.items() if getattr(reading, name) != value]
        for name in changed:
            setattr(reading, name, values[name])
        touch(db, reading, changed)
    else:
        return reading  # an older or same read than the day's: keep what's there
    db.flush()
    recompute_for_car(db, vehicle.user_id, vehicle.car_id)
    return reading
