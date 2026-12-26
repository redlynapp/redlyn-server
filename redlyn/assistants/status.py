"""Status a person can share with a named assistant: coarse status (at work, driving, home,
elsewhere) by default, plus optional per-assistant live precise location when opted in.

Coarse status is worked out when asked, from saved places and the current drive, and never carries
coordinates, an address or a place's name. Live precise location is off by default for every
assistant, stores at most one current row per user (zero history), and is deleted immediately when
no opted-in assistant is actively sharing or when tracking pauses.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.timestamps import format_utc, to_utc, utcnow
from ..driving.pushing import begin_write
from ..models import (
    Assistant,
    DrivePresence,
    ImportTrip,
    LiveLocation,
    Place,
    TrackingPause,
    Trip,
    WorkSchedule,
)
from ..trips import queries as trip_queries
from . import service

PRESENCE_FRESH = timedelta(minutes=12)
"""The phone says "still driving" while a drive is on; this long without it, the drive is over (a
dead phone, a lost signal) and the last place counts again."""

STALE_AFTER = timedelta(hours=24)
PRECISE_STALE_AFTER = timedelta(minutes=30)
AS_OF_STEP = 15 * 60  # seconds: the time is rounded down to this, so it can't date a drive exactly


@dataclass(frozen=True)
class Status:
    value: str  # at_work|driving|home|elsewhere|unknown
    as_of: datetime | None
    stale: bool


def current(db: Session, user_id: str, now: datetime | None = None) -> Status:
    now = now or utcnow()
    presence = db.get(DrivePresence, user_id)
    pause = db.get(TrackingPause, user_id)
    if (
        presence is not None
        and now - presence.seen_at <= PRESENCE_FRESH
        and (pause is None or presence.seen_at > pause.paused_at)
    ):
        return Status("driving", _coarse(presence.seen_at), False)
    # The newest drive the phone recorded; an imported one is another app's old news.
    last = db.scalar(
        select(Trip)
        .where(
            *trip_queries.where(user_id),
            Trip.ended_at <= now,
            Trip.id.not_in(select(ImportTrip.trip_id).where(ImportTrip.user_id == user_id)),
        )
        .order_by(Trip.ended_at.desc())
        .limit(1)
    )
    if pause is not None and (last is None or last.manual or last.ended_at <= pause.paused_at):
        # A phone with tracking paused could be anywhere: a rental car, a flight. Nothing recorded
        # since the pause says where, so no place is named until a drive is recorded again.
        return Status("unknown", _coarse(pause.paused_at), now - pause.paused_at > STALE_AFTER)
    if last is None:
        return Status("unknown", None, False)
    return Status(_where(db, last), _coarse(last.ended_at), now - last.ended_at > STALE_AFTER)


def _where(db: Session, trip: Trip) -> str:
    place = db.get(Place, trip.end_place_id) if trip.end_place_id else None
    if place is None or place.deleted_at is not None or place.user_id != trip.user_id:
        return "elsewhere"
    if place.kind == "home":
        return "home"
    if place.kind == "work":
        return "at_work"
    # A place named on a work schedule is work, whatever its kind says.
    scheduled = db.scalar(
        select(WorkSchedule.id)
        .where(
            WorkSchedule.user_id == trip.user_id,
            WorkSchedule.place_id == place.id,
            WorkSchedule.deleted_at.is_(None),
        )
        .limit(1)
    )
    return "at_work" if scheduled else "elsewhere"


def _coarse(moment: datetime) -> datetime:
    return moment.replace(minute=0, second=0, microsecond=0) + timedelta(
        seconds=(moment.minute * 60 + moment.second) // AS_OF_STEP * AS_OF_STEP
    )


def read(db: Session, assistant: Assistant, now: datetime | None = None) -> dict:
    """What an assistant gets: the status only while the person shares it with this assistant.
    Off, paused and expired all look the same from outside. Precise location is included only when
    both status sharing is live and this assistant has precise_location opted in."""
    moment_now = to_utc(now) if now is not None else utcnow()
    if not service.sharing_now(assistant):
        _prune_unwanted_live_location(db, assistant.user_id)
        return {"shared": False, "status": None, "asOf": None, "stale": None}
    coarse = current(db, assistant.user_id, now=moment_now)
    result: dict = {
        "shared": True,
        "status": coarse.value,
        "asOf": format_utc(coarse.as_of) if coarse.as_of is not None else None,
        "stale": coarse.stale,
    }
    if not assistant.precise_location:
        _prune_unwanted_live_location(db, assistant.user_id)
        return result
    loc = db.get(LiveLocation, assistant.user_id)
    pause = db.get(TrackingPause, assistant.user_id)
    if loc is None or (pause is not None and pause.paused_at >= loc.captured_at):
        result["precise"] = None
    else:
        result["precise"] = {
            "lat": loc.lat,
            "lng": loc.lng,
            "accuracyM": loc.accuracy_m,
            "placeName": loc.place_name,
            "area": loc.area,
            "asOf": format_utc(loc.captured_at),
            "stale": moment_now - loc.captured_at > PRECISE_STALE_AFTER,
        }
    return result


def _prune_unwanted_live_location(db: Session, user_id: str) -> None:
    """Drop an abandoned live location row (for example, after the last opted-in assistant's
    sharing expired) without taking a write lock when no row exists."""
    if db.get(LiveLocation, user_id) is None:
        return
    if service.anyone_wants_precise_location(db, user_id):
        return
    begin_write(db, user_id)
    if service.drop_live_location_if_unwanted(db, user_id):
        db.commit()


def set_paused(db: Session, user_id: str, paused_at: datetime, now: datetime | None = None) -> None:
    """The phone's "tracking was paused at this moment", sent again until it's through (the phone
    may be offline when it's paused). Its time, so it lines up with the drive it ended, and never
    in the future. Kept whether or not anyone is sharing, since sharing can be turned on during a
    pause. An older time never replaces a newer one. Tracking coming back needs no word: the next
    recorded drive ends the `unknown`."""
    moment = min(paused_at, now or utcnow())
    begin_write(db, user_id)
    row = db.get(TrackingPause, user_id)
    if row is None:
        db.add(TrackingPause(user_id=user_id, paused_at=moment))
        effective_pause = moment
    else:
        if moment > row.paused_at:
            row.paused_at = moment
        effective_pause = row.paused_at
    loc = db.get(LiveLocation, user_id)
    if loc is not None and loc.captured_at <= effective_pause:
        db.delete(loc)
    db.commit()


def set_driving(db: Session, user_id: str, driving: bool) -> bool:
    """The phone's "driving now" or "drive over". Kept only while some assistant is sharing, and
    only as one row. Returns whether anyone wants it, so the phone can stop sending."""
    begin_write(db, user_id)
    wanted = service.anyone_wants_status(db, user_id)
    row = db.get(DrivePresence, user_id)
    if driving and wanted:
        if row is None:
            db.add(DrivePresence(user_id=user_id, seen_at=utcnow()))
        else:
            row.seen_at = utcnow()
    elif row is not None:
        db.delete(row)
    db.commit()
    return wanted


def set_location(
    db: Session,
    user_id: str,
    *,
    lat: float,
    lng: float,
    accuracy_m: float | None = None,
    place_name: str | None = None,
    area: str | None = None,
    captured_at: datetime | None = None,
    now: datetime | None = None,
) -> bool:
    """The phone's current live location. Kept only while at least one assistant has both active
    status sharing and precise_location enabled, and strictly as one row per user (overwritten in
    place, zero history). Returns whether anyone wants it, so the phone can stop sending."""
    moment_now = to_utc(now) if now is not None else utcnow()
    captured = min(to_utc(captured_at), moment_now) if captured_at is not None else moment_now
    begin_write(db, user_id)
    wanted = service.anyone_wants_precise_location(db, user_id)
    row = db.get(LiveLocation, user_id)
    if not wanted:
        if row is not None:
            db.delete(row)
        db.commit()
        return False
    pause = db.get(TrackingPause, user_id)
    if pause is not None and captured <= pause.paused_at:
        if row is not None and row.captured_at <= pause.paused_at:
            db.delete(row)
        db.commit()
        return True
    if row is None:
        db.add(
            LiveLocation(
                user_id=user_id,
                lat=lat,
                lng=lng,
                accuracy_m=accuracy_m,
                place_name=place_name,
                area=area,
                captured_at=captured,
                updated_at=moment_now,
            )
        )
    else:
        row.lat = lat
        row.lng = lng
        row.accuracy_m = accuracy_m
        row.place_name = place_name
        row.area = area
        row.captured_at = captured
        row.updated_at = moment_now
    db.commit()
    return True
