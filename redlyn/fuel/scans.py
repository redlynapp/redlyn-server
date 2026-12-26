"""Scanning a stack of gas receipts: one batch, many photos, read by AI, reviewed, then saved.

docs/API.md, "Scanning a stack of receipts". The flow:
1. `start`: a batch for one car (the phone makes its id, so a retry finds it).
2. `add_item`: each photo is stored as a `receipt` document straight away (the paper can go),
   then read by AI when the stack's budget allows. The phone makes each item's id: sending the
   same photo again returns the item as it is and never reads it twice, so a retry can't charge
   twice or save twice. `retry_read` reads a failed or unread photo again, on purpose.
3. `get`: the items, oldest first, with suggestions (date windows, duplicates, mismatch flags;
   see scan_review.py).
4. `save`: the reviewed fill-ups (source `photo`, every photo attached) in one transaction;
   skipped photos are deleted. Saving the same fill-up id again changes nothing.
5. `warn_expiring`: a push WARN_BEFORE ahead of the end of the next step, once each time it's
   left alone, since the photos may be someone's only copy of the receipts.
6. `close_abandoned`: a stack nobody has touched for ABANDONED_AFTER is thrown away by the daily
   cleanup job, so it doesn't keep its photos and AI reservation forever.

**Limits.** Photos sent here don't count against the 100-uploads-an-hour limit of /api/documents
and /api/fuel/receipts: a stack has its own (600 photos an hour, 400 a stack, 20 stacks a day).
**AI budget.** Each read sets aside its worst-case cost first (RECEIPT_AI_* settings: the smart
model's prices, a cap per stack and per account per month), so a stack never spends more than
its cap. Once the provider says what a read used, the rest is given back; a read that timed out
keeps its whole reservation (it may have been billed). Without prices set, photos are kept but
not read (`prices_not_configured`).
"""

from __future__ import annotations

import io
import json
import logging
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from ..core.access import chose_on_device, route_for
from ..core.ai import AiError, AiFailed, AiProvider, AiResult, ContentBlock, record, text_block
from ..core.config import Settings
from ..core.errors import ApiError
from ..core.ratelimit import Limit
from ..core.syncing import merge, touch
from ..core.timestamps import to_utc, utcnow
from ..documents import service as documents
from ..documents import storage
from ..documents.schemas import DocumentOut
from ..driving.pushing import begin_write
from ..garage.common import invalid, local_date, owned, to_cents, to_mills, user_zone
from ..garage.odometer import estimate as odometer_estimate
from ..garage.reminders import recompute_for_car
from ..models import Car, Document, FuelFillup, FuelScanBatch, FuelScanItem, User, new_id
from ..push import alerts
from . import receipts, scan_review
from .scan_reading import SYSTEM, ScanAnswer, interpret, take_phone_reading
from .scan_schemas import (
    AiOut,
    BatchIn,
    BatchOut,
    DuplicateOut,
    ItemForm,
    ItemOut,
    MismatchOut,
    PhoneReading,
    SaveFillup,
    SaveIn,
    SuggestionsOut,
    WindowOut,
)
from .schemas import FillupOut
from .sync import check_fillup, derive_third

log = logging.getLogger("redlyn.scans")

MAX_ITEMS = 400
BATCHES_PER_USER = Limit("fuel_scan_batches", max_hits=20, window_seconds=86_400)
ITEMS_PER_USER = Limit("fuel_scan_items", max_hits=600, window_seconds=3_600)

MAX_OUTPUT_TOKENS = 8_000  # includes the model's thinking
IMAGE_TOKENS = 6_000  # more than either provider counts for one 1568 px photo
PDF_TOKENS = 15_000  # three pages
READ_TIMEOUT = 60.0
STALE_READ = timedelta(minutes=3)
"""A read still marked in progress after this was cut off (the server restarted mid-read)."""

MESSAGES = {
    "ai_unavailable": (
        "AI is off for this account, so Redlyn kept the photo for you to fill in. "
        "You can turn it on in Settings, then AI."
    ),
    "prices_not_configured": (
        "This server isn't set up to read a stack yet, so Redlyn kept the photo for you to fill in."
    ),
    "cost_cap": "This stack's AI budget is used up. The photo is kept; fill it in.",
    "monthly_cap": "This month's AI budget for receipts is used up. The photo is kept; fill it in.",
    "not_fuel": "That doesn't look like a gas receipt, a pump or the dash.",
    "on_device": "Your iPhone couldn't read this one just now. Try again, or fill it in.",
    "ai_failed": "Redlyn couldn't read this one just now. Try again, or fill it in.",
    "interrupted": "Reading this one was cut off. Try again, or fill it in.",
}
OPEN_STATES = ("reading", "read", "unread", "failed")
ABANDONED_AFTER = timedelta(days=30)
"""A stack with no new photo, read, save or opening for this long is thrown away (`expiresAt` says
when)."""
WARN_BEFORE = timedelta(days=3)
"""The push goes out this long before, and a stack is never thrown away sooner than this after."""
TOUCH_ON_OPEN_AFTER = timedelta(days=1)
"""Opening a stack counts as using it, without a write for every look at it."""


