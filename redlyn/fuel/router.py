"""Fuel fill-ups, MPG, receipt reading and assistants' receipts (docs/API.md, "Fuel")."""

from __future__ import annotations

import hmac
import io
import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..assistants.router import sent_key
from ..assistants.service import is_assistant_key, note_receipt
from ..assistants.service import verify as verify_assistant
from ..core.access import effective_access
from ..core.ai import AiDep, AiProvider, AiUnavailable
from ..core.config import Settings
from ..core.deps import ConfigDep, CurrentUser, DbSession, LimiterDep, client_ip
from ..core.errors import ApiError
from ..core.ids import IdRef
from ..core.ratelimit import Limit
from ..core.schema import ApiModel, Page
from ..documents import service as documents
from ..documents import storage
from ..documents.schemas import DocumentOut
from ..garage.common import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    car_or_404,
    check_ref,
    day_range,
    invalid,
    owned,
    page_query,
    user_zone,
)
from ..models import Car, Document, FuelFillup, User, new_id
from . import ingest, receipts, scan_router, stats
from .schemas import FillupOut, FuelIngest, IngestOut, ReceiptOut, StatsOut

# Declare full paths on each route (e.g. "/api/...") so docs/API.md reads the same as the code.
router = APIRouter(tags=["fuel"])
router.include_router(scan_router.router)

# The key is checked before anything is counted against the assistant: wrong keys are limited per
# address (so junk from one address, or from everyone behind one proxy, can't lock it out), and
# each right key has its own limit.
INGEST_FAILURES_PER_IP = Limit("fuel_ingest_fail_ip", max_hits=60, window_seconds=60)
INGEST_PER_KEY = Limit("fuel_ingest_key", max_hits=60, window_seconds=60)


@router.get("/api/fuel/fillups", response_model=Page[FillupOut])
def list_fillups(
    user: CurrentUser,
    db: DbSession,
    car_id: Annotated[str | None, Query(alias="carId")] = None,
    from_: Annotated[date | None, Query(alias="from")] = None,
    to: date | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    cursor: str | None = None,
) -> Page[FillupOut]:
    lo, hi = day_range(from_, to, user_zone(db, user.id))
    stmt = select(FuelFillup).where(FuelFillup.user_id == user.id, FuelFillup.deleted_at.is_(None))
    if car_id is not None:
        stmt = stmt.where(FuelFillup.car_id == car_id)
    if lo is not None:
        stmt = stmt.where(FuelFillup.filled_at >= lo)
    if hi is not None:
        stmt = stmt.where(FuelFillup.filled_at < hi)
    stmt = stmt.order_by(FuelFillup.filled_at.desc(), FuelFillup.id.desc())
    rows, next_cursor = page_query(db, stmt, cursor, limit)
    return Page[FillupOut](items=[FillupOut.of(r) for r in rows], next_cursor=next_cursor)


@router.get("/api/fuel/stats", response_model=StatsOut)
def fuel_stats(
    user: CurrentUser,
    db: DbSession,
    car_id: Annotated[str, Query(alias="carId")],
    from_: Annotated[date | None, Query(alias="from")] = None,
    to: date | None = None,
) -> StatsOut:
    car = car_or_404(db, user.id, car_id)
    lo, hi = day_range(from_, to, user_zone(db, user.id))
    result = stats.stats(db, car, start=lo, end=hi)
    return StatsOut(
        car_id=car.id,
        fillups=result.fillups,
        gallons=result.gallons,
        spend=result.spend,
        miles=result.miles,
        mpg=result.mpg,
        cost_per_mile=result.cost_per_mile,
    )


# --- Receipt photos --------------------------------------------------------------------------


class _ReceiptFields(ApiModel):
    car_id: IdRef | None = None
    id: str | None = None


@router.post("/api/fuel/receipts", status_code=201, response_model=ReceiptOut)
async def read_receipt(
    request: Request,
    user: CurrentUser,
    db: DbSession,
    settings: ConfigDep,
    provider: AiDep,
    limiter: LimiterDep,
) -> JSONResponse:
    # Refuse before reading a 25 MB body when AI is off anyway.
    await run_in_threadpool(_require_ai, db, user, settings, provider)
    limiter.hit(storage.UPLOADS_PER_USER, user.id)
    upload = await storage.read_upload(request)
    try:
        return await run_in_threadpool(_read_receipt, db, settings, provider, user, upload)
    finally:
        await upload.close()


def _require_ai(db: Session, user: User, settings: Settings, provider: AiProvider) -> None:
    if not provider.enabled or not effective_access(db, user, settings).ai:
        raise AiUnavailable()


