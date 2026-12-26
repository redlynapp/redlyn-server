"""Ordinary alerts from the server, for what the phone can't schedule itself: it would have to
be told when a stack on the server changes (docs/API.md, "Stacks left open"). Everything else
Redlyn notifies about is a local notification on the phone.

The person's switches decide: an alert goes under Settings -> Notifications -> Reminders. With
iOS notifications off, Apple accepts the push and the phone shows nothing, which the server can't
tell; whatever the alert warns about must also show in the app.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..core.config import Settings
from ..models import AppSettings, Device, User, new_id
from .apns import Apns, Result

ALERT_TOPIC = "app.redlyn"
"""The app's bundle id, which is the topic for an ordinary alert."""


@dataclass(frozen=True)
class Target:
    token: str
    environment: str


def targets(db: Session, settings: Settings, user_id: str) -> list[Target]:
    """Where an alert for this person goes right now. Empty when it shouldn't go at all: no APNs
    key on this server, Reminders turned off, the account off, or no signed-in iPhone with a
    token. No settings row yet means the defaults, which are on."""
    if not all((settings.apns_key_p8, settings.apns_key_id, settings.apns_team_id)):
        return []
    prefs = db.get(AppSettings, user_id)
    if prefs is not None and not prefs.notify_reminders:
        return []
    if db.scalar(select(User.disabled_at).where(User.id == user_id)) is not None:
        return []
    rows = db.execute(
        select(Device.apns_token, Device.apns_environment).where(
            Device.user_id == user_id,
            Device.revoked_at.is_(None),
            Device.apns_token.is_not(None),
            Device.apns_environment.is_not(None),
        )
    ).all()
    return [Target(token, environment) for token, environment in rows]


def send(
    apns: Apns,
    target: Target,
    *,
    title: str,
    body: str,
    extra: dict[str, Any],
    collapse_id: str,
    expires: datetime,
) -> Result:
    """One alert to one phone. Call it with no transaction open: this is network."""
    payload = {"aps": {"alert": {"title": title, "body": body}, "sound": "default"}, **extra}
    return apns.send(
        target.token,
        target.environment,
        json.dumps(payload, separators=(",", ":")).encode(),
        message_id=new_id(),
        expires=int(expires.timestamp()),
        topic=ALERT_TOPIC,
        push_type="alert",
        collapse_id=collapse_id,
    )


def forget_token(db: Session, user_id: str, token: str) -> None:
    """Apple said this token is dead. The caller holds a write transaction and commits."""
    db.execute(
        update(Device)
        .where(Device.user_id == user_id, Device.apns_token == token)
        .values(apns_token=None)
    )
