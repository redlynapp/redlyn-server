"""JSON shapes for scanning a stack of receipts (docs/API.md, "Scanning a stack of receipts")."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal

from pydantic import Field

from ..core.ids import IdRef, UuidStr
from ..core.schema import ApiModel, UtcTimestamp
from ..documents.schemas import DocumentOut
from .schemas import (
    Address,
    DashMpg,
    Gallons,
    Grade,
    NoteText,
    Odometer,
    PricePerGallon,
    Station,
    Total,
    TripMiles,
)

MAX_SAVE = 500
MAX_PHOTOS_PER_FILLUP = 10


class BatchIn(ApiModel):
    id: UuidStr | None = None  # phone-generated, so a retried start finds the same stack
    car_id: IdRef | None = None


class ItemForm(ApiModel):
    """The plain fields sent with one photo (multipart)."""

    id: UuidStr
    source: Literal["camera", "library"] = "camera"
    taken_at: UtcTimestamp | None = None  # a camera-roll photo's own time (EXIF)
    position: Annotated[int, Field(ge=0, le=100_000)] | None = None
    # JSON of a PhoneReading: what Apple Intelligence on the phone read off this photo.
    reading: Annotated[str, Field(max_length=8_000)] | None = None


# The fields a reading can be sure or unsure of (scan_reading.UNSURE_ORDER): nothing else, whatever
# the length, gets kept on the item.
ReadingField = Literal[
    "filledAt",
    "station",
    "stationAddress",
    "gallons",
    "pricePerGallon",
    "total",
    "fuelGrade",
    "dashMpg",
    "tripMiles",
    "odometer",
    "milesKind",
]


class PhoneReading(ApiModel):
    """A reading made on the phone, for an account that chose Apple Intelligence on their iPhone.
    The same wire shape as a reading made here; only the fields and limits are checked, and it's
    taken for what it is: a reading the person reviews before anything is saved."""

    photo_kind: Literal["receipt", "pump_display", "dash_display", "other"]
    filled_at: UtcTimestamp | None = None
    filled_at_source: Literal["printed", "photo"] | None = None
    time_printed: bool | None = None
    station: Annotated[str, Field(max_length=300)] | None = None
    station_address: Annotated[str, Field(max_length=500)] | None = None
    gallons: Annotated[float, Field(gt=0, le=200)] | None = None
    price_per_gallon: Annotated[float, Field(gt=0, le=20)] | None = None
    total: Annotated[float, Field(gt=0, le=2000)] | None = None
    fuel_grade: Literal["regular", "midgrade", "premium", "diesel"] | None = None
    dash_mpg: Annotated[float, Field(gt=3, le=150)] | None = None
    trip_miles: Annotated[float, Field(gt=0, le=5000)] | None = None
    odometer: Annotated[float, Field(gt=0, le=2_000_000)] | None = None
    miles_kind: Literal["trip", "odometer"] | None = None
    miles_label: Annotated[str, Field(max_length=40)] | None = None
    confidence: Annotated[
        dict[ReadingField, Literal["high", "medium", "low"]], Field(max_length=20)
    ] = {}
    unsure: Annotated[list[ReadingField], Field(max_length=20)] = []
    note: Annotated[str, Field(max_length=500)] | None = None
    payment_details_dropped: bool = False


class ReadAgainIn(ApiModel):
    reading: PhoneReading | None = None


class AiOut(ApiModel):
    reading: bool  # whether a new photo would be read now
    stop_reason: str | None  # why not
    cap_usd: float
    reserved_usd: float
    spent_usd: float
    reads: int


class ItemOut(ApiModel):
    id: str
    batch_id: str
    position: int
    source: str
    taken_at: UtcTimestamp | None
    status: str  # reading | read | unread | failed | saved | skipped
    reason: str | None
    message: str | None
    document: DocumentOut | None
    reading: dict[str, Any] | None
    fillup_id: str | None


class WindowOut(ApiModel):
    item_id: str
    earliest: date | None
    latest: date | None
    basis: str


class DuplicateOut(ApiModel):
    item_ids: list[str]
    fillup_id: str | None
    reason: str


class MismatchOut(ApiModel):
    item_id: str
    kind: str
    message: str
    other_id: str | None


class SuggestionsOut(ApiModel):
    order: list[str]
    date_windows: list[WindowOut]
    duplicates: list[DuplicateOut]
    mismatches: list[MismatchOut]


class BatchOut(ApiModel):
    id: str
    car_id: str | None
    status: str  # open | saved | discarded
    item_count: int
    max_items: int
    ai: AiOut
    created_at: UtcTimestamp
    updated_at: UtcTimestamp
    # An open stack left alone until then is thrown away (scans.ABANDONED_AFTER).
    expires_at: UtcTimestamp | None = None
    items: list[ItemOut] | None = None
    suggestions: SuggestionsOut | None = None


class SaveFillup(ApiModel):
    """One fill-up made from reviewed photos, or the photos added to a saved fill-up."""

    id: UuidStr  # the new fill-up's id (phone-generated); ignored with mergeInto
    item_ids: Annotated[list[UuidStr], Field(min_length=1, max_length=MAX_PHOTOS_PER_FILLUP)]
    merge_into: IdRef | None = None
    car_id: IdRef | None = None
    filled_at: UtcTimestamp
    gallons: Gallons | None = None
    price_per_gallon: PricePerGallon | None = None
    total: Total | None = None
    odometer: Odometer | None = None
    trip_miles: TripMiles | None = None
    dash_mpg: DashMpg | None = None
    is_full_tank: bool = True
    fuel_grade: Grade | None = None
    station: Station | None = None
    station_address: Address | None = None
    date_window_from: date | None = None
    date_window_to: date | None = None
    notes: NoteText | None = None


class SaveIn(ApiModel):
    fillups: Annotated[list[SaveFillup], Field(max_length=MAX_SAVE)] = []
    skip: Annotated[list[UuidStr], Field(max_length=MAX_SAVE)] = []
