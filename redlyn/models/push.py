"""Device-bound Live Activities and durable, once-claimed APNs deliveries."""

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, IdMixin, OwnedMixin, UtcDateTime, fk


class LiveActivity(IdMixin, OwnedMixin, Base):
    __tablename__ = "live_activities"
    __table_args__ = (
        UniqueConstraint("user_id", "device_id", "trip_id"),
        UniqueConstraint("user_id", "device_id", "activity_id"),
    )

    device_id: Mapped[str] = mapped_column(String(36), fk("devices.id", ondelete="CASCADE"))
    # The phone reports starts before a completed trip exists; deliberately no trip FK.
    trip_id: Mapped[str] = mapped_column(String(36))
    activity_id: Mapped[str | None] = mapped_column(String(200))
    update_token: Mapped[str | None] = mapped_column(String(512))
    environment: Mapped[str] = mapped_column(String(16))
    last_timestamp: Mapped[int] = mapped_column(Integer, default=0)
    last_content_key: Mapped[str | None] = mapped_column(String(64))
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class PushMessage(IdMixin, OwnedMixin, Base):
    __tablename__ = "push_messages"
    __table_args__ = (
        UniqueConstraint("activity_id", "event", "dedupe_key"),
        Index("ix_push_messages_user_status_due", "user_id", "status", "due_at"),
    )

    activity_id: Mapped[str] = mapped_column(
        String(36), fk("live_activities.id", ondelete="CASCADE")
    )
    event: Mapped[str] = mapped_column(String(8))
    dedupe_key: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    due_at: Mapped[datetime] = mapped_column(UtcDateTime)
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime)
    # A committed "sending" claim is never replayed after a crash: APNs may have accepted it.
    status: Mapped[str] = mapped_column(String(16), default="pending")
