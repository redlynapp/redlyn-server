from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, File, Form, Query, Request, Response, UploadFile
from sqlalchemy import select

from ..core.deps import ConfigDep, CurrentUser, DbSession, LimiterDep
from ..core.errors import ApiError
from ..core.ids import UuidStr
from ..core.ratelimit import Limit
from ..driving import paging
from ..driving.pushing import begin_write, invalid
from ..models import ImportBatch, ImportHeldRow
from . import ai, cars, finish, held, queries, routes, service, spot_places
from .mapurl import MAX_ROUTE_POINTS
from .parsing import MAX_FILE_BYTES
from .schemas import (
    AssignCar,
    AttachSpot,
    ConfirmCard,
    MarkTheRest,
    ResolveHeld,
    TagCluster,
    TagDrives,
    UndoTag,
)

router = APIRouter(prefix="/api/import", tags=["Import"])
# An import is heavy work for the server (thousands of rows); a person imports a few files.
UPLOAD_LIMIT = Limit("import_upload", 10, 3600)


@router.post("/everlance", status_code=201)
def import_csv(
    request: Request,
    response: Response,
    background: BackgroundTasks,
    db: DbSession,
    user: CurrentUser,
    settings: ConfigDep,
    limiter: LimiterDep,
    file: Annotated[UploadFile, File()],
    mode: Annotated[Literal["everlance", "mileiq", "generic"], Form()] = "everlance",
    column_map: Annotated[str, Form(alias="columnMap", max_length=8000)] = "{}",
    ai_budget_usd: Annotated[Decimal | None, Form(alias="aiBudgetUsd", ge=0, le=1_000_000)] = None,
):
    try:
        mapping = json.loads(column_map)
    except ValueError:
        raise invalid("columnMap: Supply a JSON object of field names to CSV headers.") from None
    if not isinstance(mapping, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) for k, v in mapping.items()
    ):
        raise invalid("columnMap: Supply a JSON object of field names to CSV headers.")
    try:
        data = file.file.read(MAX_FILE_BYTES + 1)
    finally:
        file.file.close()
    if len(data) > MAX_FILE_BYTES:
        raise ApiError(413, "too_large", "Import a CSV of at most 20 MB.")
    limiter.hit(UPLOAD_LIMIT, user.id)
    batch, created, finished = service.create_import(
        db,
        user,
        settings,
        data,
        mode,
        mapping,
        int(ai_budget_usd * 1_000_000) if ai_budget_usd is not None else None,
    )
    if finished:
        background.add_task(ai.run, request.app.state, user.id, batch.id)
    if not created:
        response.status_code = 200
    return {**service.batch_json(db, batch), "reused": not created}


@router.get("")
def list_batches(
    db: DbSession,
    user: CurrentUser,
    limit: paging.LimitQuery = 50,
    cursor: paging.CursorQuery = None,
):
    stmt = select(ImportBatch).where(ImportBatch.user_id == user.id)
    return paging.page_by_created(
        db, ImportBatch, stmt, lambda batch: service.batch_json(db, batch), limit, cursor
    )


@router.get("/{batch_id}")
def get_batch(batch_id: UuidStr, db: DbSession, user: CurrentUser):
    return service.batch_json(db, queries.get_batch(db, user.id, batch_id))


@router.get("/{batch_id}/review")
def review(
    batch_id: UuidStr,
    db: DbSession,
    user: CurrentUser,
    limit: paging.LimitQuery = 50,
    cursor: paging.CursorQuery = None,
):
    batch = queries.get_batch(db, user.id, batch_id)
    on_cards = held.compute(db, user.id, batch.id).ids  # they have their own review cards
    items = [
        group.summary(ZoneInfo(batch.timezone), batch.id, unsorted=True, skip=on_cards)
        for group in service.all_clusters(db, batch)
        if any(t.tag is None and t.id not in on_cards for t in group.trips)
    ]
    items.sort(key=lambda c: (-c["count"], -c["totalMiles"], c["id"]))
    return _page(items, batch.id, limit, cursor)


@router.post("/{batch_id}/clusters/{cluster_id}/tag")
def tag_cluster(
    batch_id: UuidStr, cluster_id: UuidStr, body: TagCluster, db: DbSession, user: CurrentUser
):
    begin_write(db, user.id)
    batch = queries.get_batch(db, user.id, batch_id)
    tagged, undo_id = service.tag_cluster(db, batch, cluster_id, body)
    return {"tagged": tagged, "undoId": undo_id}


@router.post("/{batch_id}/spots/{spot_id}/place")
def attach_spot(
    batch_id: UuidStr, spot_id: UuidStr, body: AttachSpot, db: DbSession, user: CurrentUser
):
    begin_write(db, user.id)
    batch = queries.get_batch(db, user.id, batch_id)
    return spot_places.attach(db, batch, spot_id, body)


@router.get("/{batch_id}/commute-card")
def commute_card(batch_id: UuidStr, db: DbSession, user: CurrentUser):
    return finish.cards(db, queries.get_batch(db, user.id, batch_id))


@router.post("/{batch_id}/commute-card")
def confirm_commute_card(batch_id: UuidStr, body: ConfirmCard, db: DbSession, user: CurrentUser):
    begin_write(db, user.id)
    return finish.confirm_card(db, queries.get_batch(db, user.id, batch_id), body)


@router.get("/{batch_id}/days/{day}")
def day_preview(batch_id: UuidStr, day: date, db: DbSession, user: CurrentUser):
    return finish.day_preview(db, queries.get_batch(db, user.id, batch_id), day)


