"""Uploaded photos and PDFs (docs/API.md, "Documents")."""

from __future__ import annotations

import logging
import re
from typing import Annotated

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..core.config import Settings
from ..core.deps import ConfigDep, CurrentUser, DbSession, LimiterDep
from ..core.errors import ApiError
from ..core.schema import Page
from ..garage.common import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    check_ref,
    invalid,
    local_today,
    owned_or_404,
    page_list,
    page_query,
    user_zone,
)
from ..models import Car, Document, User, new_id
from . import service, storage
from .schemas import DocumentKind, DocumentOut, UploadFields

log = logging.getLogger("redlyn.documents")

# Declare full paths on each route (e.g. "/api/...") so docs/API.md reads the same as the code.
router = APIRouter(tags=["documents"])

# Files are only ever shown, never run: no sniffing, no scripts, and only the signed-in user's
# client may keep a copy.
_FILE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "Cache-Control": "private, no-cache",
}


@router.post("/api/documents", status_code=201, response_model=DocumentOut)
async def upload_document(
    request: Request, user: CurrentUser, db: DbSession, settings: ConfigDep, limiter: LimiterDep
) -> JSONResponse:
    limiter.hit(storage.UPLOADS_PER_USER, user.id)
    upload = await storage.read_upload(request)
    try:
        return await run_in_threadpool(_save_upload, db, settings, user, upload)
    finally:
        await upload.close()


def _save_upload(
    db: Session, settings: Settings, user: User, upload: storage.Upload
) -> JSONResponse:
    try:
        fields = UploadFields.model_validate(upload.fields)
    except ValidationError as exc:
        raise invalid(exc) from None

    if fields.id is not None:
        retried = _retried_upload(db, user, fields.id)
        if retried is not None:
            return retried
    check_ref(db, Car, user.id, fields.car_id, "carId")

    document_id = fields.id or new_id()
    stored = storage.store(settings.files_dir, user.id, document_id, upload.file.file)
    try:
        # After the file is stored (no write lock held while it's copied), right before the save.
        car_model = None
        if fields.kind == "manual" and fields.car_id is not None:
            car_model = _manuals_car(db, user, fields.car_id, fields.car_identity)
        storage.check_room(db, settings, user.id, stored.size_bytes)
        row = service.create(
            db,
            user,
            stored,
            document_id=document_id,
            kind=fields.kind,
            car_id=fields.car_id,
            title=fields.title,
            issued_on=fields.issued_on,
            expires_on=fields.expires_on,
            notes=fields.notes,
            car_model=car_model,
        )
        db.commit()
    except IntegrityError:
        # The same id was saved a moment ago: by an overlapping retry of this very upload (the
        # phone gave up waiting and sent it again), or by someone else. Remove only this
        # attempt's own file, and answer like any retry.
        db.rollback()
        storage.remove(settings.files_dir, stored.relative_path)
        retried = _retried_upload(db, user, document_id)
        if retried is not None:
            return retried
        raise ApiError(409, "conflict", "That id is already in use. Make a new one.") from None
    except BaseException:
        db.rollback()
        storage.remove(settings.files_dir, stored.relative_path)
        raise
    return JSONResponse(DocumentOut.of(row).model_dump(mode="json"), status_code=201)


def _manuals_car(db: Session, user: User, car_id: str, seen: str | None) -> str:
    """The year, make and model a manual is kept for (garage.specs.model_identity), read under
    the write lock so no change lands between this and the save. `seen`: the car as the phone
    saw it when it found or picked the manual (`carIdentity`); a car that changed meanwhile gets
    409, so a manual for the car before a correction is never kept as the corrected car's."""
    from ..driving.pushing import begin_write
    from ..garage.specs import identity, model_identity

    begin_write(db, user.id)
    car = db.get(Car, car_id)
    if seen is not None and (car is None or car.deleted_at is not None or identity(car) != seen):
        raise ApiError(
            409, "car_changed", "The car changed while its manual was sent. Find its manual again."
        )
    return model_identity(car)


