"""Routes: /api/sync/push, /api/sync/pull and /api/trips* (docs/API.md, sections 3 and 5)."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, BackgroundTasks, Query, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import ValidationError

from ..core.deps import AuthDep, CurrentUser, DbSession
from ..core.errors import ApiError
from ..core.schema import ApiModel, UtcTimestamp
from ..driving.paging import CursorQuery, LimitQuery
from ..driving.pushing import UuidStr, begin_write, describe
from ..driving.units import canonical_uuid
from ..driving.zones import day_start, user_zone
from ..models import Trip
from . import queries, sync
from .join import join_trips
from .points import point_to_json, trip_points
from .records import trip_to_json
from .split import split_trip

# Declare full paths on each route (e.g. "/api/...") so docs/API.md reads the same as the code.
router = APIRouter(tags=["trips"])


# --- Sync -------------------------------------------------------------------------------------


@router.post("/api/sync/push")
async def sync_push(
    request: Request, auth: AuthDep, db: DbSession, background: BackgroundTasks
) -> dict[str, Any]:
    raw = await _read_body(request, sync.MAX_PUSH_BYTES)
    try:
        body = sync.PushBody.model_validate_json(raw or b"{}")
    except ValidationError as exc:
        if any(error.get("type") == "json_invalid" for error in exc.errors()):
            raise ApiError(422, "invalid_request", "The request body isn't valid JSON.") from None
        raise ApiError(422, "invalid_request", describe(exc)) from None
    outcome = await run_in_threadpool(sync.push, db, auth, body)
    pushed = [
        r["id"]
        for r in outcome.body["results"]
        if r.get("type") == "trip" and r.get("status") in ("created", "applied")
    ]
    if pushed:
        # A finished drive in a linked Tesla books one read of it a minute and a half later,
        # while it's surely still awake (tesla/after_drive.py). First, as it's quick and doesn't
        # depend on the sorting below.
        from ..tesla.after_drive import after_push

        background.add_task(after_push, request.app.state, auth.user.id, pushed)
    if outcome.ai_trip_ids:
        # Sorting imports trips, so it's imported at call time to keep imports one-way.
        from ..sorting.service import run_ai_batch

        background.add_task(
            run_ai_batch,
            request.app.state,
            auth.user.id,
            outcome.ai_trip_ids,
            outcome.quiet_after_ai,
        )
    if outcome.email_to_confirm:
        from ..emailer.confirm import send_link_in_background

        background.add_task(send_link_in_background, request.app.state, auth.user.id)
    from ..push.delivery import after_sorting

    # Background tasks run in order: wait for any AI sorting before sending its result.
    background.add_task(after_sorting, request.app.state, auth.user.id)
    return outcome.body


@router.get("/api/sync/pull")
def sync_pull(
    user: CurrentUser,
    db: DbSession,
    cursor: CursorQuery = None,
    limit: Annotated[int, Query(ge=1, le=sync.PULL_MAX)] = sync.PULL_DEFAULT,
) -> dict[str, Any]:
    return sync.pull(db, user.id, cursor, limit)


async def _read_body(request: Request, limit: int) -> bytes:
    """The request body, refusing anything over `limit` bytes without reading it all."""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        raise _too_large()
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise _too_large()
        chunks.append(chunk)
    return b"".join(chunks)


def _too_large() -> ApiError:
    return ApiError(413, "too_large", "That push is over 5 MB. Send it in smaller pieces.")


# --- Trips ------------------------------------------------------------------------------------


@router.get("/api/trips")
def list_trips(
    user: CurrentUser,
    db: DbSession,
    from_: Annotated[date | None, Query(alias="from")] = None,
    to: date | None = None,
    status: Literal["needs_answer", "sorted"] | None = None,
    tag: Literal["business", "commute", "personal"] | None = None,
    car_id: Annotated[str | None, Query(alias="carId", max_length=36)] = None,
    limit: LimitQuery = 50,
    cursor: CursorQuery = None,
) -> dict[str, Any]:
    if from_ is not None and to is not None and from_ > to:
        raise ApiError(422, "invalid_request", "to: must be on or after from")
    tz = user_zone(db, user.id)
    try:
        start = day_start(from_, tz) if from_ is not None else None
        end = day_start(to + timedelta(days=1), tz) if to is not None else None
    except OverflowError:
        raise ApiError(
            422, "invalid_request", "from/to: Dates exceed the supported UTC range."
        ) from None
    unknown_car = car_id == "unknown"
    conditions = queries.where(
        user.id,
        start=start,
        end=end,
        car_id=_uuid_or_422(car_id, "carId") if car_id is not None and not unknown_car else None,
        unknown_car=unknown_car,
        tag=tag,
        status=status,
    )
    rows, next_cursor = queries.page_newest_first(db, conditions, limit=limit, cursor=cursor)
    return {"items": [trip_to_json(t) for t in rows], "nextCursor": next_cursor}


@router.get("/api/trips/{trip_id}")
def get_trip(trip_id: str, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    return trip_to_json(own_trip(db, user.id, trip_id))


@router.get("/api/trips/{trip_id}/points")
def get_trip_points(trip_id: str, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    trip = own_trip(db, user.id, trip_id)
    return {"tripId": trip.id, "points": [point_to_json(p) for p in trip_points(db, trip.id)]}


class SplitBody(ApiModel):
    at: UtcTimestamp
    new_trip_id: UuidStr
    resume_at: UtcTimestamp | None = None


@router.post("/api/trips/{trip_id}/split")
def split(
    trip_id: str,
    body: SplitBody,
    request: Request,
    user: CurrentUser,
    db: DbSession,
    background: BackgroundTasks,
) -> dict[str, Any]:
    # Sorting imports trips, so it's imported at call time to keep imports one-way.
    from ..sorting import service as sorting

    begin_write(db, user.id)
    trip = own_trip(db, user.id, trip_id)
    result = split_trip(
        db, trip, at=body.at, new_trip_id=body.new_trip_id, resume_at=body.resume_at
    )
    needs_ai: list[str] = []
    if result.created:
        book = sorting.load_book(db, user.id)
        for part in (result.first, result.second):
            # The person's own split: each part's first sort, the default after AI included.
            if sorting.sort_with_rules(db, part, book, allow_split=False, fresh=True).needs_ai:
                needs_ai.append(part.id)
            else:
                sorting.settle_quietly(db, part, book)
    db.commit()
    if needs_ai:
        background.add_task(sorting.run_ai_batch, request.app.state, user.id, needs_ai, needs_ai)
    return {"trips": [trip_to_json(result.first), trip_to_json(result.second)]}


class JoinBody(ApiModel):
    other_id: UuidStr
    keep_tag_from: UuidStr | None = None


@router.post("/api/trips/{trip_id}/join")
def join(
    trip_id: str,
    body: JoinBody,
    request: Request,
    user: CurrentUser,
    db: DbSession,
    background: BackgroundTasks,
) -> dict[str, Any]:
    # Sorting imports trips, so it's imported at call time to keep imports one-way.
    from ..sorting import service as sorting

    begin_write(db, user.id)
    # Deleted trips too: a retry after the join finds the trip it removed (join_trips checks).
    result = join_trips(
        db,
        _own_row(db, user.id, trip_id),
        _own_row(db, user.id, body.other_id),
        keep_tag_from=body.keep_tag_from,
    )
    needs_ai = False
    if result.resort:
        book = sorting.load_book(db, user.id)
        needs_ai = sorting.sort_with_rules(
            db, result.trip, book, allow_split=False, fresh=True
        ).needs_ai
        if not needs_ai:
            sorting.settle_quietly(db, result.trip, book)
    db.commit()
    if needs_ai:
        joined = [result.trip.id]
        background.add_task(sorting.run_ai_batch, request.app.state, user.id, joined, joined)
    return {"trip": trip_to_json(result.trip), "removedTripId": result.removed_id}


# --- Helpers ----------------------------------------------------------------------------------


def own_trip(db, user_id: str, trip_id: str) -> Trip:
    """The user's live trip, or 404 (another user's id looks exactly like a missing one)."""
    try:
        key = canonical_uuid(trip_id)
    except ValueError:
        raise _no_trip() from None
    trip = db.get(Trip, key)
    if trip is None or trip.user_id != user_id or trip.deleted_at is not None:
        raise _no_trip()
    return trip


def _own_row(db, user_id: str, trip_id: str) -> Trip:
    """The user's trip, live or deleted, or 404."""
    try:
        key = canonical_uuid(trip_id)
    except ValueError:
        raise _no_trip() from None
    trip = db.get(Trip, key)
    if trip is None or trip.user_id != user_id:
        raise _no_trip()
    return trip


def _no_trip() -> ApiError:
    return ApiError(404, "not_found", "That trip doesn't exist.")


def _uuid_or_422(value: str, name: str) -> str:
    try:
        return canonical_uuid(value)
    except ValueError:
        raise ApiError(422, "invalid_request", f"{name}: must be a UUID or unknown") from None
