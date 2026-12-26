"""Routes: POST /api/trips/{id}/sort, GET /api/sorting/rules and the backlog's
/api/sorting/backlog/* (docs/API.md, section 6)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, BackgroundTasks, Request
from pydantic import Field
from sqlalchemy import select

from ..core.ai import AiDep, AiRouteDep, still_yes
from ..core.deps import CurrentUser, DbSession
from ..core.errors import ApiError
from ..core.schema import ApiModel
from ..driving.paging import CursorQuery, LimitQuery, page_by_created
from ..driving.pushing import begin_write
from ..models import SortingRule
from ..trips.records import trip_to_json
from ..trips.router import own_trip
from . import backlog, service
from .records import sorting_rule_to_json

# Declare full paths on each route (e.g. "/api/...") so docs/API.md reads the same as the code.
router = APIRouter(tags=["sorting"])


@router.post("/api/trips/{trip_id}/sort")
def sort_trip(
    trip_id: str,
    user: CurrentUser,
    db: DbSession,
    provider: AiDep,
    route: AiRouteDep,
    request: Request,
    background: BackgroundTasks,
) -> dict[str, Any]:
    """Rules, then AI if needed and allowed; waits for the answer. Never overrides a user's
    tag, and never fails because of AI: on any AI trouble the trip just stays unanswered."""
    trip = own_trip(db, user.id, trip_id)
    trip = service.sort_now(db, provider, still_yes(request, db, user, route), user, trip)
    from ..push.delivery import after_sorting

    background.add_task(after_sorting, request.app.state, user.id)
    return {"trip": trip_to_json(trip), "asked": trip.status == "needs_answer"}


@router.get("/api/sorting/rules")
def list_rules(
    user: CurrentUser, db: DbSession, limit: LimitQuery = 50, cursor: CursorQuery = None
) -> dict[str, Any]:
    """Every rule, disabled ones too, oldest first."""
    stmt = select(SortingRule).where(
        SortingRule.user_id == user.id, SortingRule.deleted_at.is_(None)
    )
    return page_by_created(db, SortingRule, stmt, sorting_rule_to_json, limit, cursor)


@router.post("/api/sorting/backlog/preview")
def backlog_preview(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """What "Sort the old ones" would do, without doing it: counts and miles."""
    preview = backlog.plan(db, user.id).to_json()
    batch = backlog.last(db, user.id)
    return {**preview, "last": backlog.batch_json(batch) if batch else None}


class BacklogApply(ApiModel):
    # The preview's token: sort only what it showed.
    token: str = Field(min_length=1, max_length=64)


@router.get("/api/sorting/backlog/last")
def backlog_last(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """The newest batch that can still be undone (7 days), without working out a preview."""
    batch = backlog.last(db, user.id)
    return {"last": backlog.batch_json(batch) if batch else None}


@router.post("/api/sorting/backlog/apply")
def backlog_apply(user: CurrentUser, db: DbSession, body: BacklogApply) -> dict[str, Any]:
    """Sort the waiting drives now. The tags reach the phone by pull. 409 when the waiting drives
    changed since the preview whose token came with it."""
    begin_write(db, user.id)
    try:
        result = backlog.apply(db, user.id, body.token)
    except backlog.Changed:
        db.rollback()
        raise ApiError(
            409, "conflict", "The drives waiting changed since the preview. Look again."
        ) from None
    db.commit()
    return result


@router.post("/api/sorting/backlog/{batch_id}/undo")
def backlog_undo(batch_id: str, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    """Put a batch's drives back, all of them that nothing has changed since."""
    begin_write(db, user.id)
    result = backlog.undo(db, user.id, batch_id)
    if result is None:
        db.rollback()
        raise ApiError(404, "not_found", "No such batch.")
    db.commit()
    return result