# --- Batches ---------------------------------------------------------------------------------


def start(db: Session, settings: Settings, user: User, body: BatchIn) -> tuple[FuelScanBatch, bool]:
    """The new batch, or the one with this id already. (batch, created)"""
    if body.id is not None:
        existing = db.get(FuelScanBatch, body.id)
        if existing is not None:
            if existing.user_id != user.id:
                raise ApiError(409, "conflict", "That id is already in use. Make a new one.")
            return existing, False
    if body.car_id is not None and owned(db, Car, user.id, body.car_id) is None:
        raise ApiError(422, "invalid_request", "carId: There's no such car.")
    batch = FuelScanBatch(
        id=body.id or new_id(),
        user_id=user.id,
        car_id=body.car_id,
        status="open",
        ai_cap_micros=settings.receipt_ai_batch_cap_micros,
    )
    db.add(batch)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ApiError(409, "conflict", "That id is already in use. Make a new one.") from None
    return batch, True


def batch_or_404(db: Session, user_id: str, batch_id: str) -> FuelScanBatch:
    batch = db.get(FuelScanBatch, batch_id)
    if batch is None or batch.user_id != user_id:
        raise ApiError(404, "not_found", "There's no such stack.")
    return batch


def open_batches(db: Session, user_id: str) -> list[FuelScanBatch]:
    return list(
        db.scalars(
            select(FuelScanBatch)
            .where(FuelScanBatch.user_id == user_id, FuelScanBatch.status == "open")
            .order_by(FuelScanBatch.created_at.desc(), FuelScanBatch.id)
        )
    )


def items_of(db: Session, batch: FuelScanBatch) -> list[FuelScanItem]:
    return list(
        db.scalars(
            select(FuelScanItem)
            .where(FuelScanItem.user_id == batch.user_id, FuelScanItem.batch_id == batch.id)
            .order_by(FuelScanItem.position, FuelScanItem.created_at)
        )
    )


def discard(db: Session, user: User, batch: FuelScanBatch) -> None:
    """Throw the stack away: photos not saved to a fill-up are deleted (their files after 30
    days, like any deleted document). Fill-ups already saved stay."""
    if batch.status == "discarded":
        return
    begin_write(db, user.id)
    for item in items_of(db, batch):
        if item.status in OPEN_STATES:
            _delete_document(db, user.id, item.document_id)
            item.status = "skipped"
    batch.status = "discarded"
    db.commit()


def discard_at(batch: FuelScanBatch) -> datetime:
    """When this stack gets thrown away if nobody touches it. A push that went out late (the
    server was down) still gets its full WARN_BEFORE."""
    due = batch.updated_at + ABANDONED_AFTER
    if batch.warned_at is not None:
        due = max(due, batch.warned_at + WARN_BEFORE)
    return due


def note_opened(db: Session, user_id: str, batch: FuelScanBatch) -> None:
    """Someone opened this stack: it isn't abandoned. The clock starts again, and so does the
    warning: left alone again, it gets a new push."""
    now = utcnow()
    if batch.status != "open" or batch.updated_at >= now - TOUCH_ON_OPEN_AFTER:
        return
    begin_write(db, user_id)
    db.refresh(batch)
    if batch.status == "open":
        _touched(batch, now)
    db.commit()


def _touched(batch: FuelScanBatch, now: datetime) -> None:
    """The person used this stack: its 30 days start again and the push it may have had is
    behind it. Every path that counts as using a stack goes through here."""
    batch.updated_at = now
    batch.warned_at = None


def _keep_last_used(batch: FuelScanBatch) -> None:
    """A write that isn't the person using the stack mustn't start its clock again: without this
    the column's onupdate stamps it, and the warning itself would save the stack forever."""
    flag_modified(batch, "updated_at")


def _photos_at_risk(db: Session, batch: FuelScanBatch) -> int:
    return int(
        db.scalar(
            select(func.count())
            .select_from(FuelScanItem)
            .where(
                FuelScanItem.user_id == batch.user_id,
                FuelScanItem.batch_id == batch.id,
                FuelScanItem.status.in_(OPEN_STATES),
            )
        )
    )


def _needs_warning(batch: FuelScanBatch, now: datetime) -> bool:
    return (
        batch.status == "open"
        and batch.warned_at is None
        and batch.updated_at < now - (ABANDONED_AFTER - WARN_BEFORE)
    )


def _waiting_for_warning(db: Session, user_id: str, now: datetime) -> list[str]:
    return list(
        db.scalars(
            select(FuelScanBatch.id)
            .where(
                FuelScanBatch.user_id == user_id,
                FuelScanBatch.status == "open",
                FuelScanBatch.warned_at.is_(None),
                FuelScanBatch.item_count > 0,
                FuelScanBatch.updated_at < now - (ABANDONED_AFTER - WARN_BEFORE),
            )
            .order_by(FuelScanBatch.updated_at, FuelScanBatch.id)
        )
    )


