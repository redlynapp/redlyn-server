"""Reading a fuel receipt photo with AI into a fill-up for the user to confirm.

POST /api/fuel/receipts: the photo (or PDF) goes to the smart AI tier through
core/ai.py; what it reads becomes a `fuelFillup` with `source: "photo"`, the photo is kept
as a `receipt` document, and `unsure` names the fields the app should ask the user to check.

- Photos are turned upright (EXIF), made JPEG (iPhone HEIC included) and shrunk to a 1568 px long
  edge before sending: that's all AI needs, and it keeps requests small.
- Receipt times are printed in local time; they're read in the user's time zone.
- Nothing is saved unless the reading is usable: not a fuel receipt, or fewer than two of
  gallons, price and total, is `422 receipt_unreadable`, and the photo isn't kept.
- Every AI call is logged in ai_requests, failures included.
"""

from __future__ import annotations

import io
import logging
import warnings
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pi_heif
from PIL import Image, ImageOps, UnidentifiedImageError
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PyPdfError
from sqlalchemy.orm import Session

from ..core.ai import AiFailed, AiProvider, ContentBlock, image_block, pdf_block, record, text_block
from ..core.errors import ApiError
from ..core.syncing import touch
from ..core.timestamps import to_utc, utcnow
from ..garage.common import to_cents, to_mills
from ..models import Document, FuelFillup, User
from .schemas import TRIO, ReceiptReading
from .sync import derive_third

log = logging.getLogger("redlyn.receipts")

pi_heif.register_heif_opener()

MAX_EDGE = 1568
AI_TIMEOUT = 60.0  # seconds per attempt
MAX_PDF_PAGES = 3
MAX_PDF_BYTES = 20 * 1024 * 1024  # base64 must stay under the API's 32 MB request limit

UNSURE_ORDER = (
    "filledAt",
    "gallons",
    "pricePerGallon",
    "total",
    "odometer",
    "fuelGrade",
    "station",
    "stationAddress",
)

SYSTEM = """You read fuel receipts for Redlyn, a mileage and car app. The user photographed a \
receipt (or a pump screen) for a fill-up and will check what you read before it's saved.

Read only what is printed. Never guess or fill in a value that isn't there: use null instead.

- is_fuel_receipt: true only if this is a receipt or pump display for buying vehicle fuel. A \
grocery receipt, a car wash alone, a parking ticket or a random photo is false.
- filled_at_local: the purchase date and time as printed, as "YYYY-MM-DDTHH:MM" in 24-hour \
time. If only the date is printed, use "T00:00" and list filledAt in unsure. Two-digit years \
are in this century; use today's date (given below) to settle day/month order when it's unclear.
- gallons: US gallons, with every printed decimal. If the receipt is in liters, convert \
(1 US gallon = 3.785411784 liters), convert the price per liter to price per gallon too, and \
list both in unsure.
- price_per_gallon and total: dollars. The total is what was paid for the fuel. If other items \
(snacks, a car wash) are on the receipt, use the fuel line's amount, not the grand total; if \
the fuel amount isn't printed separately, use the grand total and list total in unsure. If a \
discount was applied to the fuel, use the amount actually paid.
- fuel_grade: regular, midgrade, premium or diesel when printed (for example "UNLD" or \
"Regular" is regular, "Plus" is midgrade, "Super" or "Premium" is premium).
- station and station_address: the brand or station name, and its street address on one line.
- odometer: only if an odometer reading is printed (some fleet cards ask for it).
- unsure: every field you filled in but couldn't read with confidence (blurry, cut off, \
smudged, or worked out rather than read)."""


@dataclass(frozen=True)
class Reading:
    """A usable reading, already checked and converted for a fill-up."""

    filled_at: datetime
    gallons: float | None
    price_per_gallon_mills: int | None
    total_cents: int | None
    odometer: float | None
    fuel_grade: str | None
    station: str | None
    station_address: str | None
    unsure: list[str]


def content_for(data: bytes, mime: str, today: str) -> list[ContentBlock]:
    """What AI is sent: the receipt, then a short request."""
    return [file_block(data, mime), text_block(f"Today's date is {today}. Read this fuel receipt.")]


def file_block(data: bytes, mime: str) -> ContentBlock:
    """The photo (upright, JPEG, at most 1568 px) or the PDF's first pages, ready for AI. 422
    receipt_unreadable when it can't be opened."""
    if mime == "application/pdf":
        return pdf_block(_first_pages(data), title="Fuel receipt")
    return image_block(_jpeg_for_ai(data), "image/jpeg")


def ask_provider(
    db: Session,
    provider: AiProvider,
    user: User,
    data: bytes,
    mime: str,
    *,
    tz: ZoneInfo,
    subject_id: str,
) -> ReceiptReading:
    """One AI call, logged either way. Raises AiFailed (502) or 422 receipt_unreadable."""
    today = utcnow().astimezone(tz).date().isoformat()
    content = content_for(data, mime, today)
    try:
        result = provider.complete_json(
            tier="smart",
            system=SYSTEM,
            content=content,
            output=ReceiptReading,
            purpose="receipt",
            # The phone is waiting: one retry at most, not the tier's three long attempts.
            timeout=AI_TIMEOUT,
            max_retries=1,
        )
    except AiFailed as failure:
        record(db, user_id=user.id, purpose="receipt", outcome=failure, subject_id=subject_id)
        db.commit()
        raise
    record(db, user_id=user.id, purpose="receipt", outcome=result, subject_id=subject_id)
    db.commit()
    return result.data


