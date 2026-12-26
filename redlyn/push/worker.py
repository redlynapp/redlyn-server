"""Deliver queued ends five seconds after the sorted update, including after a restart."""

import asyncio
import logging
from typing import Any

from fastapi import FastAPI
from sqlalchemy import select

from ..core.timestamps import utcnow
from ..models import PushMessage, User
from .delivery import dispatch

log = logging.getLogger("redlyn.push")


def run_due(app_state: Any, stopping: asyncio.Event | None = None) -> None:
    # Server-wide discovery only; every delivery query is then scoped to this active user.
    with app_state.sessionmaker() as db:
        user_ids = db.scalars(
            select(User.id)
            .join(PushMessage, PushMessage.user_id == User.id)
            .where(
                User.disabled_at.is_(None),
                PushMessage.status == "pending",
                PushMessage.due_at <= utcnow(),
            )
            .distinct()
        ).all()
    for user_id in user_ids:
        if stopping is not None and stopping.is_set():
            return
        dispatch(app_state, user_id, limit=1)


async def start(app: FastAPI) -> None:
    app.state.push_worker = None
    if app.state.apns.enabled and app.state.settings.jobs_enabled:
        stopping = asyncio.Event()
        task = asyncio.create_task(_loop(app.state, stopping), name="redlyn-push")
        app.state.push_worker = (stopping, task)


async def stop(app: FastAPI) -> None:
    if app.state.push_worker is not None:
        stopping, task = app.state.push_worker
        stopping.set()
        await task  # A bounded APNs send may still be in flight; finish before closing clients.
        app.state.push_worker = None


async def _loop(app_state: Any, stopping: asyncio.Event) -> None:
    while not stopping.is_set():
        try:
            await asyncio.wait_for(stopping.wait(), timeout=1)
        except TimeoutError:
            try:
                await asyncio.to_thread(run_due, app_state, stopping)
            except Exception:
                log.exception("Live Activity delivery tick failed.")