def warning_waiting(db: Session, settings: Settings, user_id: str, now: datetime) -> bool:
    """Whether the daily job has anything to send for this person, and anywhere to send it."""
    return bool(_waiting_for_warning(db, user_id, now)) and bool(
        alerts.targets(db, settings, user_id)
    )


def warn_expiring(db: Session, settings: Settings, apns: Any, user_id: str, now: datetime) -> int:
    """The push for each stack of this person's that's WARN_BEFORE from being thrown away. Once
    per stretch left alone: `warned_at` is committed before any send, so a restart can't send it
    again, and touching the stack clears it. Finished or touched since: nothing goes out. Returns
    how many stacks were warned."""
    return sum(
        _warn_one(db, settings, apns, user_id, batch_id, now)
        for batch_id in _waiting_for_warning(db, user_id, now)
    )


def _warn_one(
    db: Session, settings: Settings, apns: Any, user_id: str, batch_id: str, now: datetime
) -> bool:
    begin_write(db, user_id)
    batch = db.get(FuelScanBatch, batch_id, populate_existing=True)
    photos = _photos_at_risk(db, batch) if batch is not None else 0
    targets = alerts.targets(db, settings, user_id)
    if batch is None or not _needs_warning(batch, now) or not photos or not targets:
        db.commit()
        return False
    batch.warned_at = now
    _keep_last_used(batch)
    db.flush()
    expires = discard_at(batch)
    db.commit()  # the claim, and no write lock held while talking to Apple

    what = f"{photos} scanned receipt{' gets' if photos == 1 else 's get'}"
    results = {
        target: alerts.send(
            apns,
            target,
            title="Receipts waiting in Redlyn",
            body=f"{what} thrown away in 3 days. Tap to finish {'it' if photos == 1 else 'them'}.",
            extra={"route": f"redlyn://scan-stack?id={batch_id}"},
            collapse_id=f"scan-{batch_id}",
            expires=expires,
        )
        for target in targets
    }

    begin_write(db, user_id)
    for target, result in results.items():
        if result == "invalid_token":
            alerts.forget_token(db, user_id, target.token)
    delivered = any(result in ("sent", "unknown") for result in results.values())
    if not delivered:
        # Apple refused every one, so nobody saw it: tomorrow's run tries again. "unknown" counts
        # as sent, since it may have gone through, and a repeat is what this column prevents.
        batch = db.get(FuelScanBatch, batch_id, populate_existing=True)
        if batch is not None and batch.warned_at == now:
            batch.warned_at = None
            _keep_last_used(batch)
    db.commit()
    return delivered


def close_abandoned(db: Session, settings: Settings, now: datetime) -> int:
    """Throw away every open stack left alone for ABANDONED_AFTER, for the daily cleanup job. Its
    unsaved photos are deleted like any discard (files after another 30 days); fill-ups already
    saved stay. Returns how many stacks closed.

    A stack whose push hasn't gone out yet though it could (the server was down through the
    window, or this tick is before 9 AM there) waits for it, for at most WARN_BEFORE more.

    Its AI reservation ends here too: only what the provider reported stays counted, since any
    read still marked as held is long over. `ai_read_at` stays when it was last read, so money
    spent back then doesn't land on this month's cap, and `updated_at` when it was last used.
    """
    cutoff = now - ABANDONED_AFTER
    ids = db.execute(
        select(FuelScanBatch.id, FuelScanBatch.user_id).where(
            FuelScanBatch.status == "open", FuelScanBatch.updated_at < cutoff
        )
    ).all()
    closed = 0
    for batch_id, user_id in ids:
        begin_write(db, user_id)
        batch = db.get(FuelScanBatch, batch_id, populate_existing=True)
        if batch is None or batch.status != "open" or now < discard_at(batch):
            db.commit()  # picked up again while this ran, or warned only just now
            continue
        if (
            batch.warned_at is None
            and batch.updated_at >= cutoff - WARN_BEFORE
            and _photos_at_risk(db, batch)
            and alerts.targets(db, settings, user_id)
        ):
            db.commit()  # its push comes first
            continue
        for item in items_of(db, batch):
            if item.status in OPEN_STATES:
                _delete_document(db, user_id, item.document_id)
                item.status = "skipped"
                item.reserved_micros = item.spent_micros
        batch.status = "discarded"
        batch.ai_reserved_micros = batch.ai_spent_micros
        _keep_last_used(batch)
        db.commit()
        closed += 1
    return closed


# --- Photos ----------------------------------------------------------------------------------


@dataclass
class Prepared:
    data: bytes
    mime: str
    block: ContentBlock


def prepare(data: bytes) -> Prepared:
    """Check the file before anything is kept: its type, and that it opens."""
    if len(data) > storage.MAX_FILE_BYTES:
        raise storage.too_large()
    mime = storage.sniff(data[:1024])
    if mime is None:
        raise storage.unsupported()
    return Prepared(data, mime, receipts.file_block(data, mime))


def parse_form(fields: dict[str, str]) -> ItemForm:
    try:
        return ItemForm.model_validate({k: v for k, v in fields.items() if v.strip()})
    except ValidationError as exc:
        raise invalid(exc) from None


