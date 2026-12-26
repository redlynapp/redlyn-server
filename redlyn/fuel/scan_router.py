"""Routes for scanning a stack of gas receipts (docs/API.md, "Scanning a stack of receipts")."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from ..core.ai import AiDep
from ..core.deps import ConfigDep, CurrentUser, DbSession, LimiterDep
from ..core.errors import ApiError
from ..core.schema import Page
from ..documents import storage
from ..garage.common import invalid
from ..models import FuelScanBatch
from . import scans
from .scan_schemas import BatchIn, BatchOut, ItemOut, ReadAgainIn, SaveIn

router = APIRouter(tags=["fuel"])


@router.post("/api/fuel/scans", status_code=201, response_model=BatchOut)
async def start_scan(
    request: Request,
    user: CurrentUser,
    db: DbSession,
    settings: ConfigDep,
    provider: AiDep,
    limiter: LimiterDep,
) -> JSONResponse:
    try:
        body = BatchIn.model_validate(await _json(request))
    except ValidationError as exc:
        raise invalid(exc) from None

    def run() -> JSONResponse:
        if body.id is None or db.get(FuelScanBatch, body.id) is None:
            limiter.hit(scans.BATCHES_PER_USER, user.id)
        batch, created = scans.start(db, settings, user, body)
        out = scans.batch_out(db, settings, provider, user, batch)
        return JSONResponse(out.model_dump(mode="json"), status_code=201 if created else 200)

    return await run_in_threadpool(run)


@router.get("/api/fuel/scans", response_model=Page[BatchOut])
def list_scans(
    user: CurrentUser,
    db: DbSession,
    settings: ConfigDep,
    provider: AiDep,
    status: Annotated[str, Query()] = "open",
) -> Page[BatchOut]:
    """Stacks still open (to pick one up again). Only `status=open` is listed."""
    batches = scans.open_batches(db, user.id) if status == "open" else []
    return Page[BatchOut](
        items=[scans.batch_out(db, settings, provider, user, b, full=False) for b in batches]
    )


@router.get("/api/fuel/scans/{scan_id}", response_model=BatchOut)
def get_scan(
    scan_id: str, user: CurrentUser, db: DbSession, settings: ConfigDep, provider: AiDep
) -> BatchOut:
    batch = scans.batch_or_404(db, user.id, scan_id)
    scans.note_opened(db, user.id, batch)
    return scans.batch_out(db, settings, provider, user, batch)


@router.post("/api/fuel/scans/{scan_id}/items", status_code=201, response_model=ItemOut)
async def add_photo(
    scan_id: str,
    request: Request,
    user: CurrentUser,
    db: DbSession,
    settings: ConfigDep,
    provider: AiDep,
    limiter: LimiterDep,
) -> JSONResponse:
    batch = await run_in_threadpool(scans.batch_or_404, db, user.id, scan_id)
    limiter.hit(scans.ITEMS_PER_USER, user.id)
    upload = await storage.read_upload(request)
    try:

        def run() -> JSONResponse:
            form = scans.parse_form(upload.fields)
            existing = scans.existing_item(db, user, batch, form.id)
            if existing is not None:
                out = scans.item_out(db, existing)
                return JSONResponse(out.model_dump(mode="json"), status_code=200)
            data = upload.file.file.read(storage.MAX_FILE_BYTES + 1)
            prepared = scans.prepare(data)
            item = scans.add_item(db, settings, provider, user, batch, form, prepared)
            return JSONResponse(scans.item_out(db, item).model_dump(mode="json"), status_code=201)

        return await run_in_threadpool(run)
    finally:
        await upload.close()


@router.post("/api/fuel/scans/{scan_id}/items/{item_id}/read", response_model=ItemOut)
def read_again(
    scan_id: str,
    item_id: str,
    user: CurrentUser,
    db: DbSession,
    settings: ConfigDep,
    provider: AiDep,
    limiter: LimiterDep,
    body: ReadAgainIn | None = None,
) -> ItemOut:
    batch = scans.batch_or_404(db, user.id, scan_id)
    item = scans.existing_item(db, user, batch, item_id)
    if item is None:
        raise ApiError(404, "not_found", "There's no such photo in this stack.")
    limiter.hit(scans.ITEMS_PER_USER, user.id)
    reading = body.reading if body is not None else None
    item = scans.retry_read(db, settings, provider, user, batch, item, reading)
    return scans.item_out(db, item)


@router.post("/api/fuel/scans/{scan_id}/save")
async def save_scan(
    scan_id: str,
    request: Request,
    user: CurrentUser,
    db: DbSession,
    settings: ConfigDep,
    provider: AiDep,
) -> JSONResponse:
    try:
        body = SaveIn.model_validate(await _json(request))
    except ValidationError as exc:
        raise invalid(exc) from None

    def run() -> JSONResponse:
        batch = scans.batch_or_404(db, user.id, scan_id)
        saved = scans.save(db, user, batch, body)
        out = scans.saved_out(saved)
        out["batch"] = scans.batch_out(db, settings, provider, user, batch, full=False).model_dump(
            mode="json"
        )
        return JSONResponse(out)

    return await run_in_threadpool(run)


@router.delete("/api/fuel/scans/{scan_id}", response_model=BatchOut)
def discard_scan(
    scan_id: str, user: CurrentUser, db: DbSession, settings: ConfigDep, provider: AiDep
) -> BatchOut:
    batch = scans.batch_or_404(db, user.id, scan_id)
    scans.discard(db, user, batch)
    return scans.batch_out(db, settings, provider, user, batch, full=False)


async def _json(request: Request) -> object:
    try:
        return await request.json()
    except ValueError:
        raise ApiError(400, "bad_request", "Send JSON.") from None
