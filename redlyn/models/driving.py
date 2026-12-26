"""Drives and what's needed to sort them: trips, GPS points, places, work hours, sorting rules."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Float,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, OwnedMixin, SyncedRecord, UtcDateTime, enum_str, fk


class Place(SyncedRecord, Base):
    __tablename__ = "places"
    __table_args__ = (
        Index("ix_places_user_kind", "user_id", "kind"),
        Index("ix_places_user_seq", "user_id", "sync_seq"),
    )

    name: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[str] = mapped_column(enum_str(), nullable=False)  # home|work|client|store|other
    lat: Mapped[float] = mapped_column(Float, nullable=False)
    lon: Mapped[float] = mapped_column(Float, nullable=False)
    radius_m: Mapped[float] = mapped_column(Float, default=150.0, nullable=False)
    address: Mapped[str | None] = mapped_column(String(300))
    notes: Mapped[str | None] = mapped_column(Text)


class WorkSchedule(SyncedRecord, Base):
    """Work hours. A home<->work drive inside the window (plus grace) on a work day is Commute."""

    __tablename__ = "work_schedules"
    __table_args__ = (Index("ix_work_schedules_user_seq", "user_id", "sync_seq"),)

    label: Mapped[str | None] = mapped_column(String(80))  # e.g. "Harbor Shop"
    # The work place; null means any place of kind "work".
    place_id: Mapped[str | None] = mapped_column(String(36), fk("places.id", ondelete="SET NULL"))
    # Bit 0 = Monday ... bit 6 = Sunday. Mon-Fri = 31.
    weekday_mask: Mapped[int] = mapped_column(Integer, nullable=False)
    start_time: Mapped[str] = mapped_column(String(5), nullable=False)  # local "HH:MM"
    end_time: Mapped[str] = mapped_column(String(5), nullable=False)  # local "HH:MM"
    # IANA, e.g. America/Los_Angeles
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    grace_minutes: Mapped[int] = mapped_column(Integer, default=45, nullable=False)


class Trip(SyncedRecord, Base):
    __tablename__ = "trips"
    __table_args__ = (
        Index("ix_trips_user_started", "user_id", "started_at"),
        Index("ix_trips_user_status", "user_id", "status"),
        Index("ix_trips_user_car_started", "user_id", "car_id", "started_at"),
        Index("ix_trips_user_seq", "user_id", "sync_seq"),
    )

    # null = "Unknown car"
    car_id: Mapped[str | None] = mapped_column(String(36), fk("cars.id", ondelete="SET NULL"))
    # the phone that recorded it
    device_id: Mapped[str | None] = mapped_column(String(36), fk("devices.id", ondelete="SET NULL"))
    started_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    ended_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)

    start_place_id: Mapped[str | None] = mapped_column(
        String(36), fk("places.id", ondelete="SET NULL")
    )
    start_address: Mapped[str | None] = mapped_column(String(300))
    start_lat: Mapped[float | None] = mapped_column(Float)
    start_lon: Mapped[float | None] = mapped_column(Float)
    end_place_id: Mapped[str | None] = mapped_column(
        String(36), fk("places.id", ondelete="SET NULL")
    )
    end_address: Mapped[str | None] = mapped_column(String(300))
    end_lat: Mapped[float | None] = mapped_column(Float)
    end_lon: Mapped[float | None] = mapped_column(Float)

    miles: Mapped[float] = mapped_column(Float, nullable=False)  # full precision
    # gps|route|manual
    miles_source: Mapped[str] = mapped_column(enum_str(), default="gps", nullable=False)
    # Where the GPS was missing and a map route stands in (trips/gaps.py). `miles` includes them.
    estimated_gaps: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON(none_as_null=True))

    # business|commute|personal; null = unsorted
    tag: Mapped[str | None] = mapped_column(enum_str())
    tag_source: Mapped[str | None] = mapped_column(enum_str(8))  # rule|ai|user|calendar|default
    tag_reason: Mapped[str | None] = mapped_column(Text)  # "matches weekday Home -> Work"
    confidence: Mapped[float | None] = mapped_column(Float)  # 0..1
    # The tag Claude guessed, kept even when it was under the user's "ask below" bar (then `tag`
    # is null): changing the bar re-judges it without paying for another call. Server-only.
    ai_guess: Mapped[str | None] = mapped_column(enum_str())
    # Kept in step with tag: "sorted" when tagged, else "needs_answer". Indexed for the ask list.
    status: Mapped[str] = mapped_column(enum_str(), default="needs_answer", nullable=False)

    purpose: Mapped[str | None] = mapped_column(String(300))  # business purpose for the IRS log
    notes: Mapped[str | None] = mapped_column(Text)
    manual: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    start_trigger: Mapped[str | None] = mapped_column(enum_str())  # motion|car_audio|visit|manual
    # Set on the second half when a trip is split, so a split can be traced (and undone).
    parent_trip_id: Mapped[str | None] = mapped_column(
        String(36), fk("trips.id", ondelete="SET NULL")
    )


class TripPoint(OwnedMixin, Base):
    """One GPS fix. Append-only and high-volume, so an integer key instead of a UUID."""

    __tablename__ = "trip_points"
    __table_args__ = (
        UniqueConstraint("trip_id", "ts"),  # re-pushed points are ignored
        Index("ix_trip_points_user_id", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trip_id: Mapped[str] = mapped_column(
        String(36), fk("trips.id", ondelete="CASCADE"), nullable=False
    )
    ts: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    lat: Mapped[float] = mapped_column(Float, nullable=False)
    lon: Mapped[float] = mapped_column(Float, nullable=False)
    speed: Mapped[float | None] = mapped_column(Float)  # m/s
    accuracy: Mapped[float | None] = mapped_column(Float)  # horizontal, meters
    course: Mapped[float | None] = mapped_column(Float)  # degrees from north
    altitude: Mapped[float | None] = mapped_column(Float)  # meters


class SortingRule(SyncedRecord, Base):
    """A learned (or user-made) routine that tags drives without asking.

    kind "route": a drive from start_place to end_place (either way if both_directions).
    kind "place": any drive that starts or ends at place_id (e.g. a client is always Business).
    kind "commute_stop": a known stop at place_id on a home<->work drive, in both directions.
    kind "business_trip": every drive that starts from starts_at until ends_at (null = until it's
    turned off) is Business, with `purpose`. No places; tag "business"; source "user".
    Learned rules remember the leg that taught them in start_place -> end_place. The whole drive
    is Commute (sorting/engine.py); tag isn't read, and older rules say "personal".
    Optional weekday_mask and local minute window narrow it down.
    """

    __tablename__ = "sorting_rules"
    __table_args__ = (
        Index("ix_sorting_rules_user_route", "user_id", "start_place_id", "end_place_id"),
        Index("ix_sorting_rules_user_seq", "user_id", "sync_seq"),
    )

    # route|place|commute_stop|business_trip
    kind: Mapped[str] = mapped_column(enum_str(), nullable=False)
    start_place_id: Mapped[str | None] = mapped_column(
        String(36), fk("places.id", ondelete="CASCADE")
    )
    end_place_id: Mapped[str | None] = mapped_column(
        String(36), fk("places.id", ondelete="CASCADE")
    )
    place_id: Mapped[str | None] = mapped_column(String(36), fk("places.id", ondelete="CASCADE"))
    both_directions: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    weekday_mask: Mapped[int | None] = mapped_column(Integer)  # same bits as WorkSchedule
    start_minute: Mapped[int | None] = mapped_column(Integer)  # local minutes after midnight
    end_minute: Mapped[int | None] = mapped_column(Integer)
    tag: Mapped[str] = mapped_column(enum_str(), nullable=False)
    source: Mapped[str] = mapped_column(enum_str(8), nullable=False)  # learned|user
    times_seen: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_seen_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    # business_trip only (migration 0023)
    starts_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    ends_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    purpose: Mapped[str | None] = mapped_column(String(300))


class SortingBatch(OwnedMixin, Base):
    """One tap of "Sort the old ones" (POST /api/sorting/backlog/apply), kept so one Undo can
    put every drive it sorted back. Server-only: never synced. `entries` holds, per drive, the
    tag fields it wrote; Undo clears a drive only while it still holds exactly those."""

    __tablename__ = "sorting_batches"
    __table_args__ = (Index("ix_sorting_batches_user_created", "user_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    undone_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    # [{"id": trip id, "tag": ..., "tagSource": ..., "tagReason": ..., "confidence": ...}]
    entries: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    counts: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