def existing_item(
    db: Session, user: User, batch: FuelScanBatch, item_id: str
) -> FuelScanItem | None:
    item = db.get(FuelScanItem, item_id)
    if item is None:
        return None
    if item.user_id != user.id or item.batch_id != batch.id:
        raise ApiError(409, "conflict", "That id is already in use. Make a new one.")
    expire_stale(db, item)
    return item


def add_item(
    db: Session,
    settings: Settings,
    provider: AiProvider,
    user: User,
    batch: FuelScanBatch,
    form: ItemForm,
    prepared: Prepared,
) -> FuelScanItem:
    """Keep the photo, then read it if the budget allows. The caller checked the id is new."""
    if batch.status != "open":
        raise ApiError(409, "conflict", "That stack was already saved or thrown away.")
    storage.check_room(db, settings, user.id, len(prepared.data))
    tz = user_zone(db, user.id)
    phone_reading = parse_phone_reading(db, user, form.reading)
    document_id = new_id()
    stored = storage.store(settings.files_dir, user.id, document_id, io.BytesIO(prepared.data))
    try:
        begin_write(db, user.id)
        db.refresh(batch)
        if batch.status != "open":  # saved or thrown away while this photo was on its way
            raise ApiError(409, "conflict", "That stack was already saved or thrown away.")
        if db.get(FuelScanItem, form.id) is not None:
            raise ApiError(409, "conflict", "That photo is already being saved. Try again.")
        if batch.item_count >= MAX_ITEMS:
            raise ApiError(
                409,
                "scan_full",
                f"A stack holds {MAX_ITEMS} photos. Save this one and start another.",
            )
        doc = documents.create(
            db,
            user,
            stored,
            document_id=document_id,
            kind="receipt",
            car_id=batch.car_id,
            title="Gas receipt photo",
        )
        item = FuelScanItem(
            id=form.id,
            user_id=user.id,
            batch_id=batch.id,
            document_id=doc.id,
            position=form.position if form.position is not None else batch.item_count,
            source=form.source,
            taken_at=form.taken_at,
            status="unread",
        )
        db.add(item)
        batch.item_count += 1
        _touched(batch, utcnow())
        if phone_reading is not None:
            _keep_phone_reading(db, user, item, phone_reading, tz)
        else:
            _reserve_or_refuse(db, settings, provider, user, batch, item, prepared)
        db.commit()
    except BaseException:
        db.rollback()
        storage.remove(settings.files_dir, stored.relative_path)
        raise
    if item.status == "reading":
        _read(db, settings, provider, user, batch, item, prepared, tz)
    return item


def retry_read(
    db: Session,
    settings: Settings,
    provider: AiProvider,
    user: User,
    batch: FuelScanBatch,
    item: FuelScanItem,
    reading: PhoneReading | None = None,
) -> FuelScanItem:
    """Read a photo again on purpose (it failed, or wasn't read). A photo being read, or
    already read, comes back as it is. `reading`: the phone read it, for an account that chose
    Apple Intelligence on their iPhone."""
    expire_stale(db, item)
    if item.status not in ("failed", "unread") or batch.status != "open":
        return item
    if chose_on_device(db, user.id):
        begin_write(db, user.id)
        db.refresh(item)
        if item.status in ("failed", "unread") and reading is not None:
            _keep_phone_reading(db, user, item, reading, user_zone(db, user.id))
            _touched(batch, utcnow())
        db.commit()
        return item
    doc = owned(db, Document, user.id, item.document_id)
    if doc is None:
        raise ApiError(404, "not_found", "That photo was deleted.")
    data = storage.resolve(settings.files_dir, doc.file_path).read_bytes()
    prepared = Prepared(data, doc.mime, receipts.file_block(data, doc.mime))
    begin_write(db, user.id)
    db.refresh(batch)
    db.refresh(item)
    if item.status not in ("failed", "unread"):
        db.commit()
        return item
    item.reason = None
    _touched(batch, utcnow())
    _reserve_or_refuse(db, settings, provider, user, batch, item, prepared)
    db.commit()
    if item.status == "reading":
        _read(db, settings, provider, user, batch, item, prepared, user_zone(db, user.id))
    return item


def expire_stale(db: Session, item: FuelScanItem) -> None:
    """A read left in progress by a restart counts as failed (its reservation stays spent)."""
    started = item.read_started_at
    if item.status == "reading" and (started is None or started < utcnow() - STALE_READ):
        item.status = "failed"
        item.reason = "interrupted"
        db.commit()


# --- The AI budget ---------------------------------------------------------------------------


def cost_micros(settings: Settings, input_tokens: int, output_tokens: int) -> int:
    """A dollar per million tokens is a micro-dollar per token. Rounded up, never down."""
    return int(
        (
            settings.receipt_ai_input_usd_per_mtok * input_tokens
            + settings.receipt_ai_output_usd_per_mtok * output_tokens
        ).to_integral_value(rounding=ROUND_CEILING)
    )