@router.post("/{batch_id}/days/{day}/business")
def mark_day(batch_id: UuidStr, day: date, body: TagDrives, db: DbSession, user: CurrentUser):
    begin_write(db, user.id)
    return finish.mark_day(db, queries.get_batch(db, user.id, batch_id), day, body)


@router.get("/{batch_id}/stores/{place_id}/business")
def store_preview(batch_id: UuidStr, place_id: UuidStr, db: DbSession, user: CurrentUser):
    return finish.store_preview(db, queries.get_batch(db, user.id, batch_id), place_id)


@router.post("/{batch_id}/stores/{place_id}/business")
def mark_store(
    batch_id: UuidStr, place_id: UuidStr, body: TagDrives, db: DbSession, user: CurrentUser
):
    begin_write(db, user.id)
    return finish.mark_store(db, queries.get_batch(db, user.id, batch_id), place_id, body)


@router.get("/{batch_id}/towns")
def towns(batch_id: UuidStr, db: DbSession, user: CurrentUser):
    return finish.towns(db, queries.get_batch(db, user.id, batch_id))


@router.get("/{batch_id}/towns/{town_id}/business")
def town_preview(batch_id: UuidStr, town_id: UuidStr, db: DbSession, user: CurrentUser):
    return finish.town_preview(db, queries.get_batch(db, user.id, batch_id), town_id)


@router.post("/{batch_id}/towns/{town_id}/business")
def mark_town(
    batch_id: UuidStr, town_id: UuidStr, body: TagDrives, db: DbSession, user: CurrentUser
):
    begin_write(db, user.id)
    return finish.mark_town(db, queries.get_batch(db, user.id, batch_id), town_id, body)


@router.get("/{batch_id}/everything-left")
def everything_left(batch_id: UuidStr, db: DbSession, user: CurrentUser):
    return finish.left_preview(db, queries.get_batch(db, user.id, batch_id))


@router.post("/{batch_id}/everything-left/personal")
def mark_everything_left(batch_id: UuidStr, body: MarkTheRest, db: DbSession, user: CurrentUser):
    begin_write(db, user.id)
    return finish.mark_left(db, queries.get_batch(db, user.id, batch_id), body)


@router.post("/{batch_id}/undo")
def undo_tag(batch_id: UuidStr, body: UndoTag, db: DbSession, user: CurrentUser):
    begin_write(db, user.id)
    batch = queries.get_batch(db, user.id, batch_id)
    return service.undo_tag(db, batch, body.undo_id)


@router.get("/{batch_id}/possible-duplicates")
def possible_duplicates(
    batch_id: UuidStr,
    db: DbSession,
    user: CurrentUser,
    limit: paging.LimitQuery = 50,
    cursor: paging.CursorQuery = None,
):
    batch = queries.get_batch(db, user.id, batch_id)
    rows = db.scalars(
        select(ImportHeldRow)
        .where(
            ImportHeldRow.user_id == user.id,
            ImportHeldRow.batch_id == batch.id,
            ImportHeldRow.status == "held",
        )
        .order_by(ImportHeldRow.started_at, ImportHeldRow.row_number)
    ).all()
    page = _page(rows, batch.id, limit, cursor)
    return {**page, "items": [service.held_json(db, row) for row in page["items"]]}


@router.post("/{batch_id}/possible-duplicates/{row_id}")
def resolve_possible_duplicate(
    batch_id: UuidStr, row_id: UuidStr, body: ResolveHeld, db: DbSession, user: CurrentUser
):
    begin_write(db, user.id)
    batch = queries.get_batch(db, user.id, batch_id)
    row = service.held_row(db, batch, row_id)
    service.resolve_held(db, batch, row, body.action)
    return service.held_json(db, row)


@router.post("/{batch_id}/assign-car")
def assign_car(batch_id: UuidStr, body: AssignCar, db: DbSession, user: CurrentUser):
    begin_write(db, user.id)
    batch = queries.get_batch(db, user.id, batch_id)
    return {"assigned": cars.assign(db, batch, body)}


@router.get("/{batch_id}/car-suggestions")
def car_suggestions(
    batch_id: UuidStr,
    db: DbSession,
    user: CurrentUser,
    limit: paging.LimitQuery = 50,
    cursor: paging.CursorQuery = None,
):
    batch = queries.get_batch(db, user.id, batch_id)
    return {
        **_page(cars.suggestions(db, batch), batch.id, limit, cursor),
        "odometerCrossCheck": {"available": False, "reason": cars.OdometerCheck().reason},
    }


trip_routes = APIRouter(prefix="/api/trips", tags=["Import"])


@trip_routes.get("/{trip_id}/route")
def trip_route(
    trip_id: UuidStr,
    db: DbSession,
    user: CurrentUser,
    max_points: Annotated[int | None, Query(alias="maxPoints", ge=2, le=MAX_ROUTE_POINTS)] = None,
):
    """An imported drive's line for the map. Empty for a drive without one."""
    return routes.route_json(db, user.id, trip_id, max_points)


def _page(items, batch_id, limit, cursor):
    offset = 0
    if cursor:
        owner, offset = paging.decode_cursor(cursor, size=2)
        if owner != batch_id or type(offset) is not int or offset < 0:
            raise paging.bad_cursor()
    next_cursor = (
        paging.encode_cursor([batch_id, offset + limit]) if len(items) > offset + limit else None
    )
    return {"items": items[offset : offset + limit], "nextCursor": next_cursor}