def interpret(answer: ReceiptReading, tz: ZoneInfo) -> Reading:
    """Check AI's answer and turn it into fill-up values. 422 when it isn't usable."""
    if not answer.is_fuel_receipt:
        raise unreadable("That doesn't look like a fuel receipt.")
    unsure = set(answer.unsure)

    def keep(value: float | None, low: float, high: float, field: str) -> float | None:
        if value is None:
            return None
        if not (low < value <= high):
            unsure.add(field)
            return None
        return value

    gallons = keep(answer.gallons, 0, 200, "gallons")
    price = keep(answer.price_per_gallon, 0, 20, "pricePerGallon")
    total = keep(answer.total, 0, 2000, "total")
    odometer = keep(answer.odometer, 0, 2_000_000, "odometer")
    if sum(v is not None for v in (gallons, price, total)) < 2:
        raise unreadable(
            "Couldn't read the gallons and price on that receipt. Add the fill-up by hand."
        )
    if gallons is not None and price is not None and total is not None:
        expected = gallons * price
        if abs(expected - total) > max(0.05, 0.02 * total):
            unsure.update({"gallons", "pricePerGallon", "total"})

    filled_at = _local_time(answer.filled_at_local, tz)
    now = utcnow()
    if filled_at is None or filled_at > now + timedelta(hours=1):
        filled_at = now
        unsure.add("filledAt")

    return Reading(
        filled_at=filled_at,
        gallons=round(gallons, 3) if gallons is not None else None,
        price_per_gallon_mills=to_mills(price),
        total_cents=to_cents(total),
        odometer=odometer,
        fuel_grade=answer.fuel_grade,
        station=_clip(answer.station, 120),
        station_address=_clip(answer.station_address, 300),
        unsure=[name for name in UNSURE_ORDER if name in unsure],
    )


def create_fillup(
    db: Session,
    user: User,
    reading: Reading,
    *,
    fillup_id: str,
    car_id: str | None,
    document: Document,
) -> FuelFillup:
    """The draft fill-up, as a synced record. The caller commits."""
    row = FuelFillup(
        id=fillup_id,
        user_id=user.id,
        car_id=car_id,
        filled_at=reading.filled_at,
        gallons=reading.gallons,
        price_per_gallon_mills=reading.price_per_gallon_mills,
        total_cents=reading.total_cents,
        odometer=reading.odometer,
        is_full_tank=True,
        fuel_grade=reading.fuel_grade,
        station=reading.station,
        station_address=reading.station_address,
        source="photo",
        receipt_document_id=document.id,
    )
    derive_third(row, set())
    db.add(row)
    touch(db, row, ["car_id", "filled_at", *TRIO, "odometer", "fuel_grade", "station"])
    return row


def unreadable(message: str) -> ApiError:
    return ApiError(422, "receipt_unreadable", message)


# --- Getting the file ready for AI -------------------------------------------------------


MAX_PIXELS = 50_000_000
"""The biggest photo decoded (an iPhone's 48 MP photos fit). Pillow only refuses images past
about 179 MP, and a crafted 136 KB PNG that says 12000 x 12000 would take half a GB to open."""


def _jpeg_for_ai(data: bytes) -> bytes:
    try:
        with warnings.catch_warnings():
            # Pillow's "this might be a decompression bomb" warning is an error here.
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            return _shrink(data)
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise _too_many_pixels() from None
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        log.info("Receipt photo couldn't be opened: %s", type(exc).__name__)
        raise unreadable("That photo couldn't be opened. Try taking it again.") from None


def _too_many_pixels() -> ApiError:
    return unreadable("That photo is too large to read. Send a smaller photo.")


def _shrink(data: bytes) -> bytes:
    with Image.open(io.BytesIO(data)) as image:
        # Opening only reads the header: check the size before a single pixel is decoded.
        width, height = image.size
        if width * height > MAX_PIXELS:
            raise _too_many_pixels()
        if image.format == "JPEG":
            image.draft("RGB", (MAX_EDGE, MAX_EDGE))  # decode a JPEG at a reduced scale
        upright = ImageOps.exif_transpose(image)
        rgb = upright.convert("RGB")
        rgb.thumbnail((MAX_EDGE, MAX_EDGE))
        out = io.BytesIO()
        rgb.save(out, "JPEG", quality=85)
        return out.getvalue()


def _first_pages(data: bytes) -> bytes:
    """Receipts are a page or two; send at most the first three pages."""
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise unreadable("That PDF is password-protected.")
        if len(reader.pages) > MAX_PDF_PAGES:
            writer = PdfWriter()
            for page in reader.pages[:MAX_PDF_PAGES]:
                writer.add_page(page)
            out = io.BytesIO()
            writer.write(out)
            data = out.getvalue()
    except (PyPdfError, ValueError, OSError):
        raise unreadable("That PDF couldn't be opened.") from None
    if len(data) > MAX_PDF_BYTES:
        raise unreadable("That PDF is too big to read. Send a photo of the receipt instead.")
    return data


def _local_time(text: str | None, tz: ZoneInfo) -> datetime | None:
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return to_utc(parsed)


def _clip(text: str | None, limit: int) -> str | None:
    if text is None:
        return None
    text = " ".join(text.split())
    return text[:limit] or None
