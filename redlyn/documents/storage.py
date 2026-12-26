"""Uploaded files on disk, and reading uploads safely.

- Files live under DATA_DIR/files/<userId>/<documentId>.<ext>, never in the database. The row's
  file_path is relative to the files folder, and is always checked to stay inside it. Each
  upload attempt claims its own name (another attempt at the same id gets
  <documentId>-<random>.<ext>), so two overlapping retries of one upload never share a file and
  the one that loses removes only its own.
- The type is decided by the file's first bytes, not by what the client says: only JPEG, PNG,
  HEIC/HEIF and PDF are kept. Anything else is 415, so nothing a browser would run is ever served.
- Uploads are read *after* the caller is signed in, from a stream that stops at the size limit,
  so nobody can make the server spool an endless body to disk.
- Files are written to a temporary name and renamed into place, with their SHA-256 worked out
  on the way, so a crash never leaves half a file under a real name.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import secrets
import shutil
import tempfile
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import BinaryIO

from fastapi import Request
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session
from starlette.datastructures import FormData, UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from ..core.config import Settings
from ..core.errors import ApiError
from ..core.ratelimit import Limit
from ..core.timestamps import utcnow
from ..models import Document

log = logging.getLogger("redlyn.documents")

MAX_FILE_BYTES = 25 * 1024 * 1024
"""25 MB per file (docs/API.md, Documents)."""

FORM_SLACK = 256 * 1024
"""Room for an upload's other form fields and its multipart framing."""
_FORM_SLACK = FORM_SLACK
_CHUNK = 1024 * 1024

ALLOWED_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "application/pdf": ".pdf",
}

