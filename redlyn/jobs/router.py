"""/api/admin/jobs: recent job runs, and running a job now (docs/API.md, section 15)."""

from __future__ import annotations

import base64
import binascii
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select

from ..core.deps import AdminUser, DbSession
from ..core.errors import ApiError
from ..core.schema import ApiModel, Page, UtcTimestamp
from ..models import JobRun
from ..reports.clock import Now
from . import runner
from .tasks import JOBS

# Declare full paths on each route (e.g. "/api/...") so docs/API.md reads the same as the code.
router = APIRouter(tags=["jobs"])


class JobRunOut(ApiModel):
    job: str
    run_key: str
    user_id: str | None  # null for a job that covers the whole server
    status: str  # running | ok | retry | failed
    started_at: UtcTimestamp
    finished_at: UtcTimestamp | None
    detail: str | None


@router.get("/api/admin/jobs", response_model=Page[JobRunOut])
def list_job_runs(
    db: DbSession,
    admin: AdminUser,
    job: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: str | None = None,
) -> Page[JobRunOut]:
    """Recent runs, newest first."""
    stmt = select(JobRun).order_by(JobRun.id.desc()).limit(limit + 1)
    if job:
        stmt = stmt.where(JobRun.job == job)
    if cursor:
        stmt = stmt.where(JobRun.id < _decode_cursor(cursor))
    rows = list(db.scalars(stmt))
    page, more = rows[:limit], len(rows) > limit
    return Page[JobRunOut](
        items=[
            JobRunOut(
                job=run.job,
                run_key=run.run_key,
                user_id=run.user_id,
                status=run.status,
                started_at=run.started_at,
                finished_at=run.finished_at,
                detail=run.detail,
            )
            for run in page
        ],
        next_cursor=_encode_cursor(page[-1].id) if more else None,
    )


@router.post("/api/admin/jobs/{job}/run", status_code=202)
def run_job_now(
    job: str, admin: AdminUser, request: Request, background: BackgroundTasks, now: Now
) -> JSONResponse:
    """Runs the job for everyone it applies to, after the response is sent. See the result in
    GET /api/admin/jobs."""
    if job not in JOBS:
        names = ", ".join(JOBS)
        raise ApiError(404, "not_found", f"There's no job by that name. The jobs are: {names}.")
    background.add_task(runner.run_now, request.app, job, now)
    return JSONResponse({"job": job, "status": "queued"}, status_code=202)


def _encode_cursor(run_id: int) -> str:
    return base64.urlsafe_b64encode(str(run_id).encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> int:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        run_id = int(base64.urlsafe_b64decode(padded.encode()).decode())
        if not 0 <= run_id <= 2**63 - 1:
            raise ValueError("Run id is outside SQLite's integer range")
        return run_id
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise ApiError(422, "invalid_request", "cursor: That cursor isn't valid.") from None
