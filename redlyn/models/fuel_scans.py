"""Scanning a stack of gas receipts: server-only bookkeeping until the stack is saved.

A batch is one stack; each photo in it is an item. An item's photo is a `receipt` document from
the moment it arrives (so nothing is lost if the phone goes away); what AI read stays on the item
until the user saves the stack, which turns items into ordinary synced `fuelFillup` records.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, IdMixin, OwnedMixin, TimestampMixin, UtcDateTime, enum_str, fk


class FuelScanBatch(IdMixin, OwnedMixin, TimestampMixin, Base):
    __tablename__ = "fuel_scan_batches"
    __table_args__ = (Index("ix_fuel_scan_batches_user_created", "user_id", "created_at"),)

    car_id: Mapped[str | None] = mapped_column(String(36), fk("cars.id", ondelete="SET NULL"))
    # open|saved|discarded
    status: Mapped[str] = mapped_column(enum_str(), default="open", nullable=False)
    item_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # The AI budget for this stack, in millionths of a dollar: worst cases set aside before each
    # read, settled to what the provider reported once it answered.
    ai_cap_micros: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ai_reserved_micros: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ai_spent_micros: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ai_reads: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ai_stop_reason: Mapped[str | None] = mapped_column(String(32))
    # When a read last set money aside: which month the stack's AI reservation counts against.
    # Not updated_at, which only says the stack is in use (opening it restarts its 30 days).
    ai_read_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    # When the push saying it's about to be thrown away went out. Touching the stack clears it,
    # so each stretch left alone gets one push.
    warned_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class FuelScanItem(OwnedMixin, TimestampMixin, Base):
    __tablename__ = "fuel_scan_items"
    __table_args__ = (Index("ix_fuel_scan_items_user_batch", "user_id", "batch_id", "position"),)

    # The phone makes the id, so a retried upload finds the item instead of reading it again.
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    batch_id: Mapped[str] = mapped_column(
        String(36), fk("fuel_scan_batches.id", ondelete="CASCADE"), nullable=False
    )
    document_id: Mapped[str | None] = mapped_column(
        String(36), fk("documents.id", ondelete="SET NULL")
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)  # the order it was captured
    source: Mapped[str] = mapped_column(enum_str(), nullable=False)  # camera|library
    taken_at: Mapped[datetime | None] = mapped_column(UtcDateTime)  # a photo's EXIF time
    # reading|read|unread|failed|saved|skipped
    status: Mapped[str] = mapped_column(enum_str(), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(32))
    reading: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    note: Mapped[str | None] = mapped_column(Text)
    read_started_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    reserved_micros: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    spent_micros: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    fillup_id: Mapped[str | None] = mapped_column(
        String(36), fk("fuel_fillups.id", ondelete="SET NULL")
    )
