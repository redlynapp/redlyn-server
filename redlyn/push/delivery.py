"""Claim before sending. Never replay a delivery whose outcome may be unknown to us."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import select, update

from ..core.timestamps import utcnow
from ..driving.pushing import begin_write
from ..models import Device, LiveActivity, PushMessage, User
from . import payloads, service


def dispatch(app_state: Any, user_id: str, *, limit: int = 100) -> None:
    if not app_state.apns.enabled:
        return
    # Bound a tick so one device can't monopolize the worker.
    for _ in range(limit):
        with app_state.sessionmaker() as db:
            begin_write(db, user_id)
            row = db.execute(
                select(PushMessage, LiveActivity, Device)
                .join(LiveActivity, LiveActivity.id == PushMessage.activity_id)
                .join(Device, Device.id == LiveActivity.device_id)
                .join(User, User.id == Device.user_id)
                .where(
                    PushMessage.user_id == user_id,
                    LiveActivity.user_id == user_id,
                    Device.user_id == user_id,
                    User.id == user_id,
                    User.disabled_at.is_(None),
                    Device.revoked_at.is_(None),
                    PushMessage.status == "pending",
                    PushMessage.due_at <= utcnow(),
                )
                .order_by(PushMessage.due_at, PushMessage.id)
                .limit(1)
            ).first()
            if row is None:
                return
            message, activity, device = row
            token = (
                device.push_to_start_token if message.event == "start" else activity.update_token
            )
            if message.expires_at <= utcnow() or activity.finished_at is not None or not token:
                message.status = "cancelled"
                db.commit()
                continue
            message.status = "sending"
            db.commit()  # Durable claim; parallel requests and restarts cannot send it again.
            result = app_state.apns.send(
                token,
                activity.environment,
                payloads.encode(message.payload),
                message_id=message.id,
                expires=int(message.expires_at.timestamp()),
            )
            begin_write(db, user_id)
            # Revocation can delete both rows while the HTTP request is in flight.
            current = db.scalar(
                select(PushMessage)
                .where(PushMessage.user_id == user_id, PushMessage.id == message.id)
                .execution_options(populate_existing=True)
            )
            if current is None:
                db.rollback()
                continue
            current.status = result
            db.refresh(activity)
            if result == "invalid_token":
                if message.event == "start":
                    db.execute(
                        update(Device)
                        .where(
                            Device.user_id == user_id,
                            Device.id == device.id,
                            Device.push_to_start_token == token,
                        )
                        .values(push_to_start_token=None)
                    )
                else:
                    db.execute(
                        update(LiveActivity)
                        .where(
                            LiveActivity.user_id == user_id,
                            LiveActivity.id == activity.id,
                            LiveActivity.update_token == token,
                        )
                        .values(update_token=None)
                    )
            if result == "sent" and message.event == "end":
                activity.finished_at = utcnow()
                activity.update_token = None
            sent_state = message.payload["aps"]["content-state"]
            wait = {
                "sorted": payloads.SORTED_SECONDS,
                "ended": payloads.SORTED_SECONDS,
                "needs_answer": payloads.ANSWER_SECONDS,
            }.get(sent_state["status"])
            if (
                result == "sent"
                and message.event == "update"
                and wait is not None
                and activity.finished_at is None
                and activity.last_content_key == service.content_key(sent_state)
            ):
                # Keep the tag in the island for five seconds (an ask: its buttons for ten
                # minutes), then end; survive a restart. An answer meanwhile replaces this.
                state = {**sent_state, "status": "ended"}
                service.queue(
                    db,
                    activity,
                    "end",
                    state,
                    utcnow() + timedelta(seconds=wait),
                    message.id,
                )
            db.commit()


def after_sorting(app_state: Any, user_id: str) -> None:
    service.reconcile(app_state, user_id)
    dispatch(app_state, user_id)
