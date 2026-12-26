"""Routes: /api/places and /api/work-schedules (docs/API.md, section 7). Writes go through sync."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter
from sqlalchemy import select

from ..core.deps import CurrentUser, DbSession
from ..core.errors import ApiError
from ..driving.paging import CursorQuery, LimitQuery, page_by_created
from ..driving.units import canonical_uuid
from ..models import Place, WorkSchedule
from .records import place_to_json, work_schedule_to_json

# Declare full paths on each route (e.g. "/api/...") so docs/API.md reads the same as the code.
router = APIRouter(tags=["places"])


@router.get("/api/places")
def list_places(
    user: CurrentUser,
    db: DbSession,
    kind: Literal["home", "work", "client", "store", "daycare", "other"] | None = None,
    limit: LimitQuery = 50,
    cursor: CursorQuery = None,
) -> dict[str, Any]:
    stmt = select(Place).where(Place.user_id == user.id, Place.deleted_at.is_(None))
    if kind is not None:
        stmt = stmt.where(Place.kind == kind)
    return page_by_created(db, Place, stmt, place_to_json, limit, cursor)


@router.get("/api/places/{place_id}")
def get_place(place_id: str, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    try:
        key = canonical_uuid(place_id)
    except ValueError:
        raise _no_place() from None
    place = db.get(Place, key)
    if place is None or place.user_id != user.id or place.deleted_at is not None:
        raise _no_place()
    return place_to_json(place)


@router.get("/api/work-schedules")
def list_work_schedules(
    user: CurrentUser, db: DbSession, limit: LimitQuery = 50, cursor: CursorQuery = None
) -> dict[str, Any]:
    stmt = select(WorkSchedule).where(
        WorkSchedule.user_id == user.id, WorkSchedule.deleted_at.is_(None)
    )
    return page_by_created(db, WorkSchedule, stmt, work_schedule_to_json, limit, cursor)


def _no_place() -> ApiError:
    return ApiError(404, "not_found", "That place doesn't exist.")
