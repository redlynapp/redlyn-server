"""Runs the scheduled jobs: works out what's due, records every run in job_runs, retries.

- `run_due(app, now)`: the scheduler calls this every minute. For each job (and each user, for
  per-user jobs) it runs whatever is due and hasn't run yet for its period.
- `run_now(app, job, now)`: POST /api/admin/jobs/{job}/run. Runs the job for everyone it
  applies to, whatever the clock says, under a run key of its own
  ("manual-2026-10-28T21:47:00Z"), so it neither repeats nor blocks the scheduled run.
- `run_booked(app, now)`: run_due calls this too. Runs the one-off runs booked for now or
  earlier (base.book, tasks.BOOKED_JOBS, such as the Tesla read after a drive). A booked run is
  never retried.

A run is claimed by inserting its (job, run key, user) row before any work and committing it,
so a restart never runs (or emails) the same period twice.

Statuses: scheduled (booked, waiting for its time), running, then ok, retry or failed.
- retry: a service outside failed (Resend, NHTSA). Tried again after a backoff that doubles
  (10, 20, 40 minutes...) for as long as the run's period is current.
- failed: a bug, or a request the other side refused (a 4xx). Not retried; details in the log.
- A run still "running" after 30 minutes (the server died mid-run) is tried again.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from ..core.errors import ApiError
from ..core.http import UpstreamFailed
from ..core.timestamps import format_utc, to_utc
from ..models import AppSettings, JobRun, User
from ..reports.periods import zone_named
from .base import BOOKED, Account, Context, Job
from .tasks import BOOKED_JOBS, JOBS

log = logging.getLogger("redlyn.jobs")

RETRY_AFTER = timedelta(minutes=10)
STALE_AFTER = timedelta(minutes=30)
LOOKBACK = timedelta(days=40)  # longer than any job's period (a month)


@dataclass(frozen=True)
class RunState:
    id: int
    status: str
    started_at: datetime
    finished_at: datetime | None


@dataclass(frozen=True)
class Outcome:
    job: str
    run_key: str
    user_id: str | None
    status: str  # ok | retry | failed | skipped (already claimed)
    detail: str | None


def run_due(app: Any, now: datetime) -> list[Outcome]:
    """Run everything that's due at `now`. Returns what ran (for tests and the log)."""
    state = app.state
    now = to_utc(now)
    accounts = load_accounts(state.sessionmaker)
    runs = _recent_runs(state.sessionmaker, now)
    outcomes = []
    for job in JOBS.values():
        for account in accounts if job.per_user else [None]:
            user_id = account.user.id if account else None
            try:
                key = job.due(now, account)
                if key is None:
                    continue
                previous = runs.get((job.name, key, user_id))
                if previous is not None and not retryable(previous, now):
                    continue
                with state.sessionmaker() as db:
                    if not job.eligible(db, state.settings, account, now):
                        continue
                outcomes.append(_attempt(state, job, key, account, now, previous))
            except Exception:
                log.exception("Job %s couldn't run for user %s.", job.name, user_id)
    try:
        outcomes.extend(run_booked(app, now, accounts))
    except Exception:
        log.exception("Booked jobs couldn't run.")
    return outcomes


def run_booked(app: Any, now: datetime, accounts: list[Account] | None = None) -> list[Outcome]:
    """Run every booked run that's due at `now`, oldest first. Each is claimed like any run, so
    two ticks can't both take it; an account switched off since it was booked skips it."""
    state = app.state
    now = to_utc(now)
    with state.sessionmaker() as db:
        due = db.execute(
            select(JobRun.id, JobRun.job, JobRun.run_key, JobRun.user_id, JobRun.started_at)
            .where(
                JobRun.status == BOOKED,
                JobRun.started_at <= now,
                JobRun.job.in_(list(BOOKED_JOBS)),
            )
            .order_by(JobRun.started_at, JobRun.id)
        ).all()
    if not due:
        return []
    if accounts is None:
        accounts = load_accounts(state.sessionmaker)
    by_user = {account.user.id: account for account in accounts}
    outcomes = []
    for run_id, name, key, user_id, at in due:
        try:
            account = by_user.get(user_id)
            if account is None:
                with state.sessionmaker() as db:
                    db.execute(
                        update(JobRun)
                        .where(JobRun.id == run_id, JobRun.status == BOOKED)
                        .values(status="ok", finished_at=now, detail="Not run: account is off.")
                    )
                    db.commit()
                continue
            previous = RunState(run_id, BOOKED, at, None)
            outcomes.append(_attempt(state, BOOKED_JOBS[name], key, account, now, previous))
        except Exception:
            log.exception("Booked job %s couldn't run for user %s.", name, user_id)
    return outcomes


