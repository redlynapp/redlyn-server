"""The shape of a scheduled job, shared by tasks.py (the jobs) and runner.py (the machinery), and
book(), which books a one-off run for a moment (the Tesla read after a drive)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..core.config import Settings
from ..core.errors import ApiError
from ..core.http import Http
from ..models import AppSettings, JobRun, User

# A run booked for later (book()); its startedAt is when it's due. Then running, ok, retry, failed.
BOOKED = "scheduled"
RUNNING = "running"


@dataclass(frozen=True)
class Account:
    """A user the per-user jobs run for, with their settings and time zone."""

    user: User
    prefs: AppSettings | None
    zone: ZoneInfo


@dataclass(frozen=True)
class Context:
    """Everything one run of a job gets."""

    db: Session
    settings: Settings
    http: Http
    now: datetime
    run_key: str
    account: Account | None  # None for jobs that cover the whole server
    manual: bool = False  # started from POST /api/admin/jobs/{job}/run
    apns: Any = None  # push.apns.Apns, for a job that sends a push

    @property
    def user(self) -> User:
        """The run's user, loaded in this run's session (so a job can write through it)."""
        assert self.account is not None, "a per-user job ran without a user"
        user = self.db.get(User, self.account.user.id)
        if user is None:
            raise ApiError(404, "not_found", "That account was deleted.")
        return user


@dataclass(frozen=True)
class Job:
    name: str
    per_user: bool
    # The run key that is due at `now` (for this account, if per-user), or None if nothing is
    # due. A key names the period: "2026-10-28" for a daily job, "2026-W44" for a weekly one,
    # "2026-10" for the month close. One run per (job, key, user), ever.
    due: Callable[[datetime, Account | None], str | None]
    # Cheap checks before claiming a run, so users with nothing to do leave no rows behind.
    eligible: Callable[[Session, Settings, Account | None, datetime], bool]
    # Does the work and returns a short note for the job log. Commit is the runner's job.
    run: Callable[[Context], str | None]
    description: str = ""


def book(db: Session, job: str, key: str, user_id: str, at: datetime) -> bool:
    """Book one run of a booked job (tasks.BOOKED_JOBS) for `user_id` at `at`, like the read after
    a drive. Once per (job, key, user), ever, so booking the same key again does nothing. The
    scheduler runs it on its first tick at or after `at` (runner.run_booked). Commits. False when
    that key was already booked."""
    exists = db.scalar(
        select(JobRun.id).where(JobRun.job == job, JobRun.run_key == key, JobRun.user_id == user_id)
    )
    if exists is not None:
        return False
    db.add(JobRun(job=job, run_key=key, user_id=user_id, status=BOOKED, started_at=at))
    try:
        db.commit()
    except IntegrityError:  # booked at the same moment by another request
        db.rollback()
        return False
    return True