def reservation(settings: Settings, mime: str) -> int:
    """The most one read can cost: a byte per token for the text (an overestimate), a generous
    count for the photo, and every output token allowed."""
    text = SYSTEM + _PROMPT_SAMPLE + json.dumps(ScanAnswer.model_json_schema())
    picture = PDF_TOKENS if mime == "application/pdf" else IMAGE_TOKENS
    return cost_micros(settings, len(text.encode("utf-8")) + picture + 512, MAX_OUTPUT_TOKENS)


def _budget_prices(db: Session, settings: Settings, user: User) -> Settings:
    """The prices to count with: reads on the person's own key cost the server's budget nothing."""
    if route_for(db, user, settings).own_key:
        return replace(
            settings,
            receipt_ai_input_usd_per_mtok=Decimal(0),
            receipt_ai_output_usd_per_mtok=Decimal(0),
        )
    return settings


def month_reserved(db: Session, user_id: str) -> int:
    now = utcnow()
    month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return int(
        db.scalar(
            # Every stack read from this month, not only those opened in it: one left open over
            # the 1st can't spend outside the cap. It counts whole, which errs on the safe side.
            select(func.coalesce(func.sum(FuelScanBatch.ai_reserved_micros), 0)).where(
                FuelScanBatch.user_id == user_id, FuelScanBatch.ai_read_at >= month
            )
        )
    )


def stop_reason(
    db: Session,
    settings: Settings,
    provider: AiProvider,
    user: User,
    batch: FuelScanBatch,
    needed: int,
) -> str | None:
    """Why the next read can't happen, or None when it can."""
    if chose_on_device(db, user.id):
        return "on_device"  # the phone reads and sends the reading along with the photo
    route = route_for(db, user, settings)
    if not provider.enabled or not route.active:
        return "ai_unavailable"
    if route.own_key:
        return None  # their key, their bill: the caps below guard the server's money
    if not (
        settings.receipt_ai_input_usd_per_mtok > 0 and settings.receipt_ai_output_usd_per_mtok > 0
    ):
        return "prices_not_configured"
    if batch.ai_reserved_micros + needed > batch.ai_cap_micros:
        return "cost_cap"
    if month_reserved(db, user.id) + needed > settings.receipt_ai_monthly_cap_micros:
        return "monthly_cap"
    return None


def _reserve_or_refuse(
    db: Session,
    settings: Settings,
    provider: AiProvider,
    user: User,
    batch: FuelScanBatch,
    item: FuelScanItem,
    prepared: Prepared,
) -> None:
    """Inside the write transaction: set the worst case aside, or say why not."""
    needed = reservation(_budget_prices(db, settings, user), prepared.mime)
    reason = stop_reason(db, settings, provider, user, batch, needed)
    if reason is not None:
        item.status = "unread"
        item.reason = reason
        batch.ai_stop_reason = reason
        return
    batch.ai_reserved_micros += needed
    batch.ai_read_at = utcnow()
    item.reserved_micros += needed
    item.status = "reading"
    item.reason = None
    item.read_started_at = utcnow()


_PROMPT_SAMPLE = (
    "Today's date is 2026-10-29 in America/Los_Angeles. The photo was taken 2026-10-29 17:05. "
    "The car is a 2014 Chevrolet Malibu named Malibu that runs on gas. Read this photo."
)


def _prompt(db: Session, batch: FuelScanBatch, item: FuelScanItem, tz: ZoneInfo) -> str:
    today = utcnow().astimezone(tz).date().isoformat()
    parts = [f"Today's date is {today}."]
    if item.taken_at is not None:
        parts.append(
            f"The photo was taken {item.taken_at.astimezone(tz):%Y-%m-%d %H:%M} (phone's clock)."
        )
    car = owned(db, Car, batch.user_id, batch.car_id)
    if car is not None:
        about = " ".join(str(p) for p in (car.year, car.make, car.model) if p)
        parts.append(f"The car is {about or 'a car'} named {car.name[:40]}.")
    parts.append("Read this photo.")
    return " ".join(parts)[:400]


def parse_phone_reading(db: Session, user: User, text: str | None) -> PhoneReading | None:
    """A reading sent with a photo counts only from an account that chose the phone to read."""
    if text is None or not chose_on_device(db, user.id):
        return None
    try:
        return PhoneReading.model_validate_json(text)
    except ValidationError as exc:
        raise invalid(exc) from None


def _keep_phone_reading(
    db: Session, user: User, item: FuelScanItem, reading: PhoneReading, tz: ZoneInfo
) -> None:
    result = take_phone_reading(reading)
    item.reading = result.reading
    item.note = result.note
    item.status = "read" if result.usable else "unread"
    item.reason = None if result.usable else "not_fuel"
    _name_document(db, user.id, item, tz)


