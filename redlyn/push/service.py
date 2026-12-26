"""Register starts before trip sync, then queue the server's final sorting result."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.errors import ApiError
from ..core.timestamps import utcnow
from ..driving.pushing import begin_write
from ..models import AppSettings, Device, LiveActivity, PushMessage, Trip, new_id
from ..trips import queries
from . import payloads, tokens


def activity_for_trip(
    db: Session, user_id: str, device_id: str, trip_id: str
) -> LiveActivity | None:
    return db.scalar(
        select(LiveActivity).where(
            LiveActivity.user_id == user_id,
            LiveActivity.device_id == device_id,
            LiveActivity.trip_id == trip_id,
        )
    )


def content_key(state: dict[str, Any]) -> str:
    return hashlib.sha256(payloads.encode(state)).hexdigest()


def start_drive(
    db: Session, device: Device, trip_id: str, started_at: datetime, car_name: str
) -> PushMessage | None:
    row = activity_for_trip(db, device.user_id, device.id, trip_id)
    if row is not None:
        previous = db.scalar(
            select(PushMessage).where(
                PushMessage.user_id == device.user_id,
                PushMessage.activity_id == row.id,
                PushMessage.event == "start",
            )
        )
        if previous is not None:
            state = previous.payload["aps"]["content-state"]
            if state["startedAt"] != int(started_at.timestamp()):
                raise ApiError(409, "conflict", "That trip already has a different start time.")
        return previous  # A foreground activity already registered: never push another start.
    if queries.trips(db, [*queries.where(device.user_id), Trip.id == trip_id]):
        raise ApiError(409, "conflict", "That trip has already ended.")
    row = LiveActivity(
        id=new_id(),
        user_id=device.user_id,
        device_id=device.id,
        trip_id=trip_id,
        environment=device.apns_environment,
        last_timestamp=0,
    )
    db.add(row)
    now = utcnow()
    state = {
        "status": "driving",
        "miles": 0.0,
        "startedAt": int(started_at.timestamp()),
        "endedAt": None,
        "tag": None,
        "tagGuess": None,
        "tripId": trip_id,
    }
    message = queue(db, row, "start", state, now, "start", car_name=car_name)
    return message


def queue(
    db: Session,
    activity: LiveActivity,
    event: payloads.Event,
    state: dict[str, Any],
    due: datetime,
    key: str,
    *,
    car_name: str | None = None,
) -> PushMessage:
    # Whole-second timestamps must increase even when sorting and token callbacks race.
    stamp = max(int(due.timestamp()), activity.last_timestamp + 1)
    activity.last_timestamp = stamp
    message = PushMessage(
        id=new_id(),
        user_id=activity.user_id,
        activity_id=activity.id,
        event=event,
        dedupe_key=key,
        payload=payloads.payload(event, state, stamp, car_name=car_name),
        due_at=due,
        expires_at=due + timedelta(seconds=120 if event == "start" else 300),
        status="pending",
    )
    db.add(message)
    return message


def last_sent_timestamp(db: Session, activity: LiveActivity) -> int:
    """The newest timestamp of a message to this activity that wasn't cancelled."""
    messages = db.scalars(
        select(PushMessage).where(
            PushMessage.user_id == activity.user_id,
            PushMessage.activity_id == activity.id,
            PushMessage.status != "cancelled",
        )
    )
    return max((int(m.payload["aps"]["timestamp"]) for m in messages), default=0)


def _still_sorting(trip: Trip) -> bool:
    """No tag yet and nothing has had its say: AI hasn't looked and no default was refused."""
    from ..sorting.service import wants_ai  # sorting imports push's neighbors; at call time

    return wants_ai(trip) and not trip.manual


def reconcile(app_state: Any, user_id: str) -> None:
    """Called after sorting and on a late token callback. No network inside this transaction."""
    if not app_state.apns.enabled:
        return
    with app_state.sessionmaker() as db:
        begin_write(db, user_id)
        activities = db.scalars(
            select(LiveActivity)
            .join(Device, Device.id == LiveActivity.device_id)
            .where(
                LiveActivity.user_id == user_id,
                Device.user_id == user_id,
                Device.revoked_at.is_(None),
                LiveActivity.finished_at.is_(None),
                LiveActivity.update_token.is_not(None),
            )
        ).all()
        if not activities:
            return
        trip_rows = queries.trips(
            # Include tombstones only to close their bindings; never send their old content.
            db,
            [Trip.user_id == user_id, Trip.id.in_([a.trip_id for a in activities])],
        )
        trips = {t.id: t for t in trip_rows}
        prefs = db.get(AppSettings, user_id)
        quiet = prefs is not None and prefs.ask_about_drives == "never"
        for activity in activities:
            trip = trips.get(activity.trip_id)
            if trip is None:
                continue  # The trip hasn't synced yet.
            if trip.deleted_at is not None:
                activity.finished_at = utcnow()
                activity.update_token = None
                tokens.cancel_pending(db, user_id, activity.id)
                continue
            if quiet and trip.tag is None and _still_sorting(trip):
                continue  # AI or the default may yet tag it: "In Trips" would end it too soon
            state = payloads.content(trip, quiet=quiet)
            key = content_key(state)
            if activity.last_content_key == key:
                continue
            tokens.cancel_pending(db, user_id, activity.id)
            # A cancelled message's time was never sent (the ten-minute end of an ask): the next
            # one's time follows the last that really went, not that future one.
            activity.last_timestamp = last_sent_timestamp(db, activity)
            activity.last_content_key = key
            queue(db, activity, "update", state, utcnow(), new_id())
        db.commit()
