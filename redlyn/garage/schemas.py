"""JSON shapes for the garage (docs/API.md, "Record types" and "Cars and the garage").

`*Out` models are what the server sends (sync pull, push results, REST reads). `*Fields` models
are what the phone may push: every field optional, unknown and read-only keys ignored.
"""

from __future__ import annotations

import re
import uuid
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, Field, StringConstraints, field_validator, model_serializer

from ..core.ids import IdRef
from ..core.schema import ApiModel, UtcTimestamp
from ..models import Car, ManualQuestion, Recall, Reminder, ServiceRecord, Todo
from .common import from_cents
from .specs import CarSpecs

FuelType = Literal["gas", "diesel", "hybrid", "plugin_hybrid", "electric"]
ReminderKind = Literal["service", "document", "other"]
TodoKind = Literal["part", "fix", "upgrade", "other"]

VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
VIN_HELP = "A VIN is 17 letters and numbers (never I, O or Q)."


def normalize_vin(value: str) -> str:
    vin = re.sub(r"[\s-]", "", value).upper()
    if not VIN_RE.fullmatch(vin):
        raise ValueError(VIN_HELP)
    return vin


def _http_link(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if value and not re.match(r"^https?://[^\s]+$", value, re.IGNORECASE):
        raise ValueError("must be a web address starting with http:// or https://")
    return value or None


# Shared field types. Limits keep one record from swallowing the database.
Name80 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Title200 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Short = Annotated[str, StringConstraints(strip_whitespace=True, max_length=60)]
NoteText = Annotated[str, StringConstraints(max_length=10_000)]
Miles = Annotated[float, Field(ge=0, le=10_000_000, allow_inf_nan=False)]
Money = Annotated[float, Field(ge=0, le=10_000_000, allow_inf_nan=False)]
Vin = Annotated[str, AfterValidator(normalize_vin)]
HttpLink = Annotated[str, StringConstraints(max_length=500), AfterValidator(_http_link)]


# --- car -------------------------------------------------------------------------------------


class DetectionName(ApiModel):
    """One Bluetooth/CarPlay route the car is known by. Opaque strings from iOS."""

    port_type: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    port_name: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    port_uid: Annotated[str, StringConstraints(max_length=200)] | None = None


class CarFields(ApiModel):
    name: Name80 | None = None
    year: Annotated[int, Field(ge=1886, le=2100)] | None = None
    make: Short | None = None
    model: Short | None = None
    trim: Short | None = None
    vin: Vin | None = None
    plate: Annotated[str, StringConstraints(strip_whitespace=True, max_length=16)] | None = None
    plate_state: Annotated[str, StringConstraints(strip_whitespace=True, max_length=8)] | None = (
        None
    )
    fuel_type: FuelType | None = None
    photo_document_id: IdRef | None = None
    detection_names: Annotated[list[DetectionName], Field(max_length=20)] | None = None
    odometer_baseline: Miles | None = None
    odometer_baseline_on: date | None = None
    placed_in_service_on: date | None = None
    is_default: bool | None = None
    sold_on: date | None = None
    notes: NoteText | None = None
    specs: CarSpecs | None = None


class CarOut(ApiModel):
    id: str
    name: str
    year: int | None
    make: str | None
    model: str | None
    trim: str | None
    vin: str | None
    plate: str | None
    plate_state: str | None
    fuel_type: str | None
    photo_document_id: str | None
    detection_names: list[dict[str, Any]]
    odometer_baseline: float | None
    odometer_baseline_on: date | None
    placed_in_service_on: date | None
    is_default: bool
    sold_on: date | None
    notes: str | None
    specs: dict[str, Any] | None = None
    # The AI's fill (garage/specs.py). Written only by the server; a push of it is ignored.
    specs_filled: dict[str, Any] | None = None
    created_at: UtcTimestamp
    updated_at: UtcTimestamp

    @classmethod
    def of(cls, car: Car) -> CarOut:
        return cls(
            id=car.id,
            name=car.name,
            year=car.year,
            make=car.make,
            model=car.model,
            trim=car.trim,
            vin=car.vin,
            plate=car.plate,
            plate_state=car.plate_state,
            fuel_type=car.fuel_type,
            photo_document_id=car.photo_document_id,
            detection_names=list(car.detection_names or []),
            odometer_baseline=car.odometer_baseline,
            odometer_baseline_on=car.odometer_baseline_on,
            placed_in_service_on=car.placed_in_service_on,
            is_default=bool(car.is_default),
            sold_on=car.sold_on,
            notes=car.notes,
            specs=car.specs or None,
            specs_filled=car.specs_filled or None,
            created_at=car.created_at,
            updated_at=car.updated_at,
        )


# --- serviceRecord ---------------------------------------------------------------------------


class ServiceRecordFields(ApiModel):
    car_id: IdRef | None = None
    performed_on: date | None = None
    odometer: Miles | None = None
    title: Title200 | None = None
    category: Annotated[str, StringConstraints(strip_whitespace=True, max_length=32)] | None = None
    cost: Money | None = None
    shop: Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None = None
    notes: NoteText | None = None
    receipt_document_id: IdRef | None = None
    reminder_id: IdRef | None = None
    quantity: Annotated[float, Field(ge=0, le=100_000, allow_inf_nan=False)] | None = None
    unit: Annotated[str, StringConstraints(strip_whitespace=True, max_length=16)] | None = None
    product: Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None = None


class ServiceRecordOut(ApiModel):
    id: str
    car_id: str
    performed_on: date
    odometer: float | None
    title: str
    category: str | None
    cost: float | None
    shop: str | None
    notes: str | None
    receipt_document_id: str | None
    reminder_id: str | None
    quantity: float | None = None
    unit: str | None = None
    product: str | None = None
    created_at: UtcTimestamp
    updated_at: UtcTimestamp

    @classmethod
    def of(cls, row: ServiceRecord) -> ServiceRecordOut:
        return cls(
            id=row.id,
            car_id=row.car_id,
            performed_on=row.performed_on,
            odometer=row.odometer,
            title=row.title,
            category=row.category,
            cost=from_cents(row.cost_cents),
            shop=row.shop,
            notes=row.notes,
            receipt_document_id=row.receipt_document_id,
            reminder_id=row.reminder_id,
            quantity=row.quantity,
            unit=row.unit,
            product=row.product,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


# --- reminder --------------------------------------------------------------------------------


class ReminderFields(ApiModel):
    car_id: IdRef | None = None
    document_id: IdRef | None = None
    kind: ReminderKind | None = None
    title: Title200 | None = None
    every_miles: Annotated[float, Field(gt=0, le=1_000_000, allow_inf_nan=False)] | None = None
    every_months: Annotated[int, Field(ge=1, le=600)] | None = None
    due_on: date | None = None
    due_odometer: Miles | None = None
    last_done_on: date | None = None
    last_done_odometer: Miles | None = None
    lead_days: Annotated[list[Annotated[int, Field(ge=0, le=366)]], Field(max_length=10)] | None = (
        None
    )
    enabled: bool | None = None
    snoozed_until: date | None = None
    notes: NoteText | None = None


class ReminderOut(ApiModel):
    id: str
    car_id: str | None
    document_id: str | None
    kind: str
    title: str
    every_miles: float | None
    every_months: int | None
    due_on: date | None
    due_odometer: float | None
    last_done_on: date | None
    last_done_odometer: float | None
    next_due_on: date | None
    next_due_odometer: float | None
    lead_days: list[int]
    enabled: bool
    snoozed_until: date | None
    notes: str | None
    created_at: UtcTimestamp
    updated_at: UtcTimestamp

    @classmethod
    def of(cls, row: Reminder) -> ReminderOut:
        return cls(
            id=row.id,
            car_id=row.car_id,
            document_id=row.document_id,
            kind=row.kind,
            title=row.title,
            every_miles=row.every_miles,
            every_months=row.every_months,
            due_on=row.due_on,
            due_odometer=row.due_odometer,
            last_done_on=row.last_done_on,
            last_done_odometer=row.last_done_odometer,
            next_due_on=row.next_due_on,
            next_due_odometer=row.next_due_odometer,
            lead_days=list(row.lead_days if row.lead_days is not None else [30, 7]),
            enabled=bool(row.enabled),
            snoozed_until=row.snoozed_until,
            notes=row.notes,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


# --- todo ------------------------------------------------------------------------------------


class TodoFields(ApiModel):
    car_id: IdRef | None = None
    title: Title200 | None = None
    kind: TodoKind | None = None
    notes: NoteText | None = None
    link: HttpLink | None = None
    cost_estimate: Money | None = None
    done: bool | None = None
    done_at: UtcTimestamp | None = None
    position: Annotated[int, Field(ge=-1_000_000_000, le=1_000_000_000)] | None = None


class TodoOut(ApiModel):
    id: str
    car_id: str | None
    title: str
    kind: str
    notes: str | None
    link: str | None
    cost_estimate: float | None
    done: bool
    done_at: UtcTimestamp | None
    position: int
    created_at: UtcTimestamp
    updated_at: UtcTimestamp

    @classmethod
    def of(cls, row: Todo) -> TodoOut:
        return cls(
            id=row.id,
            car_id=row.car_id,
            title=row.title,
            kind=row.kind,
            notes=row.notes,
            link=row.link,
            cost_estimate=from_cents(row.cost_estimate_cents),
            done=bool(row.done),
            done_at=row.done_at,
            position=row.position or 0,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


# --- recall ----------------------------------------------------------------------------------


class RecallFields(ApiModel):
    """The phone may only mark a recall seen, fixed or hidden."""

    seen_at: UtcTimestamp | None = None
    fixed_on: date | None = None
    hidden_at: UtcTimestamp | None = None


class RecallOut(ApiModel):
    id: str
    car_id: str
    campaign_id: str
    component: str | None
    summary: str
    consequence: str | None
    remedy: str | None
    reported_on: date | None
    seen_at: UtcTimestamp | None
    fixed_on: date | None
    hidden_at: UtcTimestamp | None
    created_at: UtcTimestamp
    updated_at: UtcTimestamp

    @classmethod
    def of(cls, row: Recall) -> RecallOut:
        return cls(
            id=row.id,
            car_id=row.car_id,
            campaign_id=row.campaign_id,
            component=row.component,
            summary=row.summary,
            consequence=row.consequence,
            remedy=row.remedy,
            reported_on=row.reported_on,
            seen_at=row.seen_at,
            fixed_on=row.fixed_on,
            hidden_at=row.hidden_at,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


# --- manualQuestion --------------------------------------------------------------------------


class ManualQuestionFields(ApiModel):
    """Nothing is editable: questions are created by asking and can only be deleted."""


class ManualSource(ApiModel):
    """A page and quote of the manual, or (with `url`) a web page an answer used."""

    page: int | None = None
    quote: str
    url: str | None = None
    title: str | None = None

    @model_serializer(mode="wrap")
    def _without_empty_web_fields(self, handler: Any) -> dict[str, Any]:
        # A manual quote stays {"page", "quote"}, as older phones and servers have it.
        data = handler(self)
        for key in ("url", "title"):
            if data.get(key) is None:
                data.pop(key, None)
        return data


class ManualQuestionOut(ApiModel):
    id: str
    car_id: str
    question: str
    answer: str
    model: str
    manual_document_id: str | None
    sources: list[ManualSource]
    # The car it was answered for (garage.specs.identity); null for questions from before 0.7.
    car_identity: str | None = None
    created_at: UtcTimestamp
    updated_at: UtcTimestamp

    @classmethod
    def of(cls, row: ManualQuestion) -> ManualQuestionOut:
        return cls(
            id=row.id,
            car_id=row.car_id,
            question=row.question,
            answer=row.answer,
            model=row.model,
            manual_document_id=row.manual_document_id,
            sources=[ManualSource.model_validate(s) for s in row.sources or []],
            car_identity=row.car_identity,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


class AskManual(ApiModel):
    question: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
    ]
    id: str | None = None
    # One tap of Retry after this id's answer failed: its own uuid, the same if that tap's request
    # is sent again. A new paid attempt runs only for an attempt that hasn't failed; the first
    # ask has none.
    attempt: Annotated[str, StringConstraints(max_length=64)] | None = None
    # The car as the phone asks about it (garage.specs.identity). A car that's different here, or
    # a saved answer for another one, gets 409 car_changed. Older phones send none.
    car_identity: Annotated[str, StringConstraints(max_length=400)] | None = None

    @field_validator("id")
    @classmethod
    def _uuid(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            return str(uuid.UUID(value))
        except ValueError:
            raise ValueError("must be a UUID") from None


# --- Reads that aren't records ---------------------------------------------------------------


class VinOut(ApiModel):
    vin: str
    year: int | None
    make: str | None
    model: str | None
    trim: str | None
    fuel_type: FuelType | None
    body_class: str | None
    engine: str | None = None


class ReminderDue(ApiModel):
    reminder_id: str
    title: str
    next_due_on: date | None
    next_due_odometer: float | None
    days_left: int | None
    miles_left: float | None
    overdue: bool


class ExpiringDocument(ApiModel):
    document_id: str
    kind: str
    expires_on: date
    days_left: int


class MpgOut(ApiModel):
    last: float | None
    average: float | None


class CarStatus(ApiModel):
    car_id: str
    name: str
    odometer_estimate: float | None
    next_reminders: list[ReminderDue]
    expiring_documents: list[ExpiringDocument]
    unseen_recalls: int
    open_todos: int
    mpg: MpgOut | None
    cost_per_mile: float | None


class GarageStatus(ApiModel):
    cars: list[CarStatus]


class RecallCheckOut(ApiModel):
    checked: bool
    found: int
    new: int
    recalls: list[RecallOut]