def _read(
    db: Session,
    settings: Settings,
    provider: AiProvider,
    user: User,
    batch: FuelScanBatch,
    item: FuelScanItem,
    prepared: Prepared,
    tz: ZoneInfo,
) -> None:
    """One AI call with nothing locked, then the answer (or failure) and the real cost saved."""
    prompt = _prompt(db, batch, item, tz)
    car = owned(db, Car, user.id, batch.car_id)
    current = odometer_estimate(db, car, tz) if car is not None else None
    db.commit()  # no SQLite write lock while waiting for the AI
    outcome: AiResult[ScanAnswer] | AiFailed | None = None
    try:
        outcome = provider.complete_json(
            tier="smart",
            system=SYSTEM,
            content=[prepared.block, text_block(prompt)],
            output=ScanAnswer,
            purpose="receipt",
            max_tokens=MAX_OUTPUT_TOKENS,
            timeout=READ_TIMEOUT,
            max_retries=0,  # a retry is the user's call (retry_read), never a hidden second charge
        )
    except AiFailed as failure:
        outcome = failure
    except AiError:
        outcome = None  # nothing was sent; the reservation stays (it's given back below)

    begin_write(db, user.id)
    db.refresh(batch)
    db.refresh(item)
    if outcome is not None:
        record(db, user_id=user.id, purpose="receipt", outcome=outcome, subject_id=item.id)
    prices = _budget_prices(db, settings, user)
    _settle(prices, batch, item, outcome, held=reservation(prices, prepared.mime))
    if isinstance(outcome, AiResult):
        batch.ai_reads += 1
        result = interpret(outcome.data, tz, taken_at=item.taken_at, current_odometer=current)
        item.reading = result.reading
        item.note = result.note
        item.status = "read" if result.usable else "unread"
        item.reason = None if result.usable else "not_fuel"
        _name_document(db, user.id, item, tz)
    else:
        item.status = "failed"
        item.reason = "ai_failed"
    db.commit()


def _settle(
    settings: Settings,
    batch: FuelScanBatch,
    item: FuelScanItem,
    outcome: AiResult[Any] | AiFailed | None,
    *,
    held: int,
) -> None:
    """Swap this read's worst case (`held`) for what it cost. An earlier read of the same photo
    that timed out keeps its own reservation: it may have been billed."""
    if outcome is None:
        actual = 0  # nothing was sent
    else:
        actual = cost_micros(settings, outcome.usage.input_tokens, outcome.usage.output_tokens)
    batch.ai_spent_micros += actual
    item.spent_micros += actual
    if isinstance(outcome, AiFailed) and outcome.reason in ("timeout", "connection"):
        return  # unknown billing: keep the whole reservation
    batch.ai_reserved_micros += actual - held
    item.reserved_micros += actual - held


def _name_document(db: Session, user_id: str, item: FuelScanItem, tz: ZoneInfo) -> None:
    doc = owned(db, Document, user_id, item.document_id)
    if doc is None or item.reading is None:
        return
    kind = item.reading.get("photoKind")
    what = {"pump_display": "Pump photo", "dash_display": "Dash photo"}.get(kind, "Gas receipt")
    filled = item.reading.get("filledAt")
    day = local_date(to_utc(datetime.fromisoformat(filled)), tz) if filled else None
    title = f"{what}, {day:%b} {day.day}, {day.year}" if day else what
    station = item.reading.get("station")
    if station and kind == "receipt":
        title = (
            f"{station[:60]} receipt, {day:%b} {day.day}, {day.year}"
            if day
            else f"{station[:60]} receipt"
        )
    if doc.title != title or doc.issued_on != day:
        doc.title = title
        doc.issued_on = day
        touch(db, doc, ["title", "issued_on"])


# --- Reading it back -------------------------------------------------------------------------


def ai_out(
    db: Session, settings: Settings, provider: AiProvider, user: User, batch: FuelScanBatch
) -> AiOut:
    reason = stop_reason(db, settings, provider, user, batch, reservation(settings, "image/jpeg"))
    if reason == "on_device":
        reason = None  # the phone reads them: nothing has stopped
    return AiOut(
        reading=reason is None and batch.status == "open",
        stop_reason=reason,
        cap_usd=batch.ai_cap_micros / 1_000_000,
        reserved_usd=round(batch.ai_reserved_micros / 1_000_000, 6),
        spent_usd=round(batch.ai_spent_micros / 1_000_000, 6),
        reads=batch.ai_reads,
    )


def item_out(db: Session, item: FuelScanItem) -> ItemOut:
    doc = owned(db, Document, item.user_id, item.document_id)
    return ItemOut(
        id=item.id,
        batch_id=item.batch_id,
        position=item.position,
        source=item.source,
        taken_at=item.taken_at,
        status=item.status,
        reason=item.reason,
        message=MESSAGES.get(item.reason or ""),
        document=DocumentOut.of(doc) if doc is not None else None,
        reading=item.reading,
        fillup_id=item.fillup_id,
    )