def _retried_upload(db: Session, user: User, document_id: str) -> JSONResponse | None:
    """The answer to an upload whose id is already saved: the document itself (200, unchanged)
    when it's this user's, else a conflict. None when the id is new."""
    existing = db.get(Document, document_id)
    if existing is None:
        return None
    if existing.user_id != user.id:
        raise ApiError(409, "conflict", "That id is already in use. Make a new one.")
    if existing.deleted_at is not None:
        raise ApiError(404, "not_found", "That document was deleted.")
    # A retried upload: hand back what was saved the first time, unchanged.
    return JSONResponse(DocumentOut.of(existing).model_dump(mode="json"), status_code=200)


@router.get("/api/documents", response_model=Page[DocumentOut])
def list_documents(
    user: CurrentUser,
    db: DbSession,
    car_id: Annotated[str | None, Query(alias="carId")] = None,
    kind: DocumentKind | None = None,
    expiring_within_days: Annotated[
        int | None, Query(alias="expiringWithinDays", ge=0, le=3650)
    ] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    cursor: str | None = None,
) -> Page[DocumentOut]:
    if expiring_within_days is not None:
        today = local_today(user_zone(db, user.id))
        docs = service.current_expiring(
            db, user.id, within_days=expiring_within_days, today=today, car_id=car_id
        )
        if kind is not None:
            docs = [d for d in docs if d.kind == kind]
        rows, next_cursor = page_list(docs, cursor, limit)
    else:
        stmt = select(Document).where(Document.user_id == user.id, Document.deleted_at.is_(None))
        if car_id is not None:
            stmt = stmt.where(Document.car_id == car_id)
        if kind is not None:
            stmt = stmt.where(Document.kind == kind)
        stmt = stmt.order_by(Document.created_at.desc(), Document.id.desc())
        rows, next_cursor = page_query(db, stmt, cursor, limit)
    return Page[DocumentOut](items=[DocumentOut.of(r) for r in rows], next_cursor=next_cursor)


@router.get("/api/documents/{document_id}", response_model=DocumentOut)
def get_document(document_id: str, user: CurrentUser, db: DbSession) -> DocumentOut:
    return DocumentOut.of(owned_or_404(db, Document, user.id, document_id, "document"))


@router.get("/api/documents/{document_id}/file")
def get_document_file(
    document_id: str, request: Request, user: CurrentUser, db: DbSession, settings: ConfigDep
) -> Response:
    doc = owned_or_404(db, Document, user.id, document_id, "document")
    etag = f'"{doc.sha256}"'
    if _matches(request.headers.get("if-none-match"), doc.sha256):
        return Response(status_code=304, headers={"ETag": etag, **_FILE_HEADERS})
    path = storage.resolve(settings.files_dir, doc.file_path)
    if not path.is_file():
        log.error("Document %s has no file on disk (%s)", doc.id, doc.file_path)
        raise ApiError(404, "not_found", "That document's file is missing on the server.")
    return FileResponse(
        path,
        media_type=doc.mime,
        filename=_download_name(doc),
        content_disposition_type="inline",
        headers={"ETag": etag, **_FILE_HEADERS},
    )


def _matches(header: str | None, sha256: str) -> bool:
    if not header:
        return False
    for tag in header.split(","):
        tag = tag.strip()
        if tag == "*":
            return True
        if tag.removeprefix("W/").strip('"') == sha256:
            return True
    return False


def _download_name(doc: Document) -> str:
    """A plain ASCII file name from the title ("Owner's Manual 2023" -> Owners-Manual-2023.pdf)."""
    cleaned = re.sub(r"[^A-Za-z0-9 ._-]+", "", doc.title or "")
    base = re.sub(r"\s+", "-", cleaned.strip(" .")) or f"{doc.kind}-{doc.id[:8]}"
    return f"{base[:80]}{storage.ALLOWED_TYPES.get(doc.mime, '')}"
