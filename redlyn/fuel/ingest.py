"""POST /api/ingest/fuel: an assistant sends AtoB fuel receipts for an account.

- Auth is a named assistant's own key (Settings → Connections), in `X-Redlyn-Ingest-Key` or as a
  bearer token, checked before the body is read. That key only ever writes into its owner's
  account. `accountEmail` is optional with it; an email that isn't the owner's gets 404.
- The old server-wide key (RECEIPT_INGEST_KEY) keeps working until it's retired from the
  server's settings: compared in constant time, and only writes into the accounts
  in RECEIPT_INGEST_ACCOUNTS (default: the server's admins). Any other email, unknown or turned
  off, gets the same 404 account_not_found. No such key and no assistant key: 503 ingest_disabled.
- Idempotent on the receipt: the same `externalId` for the same account returns the fill-up
  made the first time (`created: false`) and changes nothing, even if the person deleted it since.
- `carHint` matches a car's name, plate, or the last 6 of its VIN; when it matches no car, or
  more than one, the fill-up waits for the person to pick the car.
"""

from __future__ import annotations

import base64
import binascii
import io
import json
import re
from dataclasses import dataclass
from datetime import datetime

from fastapi import Request
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..core.config import Settings
from ..core.errors import ApiError
from ..core.syncing import touch
from ..documents import service as documents
from ..documents import storage
from ..garage.common import to_cents, to_mills
from ..garage.reminders import recompute_for_car
from ..models import Car, FuelFillup, User, new_id
from .schemas import TRIO, FuelIngest
from .sync import derive_third

SOURCE = "atob"

MAX_BODY_BYTES = (storage.MAX_FILE_BYTES * 4) // 3 + 1024 * 1024
"""Room for a base64 receipt at the upload limit, plus the other fields."""


async def read_json(request: Request, *, limit: int | None = None) -> object:
    """Read and parse a JSON body, stopping at `limit` bytes (default: room for a base64
    receipt at the upload limit, plus the other fields)."""
    if limit is None:
        limit = (storage.MAX_FILE_BYTES * 4) // 3 + 1024 * 1024  # MAX_BODY_BYTES, patchable
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        raise ApiError(413, "too_large", "That request is too large.")
    chunks: list[bytes] = []
    seen = 0
    async for chunk in request.stream():
        seen += len(chunk)
        if seen > limit:
            raise ApiError(413, "too_large", "That request is too large.")
        chunks.append(chunk)
    try:
        return json.loads(b"".join(chunks))
    except (ValueError, UnicodeDecodeError):
        raise ApiError(400, "bad_request", "The request body isn't valid JSON.") from None


@dataclass(frozen=True)
class IngestResult:
    fillup_id: str
    created: bool


def ingest(
    db: Session, settings: Settings, body: FuelIngest, *, assistant_owner: User | None = None
) -> IngestResult:
    """`assistant_owner`: whose assistant key this came with. None: the server-wide key."""
    if (
        sum(getattr(body, name) is not None for name in ("gallons", "price_per_gallon", "total"))
        < 2
    ):
        raise ApiError(
            422,
            "invalid_request",
            "gallons: Give at least two of gallons, pricePerGallon and total.",
        )
    if assistant_owner is not None:
        # Its own person only, whatever the body says.
        user = assistant_owner
        if body.account_email not in (None, user.email):
            raise _account_not_found()
    else:
        user = None
        if body.account_email:
            user = db.scalar(select(User).where(User.email == body.account_email))
        elif body.account_email is None:
            raise ApiError(422, "invalid_request", "accountEmail: Say whose receipt this is.")
        if user is None or user.disabled_at is not None or not may_post_to(settings, user):
            # One answer for every account this key can't post to, so the key can't be used to
            # learn which emails have accounts here.
            raise _account_not_found()

    existing = _existing(db, user.id, body.external_id)
    if existing is not None:
        return IngestResult(existing, created=False)

    receipt = _decode_receipt(body)
    if receipt is not None:
        storage.check_room(db, settings, user.id, len(receipt))
    car_id = match_car(db, user.id, body.car_hint)
    fillup_id = new_id()
    stored = None
    try:
        document = None
        if receipt is not None:
            document_id = new_id()
            stored = storage.store(settings.files_dir, user.id, document_id, io.BytesIO(receipt))
            document = documents.create(
                db,
                user,
                stored,
                document_id=document_id,
                kind="receipt",
                car_id=car_id,
                title=_title(body),
            )
        row = FuelFillup(
            id=fillup_id,
            user_id=user.id,
            car_id=car_id,
            filled_at=body.filled_at,
            gallons=body.gallons,
            price_per_gallon_mills=to_mills(body.price_per_gallon),
            total_cents=to_cents(body.total),
            odometer=body.odometer,
            is_full_tank=True,
            fuel_grade=body.fuel_grade or None,
            station=body.station or None,
            station_address=body.station_address or None,
            lat=body.lat,
            lon=body.lon,
            source=SOURCE,
            external_id=body.external_id,
            receipt_document_id=document.id if document is not None else None,
        )
        derive_third(row, set())
        db.add(row)
        touch(db, row, ["car_id", "filled_at", *TRIO, "odometer", "station", "external_id"])
        if row.odometer is not None:
            db.flush()
            recompute_for_car(db, user.id, car_id)
        db.commit()
    except IntegrityError:
        # The same receipt posted twice at once: the other request saved it.
        db.rollback()
        if stored is not None:
            storage.remove(settings.files_dir, stored.relative_path)
        existing = _existing(db, user.id, body.external_id)
        if existing is None:
            raise
        return IngestResult(existing, created=False)
    except BaseException:
        db.rollback()
        if stored is not None:
            storage.remove(settings.files_dir, stored.relative_path)
        raise
    return IngestResult(fillup_id, created=True)