def batch_out(
    db: Session,
    settings: Settings,
    provider: AiProvider,
    user: User,
    batch: FuelScanBatch,
    *,
    full: bool = True,
) -> BatchOut:
    out = BatchOut(
        id=batch.id,
        car_id=batch.car_id,
        status=batch.status,
        item_count=batch.item_count,
        max_items=MAX_ITEMS,
        ai=ai_out(db, settings, provider, user, batch),
        created_at=batch.created_at,
        updated_at=batch.updated_at,
        expires_at=discard_at(batch) if batch.status == "open" else None,
    )
    if not full:
        return out
    items = items_of(db, batch)
    for item in items:
        expire_stale(db, item)
    tz = user_zone(db, user.id)
    entries = [_entry(item, tz) for item in items if item.status in OPEN_STATES]
    found = scan_review.review(entries, _known(db, user.id, batch.car_id, tz))
    rank = {item_id: index for index, item_id in enumerate(found.order)}
    items.sort(key=lambda i: (rank.get(i.id, len(rank)), i.position))
    out.items = [item_out(db, item) for item in items]
    out.suggestions = SuggestionsOut(
        order=found.order,
        date_windows=[
            WindowOut(item_id=k, earliest=w.start, latest=w.end, basis=w.basis)
            for k, w in found.windows.items()
        ],
        duplicates=[
            DuplicateOut(item_ids=list(d.item_ids), fillup_id=d.fillup_id, reason=d.reason)
            for d in found.duplicates
        ],
        mismatches=[
            MismatchOut(item_id=m.item_id, kind=m.kind, message=m.message, other_id=m.other_id)
            for m in found.mismatches
        ],
    )
    return out


def _entry(item: FuelScanItem, tz: ZoneInfo) -> scan_review.Entry:
    reading = item.reading or {}
    filled = reading.get("filledAt")
    day = local_date(to_utc(datetime.fromisoformat(filled)), tz) if filled else None
    return scan_review.Entry(
        id=item.id,
        position=item.position,
        day=day,
        kind=reading.get("photoKind") or "receipt",
        odometer=reading.get("odometer"),
        trip_miles=reading.get("tripMiles"),
        dash_mpg=reading.get("dashMpg"),
        gallons=reading.get("gallons"),
        total=reading.get("total"),
    )


def _known(db: Session, user_id: str, car_id: str | None, tz: ZoneInfo) -> list[scan_review.Known]:
    """The car's saved fill-ups (and ones with no car yet), for duplicates and anchors."""
    stmt = select(FuelFillup).where(FuelFillup.user_id == user_id, FuelFillup.deleted_at.is_(None))
    if car_id is not None:
        stmt = stmt.where((FuelFillup.car_id == car_id) | FuelFillup.car_id.is_(None))
    return [
        scan_review.Known(
            id=f.id,
            day=local_date(f.filled_at, tz),
            odometer=f.odometer if f.car_id == car_id else None,
            gallons=f.gallons,
            total=f.total_cents / 100 if f.total_cents is not None else None,
            is_full_tank=bool(f.is_full_tank),
        )
        for f in db.scalars(stmt)
    ]


# --- Saving ----------------------------------------------------------------------------------


@dataclass
class Saved:
    fillups: list[FuelFillup]
    documents: list[Document]


def save(db: Session, user: User, batch: FuelScanBatch, body: SaveIn) -> Saved:
    """Turn reviewed photos into fill-ups, in one transaction. 409 if a photo is still being
    read or was saved to a different fill-up; saving the same thing again changes nothing."""
    begin_write(db, user.id)
    db.refresh(batch)
    if batch.status == "discarded":
        raise ApiError(409, "conflict", "That stack was thrown away.")
    items = {item.id: item for item in items_of(db, batch)}
    for item in items.values():
        expire_stale(db, item)
    seen: set[str] = set()
    for item_id in [i for f in body.fillups for i in f.item_ids] + list(body.skip):
        if item_id in seen:
            raise ApiError(422, "invalid_request", "itemIds: A photo can go in only one place.")
        seen.add(item_id)
        if item_id not in items:
            raise ApiError(422, "invalid_request", "itemIds: That photo isn't in this stack.")
        if items[item_id].status == "reading":
            raise ApiError(409, "conflict", "Redlyn is still reading some photos. Try again soon.")

    tz = user_zone(db, user.id)
    now = utcnow()
    saved: list[FuelFillup] = []
    touched_docs: dict[str, Document] = {}
    for index, entry in enumerate(body.fillups):
        photos = [items[i] for i in entry.item_ids]
        target = _save_one(db, user, batch, entry, photos, now, index)
        saved.append(target)
        for item in photos:
            item.status = "saved"
            item.fillup_id = target.id
            doc = owned(db, Document, user.id, item.document_id)
            if doc is not None:
                _file_document(db, doc, target, item, tz)
                touched_docs[doc.id] = doc
        if target.odometer is not None:
            recompute_for_car(db, user.id, target.car_id)
    for item_id in body.skip:
        item = items[item_id]
        if item.status == "skipped":
            continue
        if item.status == "saved":
            raise ApiError(409, "conflict", "That photo is already saved to a fill-up.")
        _delete_document(db, user.id, item.document_id)
        item.status = "skipped"
    if not any(i.status in OPEN_STATES for i in items.values()):
        batch.status = "saved"
    _touched(batch, now)
    db.flush()
    db.commit()
    return Saved(saved, list(touched_docs.values()))