def _read_receipt(
    db: Session, settings: Settings, provider: AiProvider, user: User, upload: storage.Upload
) -> JSONResponse:
    fields = {k: v for k, v in upload.fields.items() if v.strip()}
    try:
        form = _ReceiptFields.model_validate(fields)
    except ValidationError as exc:
        raise invalid(exc) from None
    fillup_id = _uuid_or_new(form.id)

    existing = db.get(FuelFillup, fillup_id)
    if existing is not None:
        if existing.user_id != user.id:
            raise ApiError(409, "conflict", "That id is already in use. Make a new one.")
        if existing.deleted_at is not None:
            raise ApiError(404, "not_found", "That fill-up was deleted.")
        doc = owned(db, Document, user.id, existing.receipt_document_id)
        return _receipt_response(existing, doc, [], status=200)
    check_ref(db, Car, user.id, form.car_id, "carId")

    data = upload.file.file.read(storage.MAX_FILE_BYTES + 1)
    if len(data) > storage.MAX_FILE_BYTES:
        raise storage.too_large()
    mime = storage.sniff(data[:1024])
    if mime is None:
        raise storage.unsupported()
    storage.check_room(db, settings, user.id, len(data))  # before AI reads it

    tz = user_zone(db, user.id)
    answer = receipts.ask_provider(db, provider, user, data, mime, tz=tz, subject_id=fillup_id)
    reading = receipts.interpret(answer, tz)

    document_id = new_id()
    stored = storage.store(settings.files_dir, user.id, document_id, io.BytesIO(data))
    try:
        doc = documents.create(
            db,
            user,
            stored,
            document_id=document_id,
            kind="receipt",
            car_id=form.car_id,
            title=f"{reading.station} fuel receipt" if reading.station else "Fuel receipt",
        )
        row = receipts.create_fillup(
            db, user, reading, fillup_id=fillup_id, car_id=form.car_id, document=doc
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        storage.remove(settings.files_dir, stored.relative_path)
        raise ApiError(409, "conflict", "That id is already in use. Make a new one.") from None
    except BaseException:
        db.rollback()
        storage.remove(settings.files_dir, stored.relative_path)
        raise
    return _receipt_response(row, doc, reading.unsure, status=201)


def _receipt_response(
    fillup: FuelFillup, doc: Document | None, unsure: list[str], *, status: int
) -> JSONResponse:
    body = {
        "fillup": FillupOut.of(fillup).model_dump(mode="json"),
        "document": DocumentOut.of(doc).model_dump(mode="json") if doc is not None else None,
        "unsure": unsure,
    }
    return JSONResponse(body, status_code=status)


def _uuid_or_new(value: str | None) -> str:
    if value is None:
        return new_id()
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise ApiError(422, "invalid_request", "id: must be a UUID.") from None


# --- Assistants ------------------------------------------------------------------------------


@router.post("/api/ingest/fuel", status_code=201, response_model=IngestOut)
async def ingest_fuel(
    request: Request, db: DbSession, settings: ConfigDep, limiter: LimiterDep
) -> JSONResponse:
    sent = sent_key(request)
    assistant_id: str | None = None
    owner: User | None = None
    if is_assistant_key(sent):
        found = await run_in_threadpool(verify_assistant, db, sent)
        if found is None:
            limiter.hit(INGEST_FAILURES_PER_IP, client_ip(request))
            raise ApiError(401, "bad_ingest_key", "That ingest key isn't right.")
        assistant_id, owner = found[0].id, found[1]
        limiter.hit(INGEST_PER_KEY, assistant_id)
    else:
        if not settings.receipt_ingest_key:
            raise ApiError(
                503,
                "ingest_disabled",
                "This key can't send receipts here. Add an assistant in Settings, then "
                "Connections, and use its key.",
            )
        if not hmac.compare_digest(sent.encode(), settings.receipt_ingest_key.encode()):
            limiter.hit(INGEST_FAILURES_PER_IP, client_ip(request))
            raise ApiError(401, "bad_ingest_key", "That ingest key isn't right.")
        limiter.hit(INGEST_PER_KEY, "server-key")
    raw = await ingest.read_json(request)
    try:
        body = FuelIngest.model_validate(raw)
    except ValidationError as exc:
        raise invalid(exc) from None
    result = await run_in_threadpool(ingest.ingest, db, settings, body, assistant_owner=owner)
    if assistant_id is not None and result.created:
        await run_in_threadpool(note_receipt, db, assistant_id)
    out = IngestOut(fillup_id=result.fillup_id, created=result.created)
    return JSONResponse(out.model_dump(mode="json"), status_code=201 if result.created else 200)
