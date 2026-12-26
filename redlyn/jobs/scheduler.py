"""Starts and stops the scheduled jobs with the app (main.py calls these from its lifespan).

One asyncio task wakes at the top of every minute and hands `runner.run_due` to a worker
thread (the database calls are blocking). The first tick comes a few seconds after start-up, so
anything missed while the server was down runs right away. Runs are recorded in job_runs, so a
restart never sends the same email twice. JOBS_ENABLED=false turns the whole thing off (a
second copy of the server; the tests).
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime

from fastapi import FastAPI

from ..core.timestamps import utcnow
from . import runner

log = logging.getLogger("redlyn.jobs")

FIRST_TICK_SECONDS = 5.0
STOP_TIMEOUT_SECONDS = 30.0


@dataclass
class _Scheduler:
    task: asyncio.Task[None]
    stopping: asyncio.Event


async def start(app: FastAPI) -> None:
    """Called once after the app starts. app.state has settings and sessionmaker."""
    app.state.jobs = None
    if not app.state.settings.jobs_enabled:
        log.info("Scheduled jobs are off (JOBS_ENABLED=false).")
        return
    stopping = asyncio.Event()
    task = asyncio.create_task(_loop(app, stopping), name="redlyn-jobs")
    app.state.jobs = _Scheduler(task, stopping)


async def stop(app: FastAPI) -> None:
    """Called once as the app shuts down. Lets a tick in progress finish (up to 30 s)."""
    scheduler: _Scheduler | None = getattr(app.state, "jobs", None)
    if scheduler is None:
        return
    scheduler.stopping.set()
    try:
        await asyncio.wait_for(asyncio.shield(scheduler.task), timeout=STOP_TIMEOUT_SECONDS)
    except TimeoutError:
        scheduler.task.cancel()
        with suppress(asyncio.CancelledError):
            await scheduler.task
    app.state.jobs = None


async def _loop(app: FastAPI, stopping: asyncio.Event) -> None:
    delay = FIRST_TICK_SECONDS
    while True:
        try:
            await asyncio.wait_for(stopping.wait(), timeout=delay)
            return  # asked to stop
        except TimeoutError:
            pass
        try:
            await asyncio.to_thread(runner.run_due, app, utcnow())
        except Exception:
            log.exception("The job scheduler's tick failed; trying again next minute.")
        delay = seconds_to_next_minute(utcnow())


def seconds_to_next_minute(now: datetime) -> float:
    """Wake one second past the next minute, so a job due at 07:00 runs at 07:00:01."""
    return 61.0 - now.second - now.microsecond / 1_000_000