def _save_one(
    db: Session,
    user: User,
    batch: FuelScanBatch,
    entry: SaveFillup,
    photos: list[FuelScanItem],
    now: datetime,
    index: int,
) -> FuelFillup:
    where = f"fillups[{index}]"
    if entry.car_id is not None and owned(db, Car, user.id, entry.car_id) is None:
        raise ApiError(422, "invalid_request", f"{where}.carId: There's no such car.")
    doc_ids = [i.document_id for i in photos if i.document_id is not None]
    target_id = entry.merge_into or entry.id
    for item in photos:
        if item.status == "saved" and item.fillup_id != target_id:
            raise ApiError(409, "conflict", "That photo is already saved to another fill-up.")
        if item.status == "skipped":
            raise ApiError(409, "conflict", "That photo was skipped and deleted.")

    values: dict[str, Any] = {
        "filled_at": entry.filled_at,
        "is_full_tank": entry.is_full_tank,
        "date_window_from": entry.date_window_from,
        "date_window_to": entry.date_window_to,
    }
    for name in (
        "car_id",
        "gallons",
        "odometer",
        "trip_miles",
        "dash_mpg",
        "fuel_grade",
        "station",
        "station_address",
        "notes",
    ):
        value = getattr(entry, name)
        if value is not None:
            values[name] = value.strip() or None if isinstance(value, str) else value
    if entry.price_per_gallon is not None:
        values["price_per_gallon_mills"] = to_mills(entry.price_per_gallon)
    if entry.total is not None:
        values["total_cents"] = to_cents(entry.total)

    if entry.merge_into is not None:
        row = owned(db, FuelFillup, user.id, entry.merge_into)
        if row is None:
            raise ApiError(422, "invalid_request", f"{where}.mergeInto: There's no such fill-up.")
        if all(i.status == "saved" for i in photos):
            return row  # saved before: a retry
        merge(db, row, values, now)
        listed = list(row.document_ids or [])
        row.document_ids = listed + [d for d in doc_ids if d not in listed]
        changed = ["document_ids"]
        if row.receipt_document_id is None and doc_ids:
            row.receipt_document_id = doc_ids[0]
            changed.append("receipt_document_id")
        touch(db, row, changed, now)
        derived = derive_third(row, set(values))
        if derived is not None:
            touch(db, row, [derived], now)
        _check(row, where)
        return row

    existing = db.get(FuelFillup, entry.id)
    if existing is not None:
        if existing.user_id == user.id and all(
            i.status == "saved" and i.fillup_id == existing.id for i in photos
        ):
            return existing  # saved before: a retry
        raise ApiError(409, "conflict", "That fill-up id is already in use. Make a new one.")
    row = FuelFillup(
        id=entry.id,
        user_id=user.id,
        source="photo",
        receipt_document_id=doc_ids[0] if doc_ids else None,
        document_ids=doc_ids,
        **values,
    )
    derive_third(row, set())
    _check(row, where)
    db.add(row)
    touch(db, row, ["id", "source", "receipt_document_id", "document_ids", *values], now)
    return row


def _check(row: FuelFillup, where: str) -> None:
    try:
        check_fillup(row)
    except ApiError as error:
        raise ApiError(error.status, error.code, f"{where}.{error.message}") from None


def _file_document(
    db: Session, doc: Document, fill: FuelFillup, item: FuelScanItem, tz: ZoneInfo
) -> None:
    """A saved photo belongs to its fill-up's car and day."""
    day: date = fill.date_window_from or local_date(fill.filled_at, tz)
    changed = []
    if doc.car_id != fill.car_id:
        doc.car_id = fill.car_id
        changed.append("car_id")
    if doc.issued_on != day:
        doc.issued_on = day
        changed.append("issued_on")
    if doc.title in (None, "Gas receipt photo"):
        kind = (item.reading or {}).get("photoKind")
        what = {"pump_display": "Pump photo", "dash_display": "Dash photo"}.get(kind, "Gas receipt")
        doc.title = f"{what}, {day:%b} {day.day}, {day.year}"
        changed.append("title")
    if changed:
        touch(db, doc, changed)


def _delete_document(db: Session, user_id: str, document_id: str | None) -> None:
    doc = owned(db, Document, user_id, document_id)
    if doc is None:
        return
    doc.deleted_at = utcnow()
    touch(db, doc, ["deleted_at"])
    documents.on_delete(db, doc)


def saved_out(saved: Saved) -> dict[str, Any]:
    return {
        "fillups": [FillupOut.of(f).model_dump(mode="json") for f in saved.fillups],
        "documents": [DocumentOut.of(d).model_dump(mode="json") for d in saved.documents],
    }


__all__ = [
    "ABANDONED_AFTER",
    "BATCHES_PER_USER",
    "WARN_BEFORE",
    "ITEMS_PER_USER",
    "MAX_ITEMS",
    "add_item",
    "batch_or_404",
    "batch_out",
    "close_abandoned",
    "discard",
    "discard_at",
    "existing_item",
    "note_opened",
    "open_batches",
    "parse_form",
    "prepare",
    "retry_read",
    "save",
    "saved_out",
    "start",
    "warn_expiring",
    "warning_waiting",
]