def run_now(app: Any, job_name: str, now: datetime) -> list[Outcome]:
    """Run one job now for everyone it applies to (the admin's "run now")."""
    state = app.state
    job = JOBS[job_name]
    now = to_utc(now)
    key = f"manual-{format_utc(now)}"
    outcomes = []
    accounts = load_accounts(state.sessionmaker) if job.per_user else [None]
    for account in accounts:
        try:
            with state.sessionmaker() as db:
                if not job.eligible(db, state.settings, account, now):
                    continue
            outcomes.append(_attempt(state, job, key, account, now, None, manual=True))
        except Exception:
            log.exception("Job %s couldn't run now.", job.name)
    return outcomes


def load_accounts(make_session: sessionmaker[Session]) -> list[Account]:
    """Every account that's switched on, with its settings and time zone."""
    with make_session() as db:
        rows = db.execute(
            select(User, AppSettings)
            .outerjoin(AppSettings, AppSettings.user_id == User.id)
            .where(User.disabled_at.is_(None))
            .order_by(User.created_at, User.id)
        ).all()
        return [
            Account(user, prefs, zone_named(prefs.timezone if prefs else None))
            for user, prefs in rows
        ]


def retryable(run: RunState, now: datetime) -> bool:
    if run.status == "retry":
        last = run.finished_at or run.started_at
        backoff = max(RETRY_AFTER, last - run.started_at)
        return now >= last + backoff
    if run.status == "running":
        # While running, finished_at holds when this attempt began (None on the first).
        return now - (run.finished_at or run.started_at) >= STALE_AFTER
    return False


def _recent_runs(
    make_session: sessionmaker[Session], now: datetime
) -> dict[tuple[str, str, str | None], RunState]:
    with make_session() as db:
        rows = db.scalars(select(JobRun).where(JobRun.started_at >= now - LOOKBACK))
        return {
            (run.job, run.run_key, run.user_id): RunState(
                run.id, run.status, run.started_at, run.finished_at
            )
            for run in rows
        }


def _attempt(
    state: Any,
    job: Job,
    key: str,
    account: Account | None,
    now: datetime,
    previous: RunState | None,
    *,
    manual: bool = False,
) -> Outcome:
    user_id = account.user.id if account else None
    with state.sessionmaker() as db:
        run_id = _claim(db, job.name, key, user_id, now, previous)
    if run_id is None:
        return Outcome(job.name, key, user_id, "skipped", "Another run has it.")

    began = time.monotonic()
    with state.sessionmaker() as db:
        context = Context(db, state.settings, state.http, now, key, account, manual, state.apns)
        try:
            detail = job.run(context)
            db.commit()
            status = "ok"
        except Exception as error:
            db.rollback()
            status, detail = _failure(job, user_id, error)
    finished = now + timedelta(seconds=round(time.monotonic() - began))
    with state.sessionmaker() as db:
        db.execute(
            update(JobRun)
            .where(JobRun.id == run_id)
            .values(status=status, finished_at=finished, detail=_clip(detail))
        )
        db.commit()
    return Outcome(job.name, key, user_id, status, detail)


def _claim(
    db: Session,
    job: str,
    key: str,
    user_id: str | None,
    now: datetime,
    previous: RunState | None,
) -> int | None:
    """Claim the run; None if someone else has it."""
    if previous is not None:
        # Take over a run that's waiting for a retry (or that a dead process left running),
        # only if it's still exactly as we saw it.
        same_finish = (
            JobRun.finished_at.is_(None)
            if previous.finished_at is None
            else JobRun.finished_at == previous.finished_at
        )
        taken = db.execute(
            update(JobRun)
            .where(JobRun.id == previous.id, JobRun.status == previous.status, same_finish)
            .values(status="running", finished_at=now)
        ).rowcount
        db.commit()
        return previous.id if taken == 1 else None

    if user_id is None:
        # SQLite treats NULLs as different in the unique (job, run_key, user_id) key, so a
        # server-wide run checks first. (The scheduler is one loop, so this can't race.)
        existing = db.scalar(
            select(JobRun.id).where(
                JobRun.job == job, JobRun.run_key == key, JobRun.user_id.is_(None)
            )
        )
        if existing is not None:
            return None
    run = JobRun(job=job, run_key=key, user_id=user_id, status="running", started_at=now)
    db.add(run)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    return run.id


def _failure(job: Job, user_id: str | None, error: Exception) -> tuple[str, str]:
    if isinstance(error, UpstreamFailed):
        permanent = error.status_code is not None and 400 <= error.status_code < 500
        permanent = permanent and error.status_code not in (408, 409, 429)
        log.warning(
            "Job %s for user %s: %s failed (%s).", job.name, user_id, error.service, error.detail
        )
        detail = error.message
        if error.status_code is not None:
            detail += f" (HTTP {error.status_code})"
        return ("failed" if permanent else "retry"), detail
    if isinstance(error, ApiError):
        log.warning("Job %s for user %s stopped: %s", job.name, user_id, error.message)
        return "failed", error.message
    log.error("Job %s for user %s failed.", job.name, user_id, exc_info=error)
    return "failed", f"Server error ({type(error).__name__}); see the server log."


def _clip(detail: str | None, limit: int = 1000) -> str | None:
    if detail is None:
        return None
    return detail if len(detail) <= limit else detail[: limit - 1] + "…"
