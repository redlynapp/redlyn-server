"""Authenticated device registration and Live Activity actions."""

from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Path, Request, Response
from pydantic import AfterValidator, Field
from sqlalchemy import select, update

from ..core.deps import AuthDep, DbSession
from ..core.errors import ApiError
from ..core.ids import UuidStr
from ..core.schema import ApiModel, UtcTimestamp
from ..core.timestamps import utcnow
from ..driving.pushing import begin_write
from ..garage.common import car_or_404
from ..models import LiveActivity, PushMessage, new_id
from . import delivery, service, tokens

router = APIRouter(tags=["push"])


def _hex_token(value: str) -> str:
    if len(value) % 2:
        raise ValueError("must contain pairs of hexadecimal digits")
    return value.lower()


PushToken = Annotated[
    str, Field(min_length=2, max_length=512, pattern=r"^[a-fA-F0-9]+$"), AfterValidator(_hex_token)
]


class DeviceTokens(ApiModel):
    apns_token: Annotated[PushToken, Field(max_length=200)] | None
    push_to_start_token: PushToken | None
    environment: Literal["sandbox", "production"]


class ActivityToken(ApiModel):
    trip_id: UuidStr
    update_token: PushToken | None


class DriveStarted(ApiModel):
    trip_id: UuidStr
    car_id: UuidStr | None = None
    started_at: UtcTimestamp


@router.post("/api/devices/push-token", status_code=204)
def register_device(body: DeviceTokens, auth: AuthDep, db: DbSession) -> Response:
    begin_write(db, auth.user.id)
    device = tokens.current_device(db, auth.user.id, auth.device.id)
    # One phone, one owner: a token this phone now registers leaves any other sign-in (another
    # account, or this account's older sign-in on the same phone) in the same step.
    tokens.release_elsewhere(db, device, body.apns_token, body.push_to_start_token)
    if device.apns_environment != body.environment:
        activities = db.scalars(
            select(LiveActivity).where(
                LiveActivity.user_id == auth.user.id, LiveActivity.device_id == device.id
            )
        )
        for activity in activities:
            activity.update_token = None
            tokens.cancel_pending(db, auth.user.id, activity.id)
    device.apns_token = body.apns_token
    device.push_to_start_token = body.push_to_start_token
    device.apns_environment = body.environment
    db.commit()
    return Response(status_code=204)


@router.post("/api/live-activities/{activity_id}/token", status_code=204)
def register_activity(
    activity_id: Annotated[str, Path(min_length=1, max_length=200)],
    body: ActivityToken,
    auth: AuthDep,
    db: DbSession,
    request: Request,
    background: BackgroundTasks,
) -> Response:
    begin_write(db, auth.user.id)
    device = tokens.current_device(db, auth.user.id, auth.device.id)
    if device.apns_environment is None:
        raise ApiError(409, "conflict", "Register this device's push environment first.")
    bound = db.scalar(
        select(LiveActivity).where(
            LiveActivity.user_id == auth.user.id,
            LiveActivity.device_id == device.id,
            LiveActivity.activity_id == activity_id,
        )
    )
    activity = service.activity_for_trip(db, auth.user.id, device.id, body.trip_id)
    if (bound is not None and bound.trip_id != body.trip_id) or (
        activity is not None and activity.activity_id not in (None, activity_id)
    ):
        raise ApiError(409, "conflict", "That activity is already linked to a different drive.")
    if activity is None:
        activity = LiveActivity(
            id=new_id(),
            user_id=auth.user.id,
            device_id=device.id,
            trip_id=body.trip_id,
            environment=device.apns_environment,
        )
        db.add(activity)
    activity.activity_id = activity_id
    # The callback proves an activity already exists, including a foreground fallback while
    # the start was queued. Don't let a pending push-to-start create another one.
    db.execute(
        update(PushMessage)
        .where(
            PushMessage.user_id == auth.user.id,
            PushMessage.activity_id == activity.id,
            PushMessage.event == "start",
            PushMessage.status == "pending",
        )
        .values(status="cancelled")
    )
    if activity.finished_at is None:
        if activity.update_token != body.update_token:
            activity.last_content_key = None
        activity.update_token = body.update_token
        activity.environment = device.apns_environment
        if body.update_token is None:
            activity.finished_at = utcnow()
            tokens.cancel_pending(db, auth.user.id, activity.id)
    db.commit()
    background.add_task(delivery.after_sorting, request.app.state, auth.user.id)
    return Response(status_code=204)


@router.post("/api/live-activities/drive-started")
def drive_started(
    body: DriveStarted,
    auth: AuthDep,
    db: DbSession,
    request: Request,
) -> dict[str, str]:
    begin_write(db, auth.user.id)
    device = tokens.current_device(db, auth.user.id, auth.device.id)
    car_name = car_or_404(db, auth.user.id, body.car_id).name if body.car_id else "Unknown car"
    if not request.app.state.apns.enabled:
        return {"status": "unavailable"}
    if not device.push_to_start_token or not device.apns_environment:
        return {"status": "no_token"}
    message = service.start_drive(db, device, body.trip_id, body.started_at, car_name)
    db.commit()
    if message is None:
        return {"status": "already_running"}
    delivery.dispatch(request.app.state, auth.user.id)
    # A worker may have sent it; read the durable result, never the pre-send object.
    status = db.scalar(
        select(PushMessage.status).where(
            PushMessage.user_id == auth.user.id, PushMessage.id == message.id
        )
    )
    return {"status": status or "cancelled"}
