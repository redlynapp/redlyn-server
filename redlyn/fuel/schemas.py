"""JSON shapes for fuel (docs/API.md, "fuelFillup" and "Fuel")."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, StringConstraints, field_validator

from ..core.ids import IdRef
from ..core.schema import ApiModel, UtcTimestamp
from ..documents.schemas import DocumentOut
from ..garage.common import from_cents, from_mills
from ..models import FuelFillup

Gallons = Annotated[float, Field(gt=0, le=1000, allow_inf_nan=False)]
PricePerGallon = Annotated[float, Field(gt=0, le=100, allow_inf_nan=False)]
Total = Annotated[float, Field(ge=0, le=100_000, allow_inf_nan=False)]
Odometer = Annotated[float, Field(ge=0, le=10_000_000, allow_inf_nan=False)]
Lat = Annotated[float, Field(ge=-90, le=90, allow_inf_nan=False)]
Lon = Annotated[float, Field(ge=-180, le=180, allow_inf_nan=False)]
Grade = Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, max_length=16)]
Station = Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)]
Address = Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)]
NoteText = Annotated[str, StringConstraints(max_length=10_000)]
DashMpg = Annotated[float, Field(gt=0, le=200, allow_inf_nan=False)]
TripMiles = Annotated[float, Field(gt=0, le=5_000, allow_inf_nan=False)]
MAX_FILLUP_DOCUMENTS = 20

TRIO = ("gallons", "price_per_gallon_mills", "total_cents")


class FillupFields(ApiModel):
    """What the phone may push. `source` and `externalId` are read-only."""

    car_id: IdRef | None = None
    filled_at: UtcTimestamp | None = None
    gallons: Gallons | None = None
    price_per_gallon: PricePerGallon | None = None
    total: Total | None = None
    odometer: Odometer | None = None
    is_full_tank: bool | None = None
    fuel_grade: Grade | None = None
    station: Station | None = None
    station_address: Address | None = None
    lat: Lat | None = None
    lon: Lon | None = None
    receipt_document_id: IdRef | None = None
    notes: NoteText | None = None
    dash_mpg: DashMpg | None = None
    trip_miles: TripMiles | None = None
    document_ids: Annotated[list[IdRef], Field(max_length=MAX_FILLUP_DOCUMENTS)] | None = None
    date_window_from: date | None = None
    date_window_to: date | None = None
    mpg_confirmed: bool | None = None


class FillupOut(ApiModel):
    id: str
    car_id: str | None
    filled_at: UtcTimestamp
    gallons: float | None
    price_per_gallon: float | None
    total: float | None
    odometer: float | None
    is_full_tank: bool
    fuel_grade: str | None
    station: str | None
    station_address: str | None
    lat: float | None
    lon: float | None
    source: str
    external_id: str | None
    receipt_document_id: str | None
    notes: str | None
    dash_mpg: float | None
    trip_miles: float | None
    document_ids: list[str]
    date_window_from: date | None
    date_window_to: date | None
    mpg_confirmed: bool
    created_at: UtcTimestamp
    updated_at: UtcTimestamp

    @classmethod
    def of(cls, row: FuelFillup) -> FillupOut:
        return cls(
            id=row.id,
            car_id=row.car_id,
            filled_at=row.filled_at,
            gallons=None if row.gallons is None else round(row.gallons, 3),
            price_per_gallon=from_mills(row.price_per_gallon_mills),
            total=from_cents(row.total_cents),
            odometer=row.odometer,
            is_full_tank=bool(row.is_full_tank),
            fuel_grade=row.fuel_grade,
            station=row.station,
            station_address=row.station_address,
            lat=row.lat,
            lon=row.lon,
            source=row.source,
            external_id=row.external_id,
            receipt_document_id=row.receipt_document_id,
            notes=row.notes,
            dash_mpg=row.dash_mpg,
            trip_miles=row.trip_miles,
            document_ids=list(row.document_ids or []),
            date_window_from=row.date_window_from,
            date_window_to=row.date_window_to,
            mpg_confirmed=bool(row.mpg_confirmed),
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


def to_json(row: FuelFillup) -> dict[str, Any]:
    return FillupOut.of(row).model_dump(mode="json")


class StatsOut(ApiModel):
    car_id: str
    fillups: int
    gallons: float | None
    spend: float | None
    miles: float | None
    mpg: float | None
    cost_per_mile: float | None


class ReceiptOut(ApiModel):
    fillup: FillupOut
    document: DocumentOut | None
    unsure: list[str]


# --- Receipts sent in by an assistant --------------------------------------------------------


class IngestReceipt(ApiModel):
    filename: Annotated[str, StringConstraints(max_length=255)] | None = None
    mime: Annotated[str, StringConstraints(max_length=100)] | None = None
    base64: str


class FuelIngest(ApiModel):
    # Whose receipt. An assistant's key already says, so only the old server-wide key needs it.
    account_email: Annotated[str, StringConstraints(max_length=254)] | None = None
    external_id: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
    ]
    filled_at: UtcTimestamp
    gallons: Gallons | None = None
    price_per_gallon: PricePerGallon | None = None
    total: Total | None = None
    odometer: Odometer | None = None
    fuel_grade: Grade | None = None
    station: Station | None = None
    station_address: Address | None = None
    lat: Lat | None = None
    lon: Lon | None = None
    car_hint: Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None = None
    receipt: IngestReceipt | None = None

    @field_validator("account_email")
    @classmethod
    def _email(cls, value: str | None) -> str | None:
        # The same normalizing as signup: accounts are kept trimmed and lowercased.
        return value.strip().lower() if value is not None else None


class IngestOut(ApiModel):
    fillup_id: str
    created: bool


# What AI reads off a receipt photo (snake_case: this is the model's answer, not the wire).

UnsureField = Literal[
    "filledAt",
    "gallons",
    "pricePerGallon",
    "total",
    "odometer",
    "fuelGrade",
    "station",
    "stationAddress",
]


class ReceiptReading(BaseModel):
    is_fuel_receipt: bool = Field(
        description="True only for a receipt or pump screen for buying vehicle fuel."
    )
    filled_at_local: str | None = Field(
        description='Purchase date and time exactly as printed, as local "YYYY-MM-DDTHH:MM" '
        '(use "T00:00" if only the date is printed). Null if there is no date.'
    )
    gallons: float | None = Field(description="US gallons of fuel bought.")
    price_per_gallon: float | None = Field(description="Dollars per US gallon, e.g. 4.599.")
    total: float | None = Field(description="Dollars paid for the fuel, e.g. 57.11.")
    fuel_grade: Literal["regular", "midgrade", "premium", "diesel"] | None = Field(
        description="The grade, if printed."
    )
    station: str | None = Field(description="The station's brand or name, e.g. Chevron.")
    station_address: str | None = Field(description="The station's street address, one line.")
    odometer: float | None = Field(description="Odometer miles, only if printed (fleet cards).")
    unsure: list[UnsureField] = Field(
        description="Fields you filled in but couldn't read with confidence."
    )
