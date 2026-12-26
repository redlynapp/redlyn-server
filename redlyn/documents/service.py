"""Documents: creating one from an upload, what happens on delete, and expiry dates.

**Expiry reminders (30 and 7 days out).** A registration, insurance or smog document's
`expiresOn` is what the phone schedules its local notifications from (docs/API.md, "Jobs and
notifications"). The server's side:
- `GET /api/documents?expiringWithinDays=` and the Cars tab's `expiringDocuments` show the
  *current* document of each kind per car (a renewed registration replaces last year's);
- `expiry_notices()` gives the daily email (jobs/emailer packages) which documents are at the
  30-day or 7-day mark, or expired, so it can mention them once per stage;
- reminders of kind `document` linked to a document follow its expiry date when it changes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import String, cast, select
from sqlalchemy.orm import Session

from ..core.syncing import touch
from ..garage.common import detach, local_today, user_zone
from ..models import (
    Car,
    Document,
    FuelFillup,
    ManualQuestion,
    Reminder,
    ServiceRecord,
    User,
)
from .schemas import EXPIRY_KINDS
from .storage import StoredFile

NOTICE_DAYS = (30, 7)


def create(
    db: Session,
    user: User,
    stored: StoredFile,
    *,
    document_id: str,
    kind: str,
    car_id: str | None = None,
    title: str | None = None,
    issued_on: date | None = None,
    expires_on: date | None = None,
    notes: str | None = None,
    car_model: str | None = None,
) -> Document:
    """Add the row for a file that's already stored. The caller commits."""
    row = Document(
        id=document_id,
        user_id=user.id,
        car_id=car_id,
        kind=kind,
        title=title,
        file_path=stored.relative_path,
        mime=stored.mime,
        size_bytes=stored.size_bytes,
        sha256=stored.sha256,
        issued_on=issued_on,
        expires_on=expires_on,
        notes=notes,
        car_model=car_model,
    )
    db.add(row)
    touch(
        db,
        row,
        ["car_id", "kind", "title", "issued_on", "expires_on", "notes", "mime", "size_bytes"],
    )
    return row


def user_documents(db: Session, user_id: str, *, live: bool = True) -> list[Document]:
    """Every document of one user (live only, or tombstones too). For export and account delete."""
    stmt = select(Document).where(Document.user_id == user_id)
    if live:
        stmt = stmt.where(Document.deleted_at.is_(None))
    return list(db.scalars(stmt.order_by(Document.created_at, Document.id)))


def on_delete(db: Session, document: Document) -> None:
    """A deleted document stops being linked from cars, services, fill-ups, reminders and
    answers. Its file stays for 30 days (storage.purge_deleted_files)."""
    detach(
        db,
        document.user_id,
        document.id,
        [
            Car.photo_document_id,
            ServiceRecord.receipt_document_id,
            FuelFillup.receipt_document_id,
            Reminder.document_id,
            ManualQuestion.manual_document_id,
        ],
    )
    # A fill-up's list of photos (a scanned stack) loses it too.
    fills = list(
        db.scalars(
            select(FuelFillup).where(
                FuelFillup.user_id == document.user_id,
                FuelFillup.deleted_at.is_(None),
                cast(FuelFillup.document_ids, String).contains(document.id),
            )
        )
    )
    for fill in fills:
        kept = [d for d in (fill.document_ids or []) if d != document.id]
        if kept != list(fill.document_ids or []):
            fill.document_ids = kept
            touch(db, fill, ["document_ids"])


# --- Expiry ----------------------------------------------------------------------------------


def current_expiring(
    db: Session,
    user_id: str,
    *,
    within_days: int,
    today: date,
    car_id: str | None = None,
) -> list[Document]:
    """Documents expiring by today + within_days (already expired included), soonest first.

    For registration, insurance and smog only the latest-expiring document of each kind per car
    counts: once the new card is uploaded, last year's stops showing as expired.
    """
    stmt = select(Document).where(
        Document.user_id == user_id,
        Document.deleted_at.is_(None),
        Document.expires_on.is_not(None),
    )
    if car_id is not None:
        stmt = stmt.where(Document.car_id == car_id)
    docs = list(db.scalars(stmt))

    newest: dict[tuple[str | None, str], Document] = {}
    others: list[Document] = []
    for doc in docs:
        if doc.kind in EXPIRY_KINDS:
            key = (doc.car_id, doc.kind)
            best = newest.get(key)
            if best is None or (doc.expires_on, doc.created_at) > (
                best.expires_on,
                best.created_at,
            ):
                newest[key] = doc
        else:
            others.append(doc)

    horizon = today + timedelta(days=within_days)
    chosen = [d for d in [*newest.values(), *others] if d.expires_on <= horizon]
    return sorted(chosen, key=lambda d: (d.expires_on, d.kind, d.id))


@dataclass(frozen=True)
class ExpiryNotice:
    document: Document
    days_left: int
    stage: str  # "30", "7" or "expired": mention each document once per stage


def expiry_stage(days_left: int) -> str | None:
    if days_left < 0:
        return "expired"
    if days_left <= 7:
        return "7"
    if days_left <= 30:
        return "30"
    return None


def expiry_notices(db: Session, user_id: str, *, today: date | None = None) -> list[ExpiryNotice]:
    """Current registration, insurance and smog documents at the 30-day or 7-day mark, or
    expired. Dedupe on (document id, stage) so a missed day still gets its notice once."""
    tz = user_zone(db, user_id)
    today = today or local_today(tz)
    notices: list[ExpiryNotice] = []
    for doc in current_expiring(db, user_id, within_days=max(NOTICE_DAYS), today=today):
        if doc.kind not in EXPIRY_KINDS:
            continue
        days_left = (doc.expires_on - today).days
        stage = expiry_stage(days_left)
        if stage is not None:
            notices.append(ExpiryNotice(doc, days_left, stage))
    return notices