_HEIC_BRANDS = {b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx"}
_HEIF_BRANDS = {b"mif1", b"msf1", b"heif"}

DELETED_FILE_GRACE = timedelta(days=30)
"""A deleted document's file is kept this long, then purge_deleted_files() removes it."""

UPLOADS_PER_USER = Limit("uploads_user", max_hits=100, window_seconds=3600)
"""Uploads (documents and receipt photos) one account may send in an hour."""


def sniff(head: bytes) -> str | None:
    """The real type of a file from its first bytes, if it's one Redlyn keeps."""
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if b"%PDF-" in head[:1024]:
        return "application/pdf"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        major = head[8:12]
        box_size = int.from_bytes(head[0:4], "big")
        compatible = {
            head[i : i + 4] for i in range(16, min(box_size, len(head)) - 3, 4)
        }  # the ftyp box's compatible brands
        if major in _HEIC_BRANDS:
            return "image/heic"
        if major in _HEIF_BRANDS:
            return "image/heic" if compatible & _HEIC_BRANDS else "image/heif"
    return None


def unsupported() -> ApiError:
    return ApiError(
        415,
        "unsupported_media_type",
        "That file type isn't supported. Send a JPEG, PNG, HEIC or PDF.",
    )


def too_large(limit: int | None = None) -> ApiError:
    limit = MAX_FILE_BYTES if limit is None else limit
    return ApiError(413, "too_large", f"That file is over {limit // (1024 * 1024)} MB.")


# --- Reading an upload -----------------------------------------------------------------------


@dataclass
class Upload:
    """A parsed multipart upload: the one file and the plain fields."""

    form: FormData
    file: UploadFile
    fields: dict[str, str]

    async def close(self) -> None:
        await self.form.close()


async def read_upload(request: Request, *, max_file_bytes: int | None = None) -> Upload:
    """Parse a multipart/form-data body with one `file` part. Call it after auth has run."""
    content_type = request.headers.get("content-type", "")
    if not content_type.lower().startswith("multipart/form-data"):
        raise ApiError(400, "bad_request", "Send the upload as multipart/form-data with a file.")
    max_file_bytes = MAX_FILE_BYTES if max_file_bytes is None else max_file_bytes
    limit = max_file_bytes + _FORM_SLACK
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        raise too_large(max_file_bytes)

    async def limited() -> AsyncIterator[bytes]:
        seen = 0
        async for chunk in request.stream():
            seen += len(chunk)
            if seen > limit:
                raise too_large(max_file_bytes)
            yield chunk

    parser = MultiPartParser(
        request.headers, limited(), max_files=1, max_fields=20, max_part_size=64 * 1024
    )
    try:
        form = await parser.parse()
    except MultiPartException as exc:
        raise ApiError(400, "bad_request", f"The upload couldn't be read: {exc.message}") from None

    file = form.get("file")
    if not isinstance(file, UploadFile):
        await form.close()
        raise ApiError(422, "invalid_request", "file: Field required")
    fields = {key: value for key, value in form.multi_items() if isinstance(value, str)}
    return Upload(form=form, file=file, fields=fields)


# --- Storing ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class StoredFile:
    relative_path: str  # under the files folder
    mime: str
    size_bytes: int
    sha256: str


def detect_type(fileobj: BinaryIO) -> str:
    """Sniff an open file's type (and rewind it). 415 if Redlyn doesn't keep that type."""
    head = fileobj.read(1024)
    fileobj.seek(0)
    mime = sniff(head)
    if mime is None:
        raise unsupported()
    return mime


def store(
    files_dir: Path,
    user_id: str,
    document_id: str,
    fileobj: BinaryIO,
    *,
    max_bytes: int | None = None,
) -> StoredFile:
    """Copy an upload into place. Raises 413/415 (and leaves nothing behind) when it's refused."""
    max_bytes = MAX_FILE_BYTES if max_bytes is None else max_bytes
    mime = detect_type(fileobj)
    folder = _user_folder(files_dir, user_id)
    folder.mkdir(parents=True, exist_ok=True)
    extension = ALLOWED_TYPES[mime]
    digest = hashlib.sha256()
    size = 0
    fd, temp_name = tempfile.mkstemp(dir=folder, prefix=".upload-", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as out:
            while chunk := fileobj.read(_CHUNK):
                size += len(chunk)
                if size > max_bytes:
                    raise too_large(max_bytes)
                digest.update(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        if size == 0:
            raise ApiError(422, "invalid_request", "file: The file is empty.")
        final = _claim_name(folder, document_id, extension)
        try:
            os.replace(temp_name, final)
        except BaseException:
            final.unlink(missing_ok=True)  # the empty name this attempt claimed
            raise
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp_name)
        raise
    return StoredFile(
        relative_path=final.relative_to(files_dir).as_posix(),
        mime=mime,
        size_bytes=size,
        sha256=digest.hexdigest(),
    )


def _claim_name(folder: Path, document_id: str, extension: str) -> Path:
    """A file name in `folder` that no other upload attempt is using: <id><ext> if it's free,
    else <id>-<random><ext>. Claimed by creating it (O_EXCL), so two attempts can't both win."""
    candidates = [f"{document_id}{extension}"]
    candidates += [f"{document_id}-{secrets.token_hex(4)}{extension}" for _ in range(5)]
    for name in candidates:
        path = folder / name
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            continue
        return path
    raise ApiError(409, "conflict", "That upload is already being saved. Try again.")


def storage_used(db: Session, user_id: str, *, now: datetime | None = None) -> int:
    """Bytes of one user's files on disk: live documents, and deleted ones whose files the
    cleanup job hasn't removed yet (so deleting and uploading again can't fill the disk)."""
    cutoff = (now or utcnow()) - DELETED_FILE_GRACE
    used = db.scalar(
        select(func.coalesce(func.sum(Document.size_bytes), 0)).where(
            Document.user_id == user_id,
            or_(Document.deleted_at.is_(None), Document.deleted_at > cutoff),
        )
    )
    return int(used or 0)


def check_room(db: Session, settings: Settings, user_id: str, adding: int) -> None:
    """413 too_large when `adding` more bytes would take the user past USER_STORAGE_MB."""
    if settings.user_storage_mb is None:
        return
    if storage_used(db, user_id) + adding > settings.user_storage_mb * 1024 * 1024:
        raise ApiError(
            413,
            "too_large",
            f"Your storage is full ({settings.user_storage_mb} MB, counting documents deleted "
            "in the last 30 days). Delete some documents to make room.",
        )


def resolve(files_dir: Path, relative_path: str) -> Path:
    """The absolute path of a stored file. Never anywhere outside the files folder."""
    root = files_dir.resolve()
    path = (root / relative_path).resolve()
    if not path.is_relative_to(root):
        raise ApiError(404, "not_found", "That file doesn't exist.")
    return path


def remove(files_dir: Path, relative_path: str) -> None:
    with contextlib.suppress(FileNotFoundError, ApiError):
        resolve(files_dir, relative_path).unlink()


def purge_deleted_files(
    db: Session, files_dir: Path, *, now: datetime | None = None, user_id: str | None = None
) -> int:
    """Remove the files of documents deleted more than 30 days ago. Rows stay as tombstones
    (they sync the delete to phones).

    For the daily `cleanup` job (jobs package). Safe to run again: missing files are skipped.
    A path outside the files folder is never touched, and a file a live document still points
    at is kept. Returns how many files were removed.
    """
    cutoff = (now or utcnow()) - DELETED_FILE_GRACE
    stmt = select(Document.file_path).where(
        Document.deleted_at.is_not(None), Document.deleted_at < cutoff
    )
    if user_id is not None:
        stmt = stmt.where(Document.user_id == user_id)
    gone = set(db.scalars(stmt))
    in_use = set(db.scalars(select(Document.file_path).where(Document.deleted_at.is_(None))))
    root = files_dir.resolve()
    removed = 0
    for relative_path in sorted(gone - in_use):
        try:
            path = resolve(files_dir, relative_path)
        except ApiError:
            log.warning("Not removing a document file outside the files folder.")
            continue
        if path != root and path.is_file():
            path.unlink()
            removed += 1
    return removed


def delete_user_files(files_dir: Path, user_id: str) -> None:
    """Every file one user uploaded. For account deletion (settings package)."""
    folder = _user_folder(files_dir, user_id)
    if folder.exists():
        shutil.rmtree(folder)


def _user_folder(files_dir: Path, user_id: str) -> Path:
    if not user_id or "/" in user_id or "\\" in user_id or user_id in (".", ".."):
        raise ValueError("bad user id")
    return files_dir / user_id