def _account_not_found() -> ApiError:
    return ApiError(404, "account_not_found", "That key can't post receipts to that account.")


def may_post_to(settings: Settings, user: User) -> bool:
    """Whether the server-wide key may write into this account: the ones listed in
    RECEIPT_INGEST_ACCOUNTS, or the server's admins when that isn't set. One key can't write into
    everyone's account (a receipt email that talks an assistant into posting elsewhere goes
    nowhere)."""
    if settings.receipt_ingest_accounts is None:
        return bool(user.is_admin)
    return user.email in settings.receipt_ingest_accounts


def last_receipt_at(db: Session, user_id: str) -> datetime | None:
    """When an assistant last posted a receipt for this user (GET /api/connections)."""
    return db.scalar(
        select(func.max(FuelFillup.created_at)).where(
            FuelFillup.user_id == user_id, FuelFillup.source == "atob"
        )
    )


def match_car(db: Session, user_id: str, hint: str | None) -> str | None:
    """The one car the hint names: by name, then plate, then the last 6 of the VIN."""
    if not hint:
        return None
    words = " ".join(hint.lower().split())
    squashed = re.sub(r"[^a-z0-9]", "", words)
    cars = list(db.scalars(select(Car).where(Car.user_id == user_id, Car.deleted_at.is_(None))))

    def pick(matches: list[Car]) -> str | None:
        unsold = [car for car in matches if car.sold_on is None]
        chosen = unsold or matches
        return chosen[0].id if len(chosen) == 1 else None

    def name(car: Car) -> str:
        return " ".join(car.name.lower().split())

    exact = [car for car in cars if name(car) == words]
    if exact:
        return pick(exact)
    if squashed:
        by_plate = [
            car
            for car in cars
            if car.plate and re.sub(r"[^a-z0-9]", "", car.plate.lower()) == squashed
        ]
        if by_plate:
            return pick(by_plate)
        if len(squashed) == 6:
            by_vin = [car for car in cars if car.vin and car.vin[-6:].lower() == squashed]
            if by_vin:
                return pick(by_vin)
    partial = [
        car for car in cars if len(name(car)) >= 3 and (name(car) in words or words in name(car))
    ]
    return pick(partial) if partial else None


def _existing(db: Session, user_id: str, external_id: str) -> str | None:
    return db.scalar(
        select(FuelFillup.id).where(
            FuelFillup.user_id == user_id,
            FuelFillup.source == SOURCE,
            FuelFillup.external_id == external_id,
        )
    )


def _decode_receipt(body: FuelIngest) -> bytes | None:
    if body.receipt is None:
        return None
    text = "".join(body.receipt.base64.split())
    if len(text) > (storage.MAX_FILE_BYTES * 4) // 3 + 4:
        raise storage.too_large()
    try:
        data = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise ApiError(422, "invalid_request", "receipt.base64: isn't valid base64.") from None
    if not data:
        raise ApiError(422, "invalid_request", "receipt.base64: The file is empty.")
    if len(data) > storage.MAX_FILE_BYTES:
        raise storage.too_large()
    if storage.sniff(data[:1024]) is None:
        raise storage.unsupported()
    return data


def _title(body: FuelIngest) -> str:
    when = body.filled_at.date().isoformat()
    return f"{body.station} fuel receipt, {when}" if body.station else f"Fuel receipt, {when}"
