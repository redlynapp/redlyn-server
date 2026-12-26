"""The garage: cars and everything kept about them."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    Float,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, SyncedRecord, UtcDateTime, enum_str, fk

# Money is stored as integers so sums are exact: *_cents for amounts, *_mills (1/1000 of a dollar)
# for per-gallon prices. The API sends dollars as JSON numbers.


class Car(SyncedRecord, Base):
    __tablename__ = "cars"
    __table_args__ = (Index("ix_cars_user_seq", "user_id", "sync_seq"),)

    name: Mapped[str] = mapped_column(String(80), nullable=False)
    year: Mapped[int | None] = mapped_column(Integer)
    make: Mapped[str | None] = mapped_column(String(60))
    model: Mapped[str | None] = mapped_column(String(60))
    trim: Mapped[str | None] = mapped_column(String(60))
    vin: Mapped[str | None] = mapped_column(String(17))
    plate: Mapped[str | None] = mapped_column(String(16))
    plate_state: Mapped[str | None] = mapped_column(String(8))
    # gas|diesel|hybrid|plugin_hybrid|electric
    fuel_type: Mapped[str | None] = mapped_column(enum_str())
    # No foreign key: documents.car_id already points here, and SQLite can't add the second
    # half of a cycle later. The API checks the id belongs to the same user.
    photo_document_id: Mapped[str | None] = mapped_column(String(36))
    # The Bluetooth/CarPlay routes this car is detected by:
    # [{"portType": "carAudio", "portName": "My Car", "portUid": "..."}]
    detection_names: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, default=list, nullable=False
    )
    odometer_baseline: Mapped[float | None] = mapped_column(Float)  # miles
    odometer_baseline_on: Mapped[date | None] = mapped_column(Date)
    # Schedule C line 43: when the car was placed in service for business.
    placed_in_service_on: Mapped[date | None] = mapped_column(Date)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    sold_on: Mapped[date | None] = mapped_column(Date)  # hides it from pickers, keeps history
    notes: Mapped[str | None] = mapped_column(Text)
    # Quick specs (oil, wipers, fluids, tires...) as garage/specs.py shapes them. `specs` is the
    # person's (typed, checked, taken out), synced both ways; `specs_filled` is their AI's, for
    # the car as it was then, written only by the server. The screens show the two together.
    specs: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    specs_filled: Mapped[dict[str, Any] | None] = mapped_column(JSON)


class Document(SyncedRecord, Base):
    """An uploaded file (photo or PDF) and what it is. The bytes live under DATA_DIR/files."""

    __tablename__ = "documents"
    __table_args__ = (
        Index("ix_documents_user_car", "user_id", "car_id"),
        Index("ix_documents_user_expires", "user_id", "expires_on"),
        Index("ix_documents_user_seq", "user_id", "sync_seq"),
    )

    car_id: Mapped[str | None] = mapped_column(String(36), fk("cars.id", ondelete="SET NULL"))
    # registration|insurance|smog|receipt|manual|photo|odometer|other
    kind: Mapped[str] = mapped_column(enum_str(), nullable=False)
    title: Mapped[str | None] = mapped_column(String(200))
    file_path: Mapped[str] = mapped_column(String(500), nullable=False)  # relative to files dir
    mime: Mapped[str] = mapped_column(String(100), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    issued_on: Mapped[date | None] = mapped_column(Date)
    expires_on: Mapped[date | None] = mapped_column(Date)
    notes: Mapped[str | None] = mapped_column(Text)
    # A manual's car as it was saved for: "2014|chevrolet|malibu" (garage.specs.model_identity).
    # Server-only; null for other kinds and for manuals saved before this column.
    car_model: Mapped[str | None] = mapped_column(String(200))


class Reminder(SyncedRecord, Base):
    """Due by miles and/or date: "oil every 5,000 mi or 6 months", or a document's expiry."""

    __tablename__ = "reminders"
    __table_args__ = (
        Index("ix_reminders_user_car", "user_id", "car_id"),
        Index("ix_reminders_user_next_due", "user_id", "next_due_on"),
        Index("ix_reminders_user_seq", "user_id", "sync_seq"),
    )

    car_id: Mapped[str | None] = mapped_column(String(36), fk("cars.id", ondelete="CASCADE"))
    document_id: Mapped[str | None] = mapped_column(
        String(36), fk("documents.id", ondelete="SET NULL")
    )
    # service|document|other
    kind: Mapped[str] = mapped_column(enum_str(), default="service", nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    every_miles: Mapped[float | None] = mapped_column(Float)
    every_months: Mapped[int | None] = mapped_column(Integer)
    due_on: Mapped[date | None] = mapped_column(Date)  # a fixed date, instead of a repeat
    # a fixed odometer, instead of a repeat
    due_odometer: Mapped[float | None] = mapped_column(Float)
    last_done_on: Mapped[date | None] = mapped_column(Date)
    last_done_odometer: Mapped[float | None] = mapped_column(Float)
    # Worked out by the server whenever the fields above change; whichever comes first is due.
    next_due_on: Mapped[date | None] = mapped_column(Date)
    next_due_odometer: Mapped[float | None] = mapped_column(Float)
    lead_days: Mapped[list[int]] = mapped_column(JSON, default=lambda: [30, 7], nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    snoozed_until: Mapped[date | None] = mapped_column(Date)
    last_notified_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    notes: Mapped[str | None] = mapped_column(Text)


class ServiceRecord(SyncedRecord, Base):
    __tablename__ = "service_records"
    __table_args__ = (
        Index("ix_service_records_user_car_date", "user_id", "car_id", "performed_on"),
        Index("ix_service_records_user_seq", "user_id", "sync_seq"),
    )

    car_id: Mapped[str] = mapped_column(
        String(36), fk("cars.id", ondelete="CASCADE"), nullable=False
    )
    performed_on: Mapped[date] = mapped_column(Date, nullable=False)
    odometer: Mapped[float | None] = mapped_column(Float)
    title: Mapped[str] = mapped_column(String(200), nullable=False)  # what was done
    category: Mapped[str | None] = mapped_column(String(32))  # oil|tires|brakes|... (free text)
    cost_cents: Mapped[int | None] = mapped_column(Integer)
    shop: Mapped[str | None] = mapped_column(String(120))
    notes: Mapped[str | None] = mapped_column(Text)
    receipt_document_id: Mapped[str | None] = mapped_column(
        String(36), fk("documents.id", ondelete="SET NULL")
    )
    # The reminder this service satisfies; saving it moves that reminder's "last done".
    reminder_id: Mapped[str | None] = mapped_column(
        String(36), fk("reminders.id", ondelete="SET NULL")
    )
    # How much went in, and what: 6 qt of 5W-30, 2 wiper blades. All optional.
    quantity: Mapped[float | None] = mapped_column(Float)
    unit: Mapped[str | None] = mapped_column(String(16))  # qt|gal|L|oz|mL|each (free text)
    product: Mapped[str | None] = mapped_column(String(120))


class FuelFillup(SyncedRecord, Base):
    __tablename__ = "fuel_fillups"
    __table_args__ = (
        Index("ix_fuel_fillups_user_car_filled", "user_id", "car_id", "filled_at"),
        Index("ix_fuel_fillups_user_seq", "user_id", "sync_seq"),
        # An assistant may post the same AtoB receipt twice; the second post is a no-op.
        UniqueConstraint("user_id", "source", "external_id"),
    )

    # null until someone says which car (AtoB receipts may not know)
    car_id: Mapped[str | None] = mapped_column(String(36), fk("cars.id", ondelete="SET NULL"))
    filled_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    gallons: Mapped[float | None] = mapped_column(Float)
    price_per_gallon_mills: Mapped[int | None] = mapped_column(Integer)  # 4599 = $4.599
    total_cents: Mapped[int | None] = mapped_column(Integer)
    odometer: Mapped[float | None] = mapped_column(Float)
    # MPG needs fulls
    is_full_tank: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    fuel_grade: Mapped[str | None] = mapped_column(String(16))
    station: Mapped[str | None] = mapped_column(String(120))
    station_address: Mapped[str | None] = mapped_column(String(300))
    lat: Mapped[float | None] = mapped_column(Float)
    lon: Mapped[float | None] = mapped_column(Float)
    source: Mapped[str] = mapped_column(enum_str(8), nullable=False)  # atob|photo|manual
    external_id: Mapped[str | None] = mapped_column(String(100))  # e.g. AtoB transaction id
    receipt_document_id: Mapped[str | None] = mapped_column(
        String(36), fk("documents.id", ondelete="SET NULL")
    )
    notes: Mapped[str | None] = mapped_column(Text)
    # The car's own numbers for the tank that ran out at this fill-up (written on the receipt,
    # or read off a dash photo): the MPG the dash showed and the trip meter's miles.
    dash_mpg: Mapped[float | None] = mapped_column(Float)
    trip_miles: Mapped[float | None] = mapped_column(Float)
    # Every photo kept for this fill-up (receipt scans, pump and dash photos), oldest first.
    document_ids: Mapped[list[str]] = mapped_column(
        JSON, default=list, server_default="[]", nullable=False
    )
    # When the date couldn't be read and the user kept "around ...": the days it falls between.
    # filled_at is then a stand-in inside the window.
    date_window_from: Mapped[date | None] = mapped_column(Date)
    date_window_to: Mapped[date | None] = mapped_column(Date)
    # The user says this tank's MPG is right, however far above the car's usual (fuel/stats.py).
    mpg_confirmed: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )


class Todo(SyncedRecord, Base):
    __tablename__ = "todos"
    __table_args__ = (
        Index("ix_todos_user_car", "user_id", "car_id"),
        Index("ix_todos_user_seq", "user_id", "sync_seq"),
    )

    car_id: Mapped[str | None] = mapped_column(String(36), fk("cars.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    # part|fix|upgrade|other
    kind: Mapped[str] = mapped_column(enum_str(), default="other", nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    link: Mapped[str | None] = mapped_column(String(500))  # e.g. where to buy the part
    cost_estimate_cents: Mapped[int | None] = mapped_column(Integer)
    done: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    done_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    position: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # list order


class Recall(SyncedRecord, Base):
    """A safety recall found for a car by the weekly NHTSA check."""

    __tablename__ = "recalls"
    __table_args__ = (
        UniqueConstraint("car_id", "campaign_id"),
        Index("ix_recalls_user_seq", "user_id", "sync_seq"),
    )

    car_id: Mapped[str] = mapped_column(
        String(36), fk("cars.id", ondelete="CASCADE"), nullable=False
    )
    campaign_id: Mapped[str] = mapped_column(String(32), nullable=False)  # NHTSA campaign number
    component: Mapped[str | None] = mapped_column(String(300))
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    consequence: Mapped[str | None] = mapped_column(Text)
    remedy: Mapped[str | None] = mapped_column(Text)
    reported_on: Mapped[date | None] = mapped_column(Date)
    # New only when unseen, unhidden and unfixed.
    seen_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    fixed_on: Mapped[date | None] = mapped_column(Date)
    hidden_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class MonthClose(SyncedRecord, Base):
    """Closing a month: odometer readings on the 1st and a snapshot of the month's totals."""

    __tablename__ = "month_closes"
    __table_args__ = (
        UniqueConstraint("user_id", "month"),
        Index("ix_month_closes_user_seq", "user_id", "sync_seq"),
    )

    month: Mapped[str] = mapped_column(String(7), nullable=False)  # "2026-10"
    closed_at: Mapped[datetime | None] = mapped_column(UtcDateTime)  # null = still open
    # {"business": 412.3, "commute": 220.0, "personal": 96.4, "unanswered": 0, "trips": 88}
    totals: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)


class MonthCloseOdometer(SyncedRecord, Base):
    __tablename__ = "month_close_odometers"
    __table_args__ = (
        UniqueConstraint("month_close_id", "car_id"),
        Index("ix_month_close_odometers_user_seq", "user_id", "sync_seq"),
    )

    month_close_id: Mapped[str] = mapped_column(
        String(36), fk("month_closes.id", ondelete="CASCADE"), nullable=False
    )
    car_id: Mapped[str] = mapped_column(
        String(36), fk("cars.id", ondelete="CASCADE"), nullable=False
    )
    odometer: Mapped[float] = mapped_column(Float, nullable=False)
    photo_document_id: Mapped[str | None] = mapped_column(
        String(36), fk("documents.id", ondelete="SET NULL")
    )
    # When the reading was taken. A month closed late is read days after its end; the reading
    # counts from then, not from the 1st (or later miles would be counted twice). Null: the
    # start of the 1st, as before.
    measured_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class ManualQuestion(SyncedRecord, Base):
    """An owner's-manual question and the answer Claude gave for that exact car."""

    __tablename__ = "manual_questions"
    __table_args__ = (
        Index("ix_manual_questions_user_car", "user_id", "car_id"),
        Index("ix_manual_questions_user_seq", "user_id", "sync_seq"),
    )

    car_id: Mapped[str] = mapped_column(
        String(36), fk("cars.id", ondelete="CASCADE"), nullable=False
    )
    question: Mapped[str] = mapped_column(Text, nullable=False)
    answer: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(String(64), nullable=False)
    # the uploaded manual it read, if any
    manual_document_id: Mapped[str | None] = mapped_column(
        String(36), fk("documents.id", ondelete="SET NULL")
    )
    sources: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list, nullable=False)
    # The car it was answered for (garage.specs.identity: year, make, model, trim, VIN, fuel), so a
    # replay or a phone never shows it as the answer for the car after a correction. Null for
    # questions asked before 0024 (unknown: shown as they were).
    car_identity: Mapped[str | None] = mapped_column(String(400))
