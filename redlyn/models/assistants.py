"""Who may do what for this person: their AI choice, named assistants, and live status state.

- AiChoice: one row per person who has answered Settings → AI. No row means they haven't, and
  nothing is sent to any AI. Their own key is stored encrypted and never handed back.
- Assistant: a named assistant's key (only its hash is stored), with its status sharing and
  optional opt-in precise location toggle.
- DrivePresence: "a drive is going right now", for status sharing. One row per person at most,
  deleted when the drive ends or the sharing does. There is no history of it, by design.
- LiveLocation: current live location, kept only while at least one assistant has both active
  status sharing and precise_location enabled. One row per person at most, overwritten in place
  and deleted immediately when no longer wanted. Zero history, by design.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, Float, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from ..core.timestamps import utcnow
from .base import Base, IdMixin, OwnedMixin, UtcDateTime, enum_str, fk


class AiChoice(Base):
    __tablename__ = "ai_choices"

    user_id: Mapped[str] = mapped_column(
        String(36), fk("users.id", ondelete="CASCADE"), primary_key=True
    )
    # off|redlyn|own_key|on_device
    choice: Mapped[str] = mapped_column(enum_str(16), nullable=False)
    # Who the consent line in force named (claude|openai). If the server later moves to another
    # provider, this no longer matches and nothing is sent until the person says yes again.
    consented_provider: Mapped[str | None] = mapped_column(enum_str(8))
    consent_version: Mapped[str | None] = mapped_column(String(16))
    consented_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    key_provider: Mapped[str | None] = mapped_column(enum_str(8))  # claude|openai
    key_ciphertext: Mapped[str | None] = mapped_column(Text)
    key_added_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    # Up by one on every answer, the same answer again included, so a key still being checked can
    # tell they answered meanwhile. updated_at can't: it has whole seconds, and skips a no-op.
    revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=utcnow, onupdate=utcnow, nullable=False
    )


class Assistant(IdMixin, OwnedMixin, Base):
    __tablename__ = "assistants"
    __table_args__ = (Index("ix_assistants_user_id", "user_id"),)

    name: Mapped[str] = mapped_column(String(60), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    last_receipt_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    # Off until the person turns it on for this assistant; ends by itself at status_expires_at.
    status_sharing: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    status_paused: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    status_expires_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    # Opt-in per assistant: off by default, and only active while status_sharing is also live.
    precise_location: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )


class TrackingPause(Base):
    """When this person last paused tracking on a phone. One row per person, overwritten, with no
    place in it. Until a drive recorded after this, where the last drive ended says nothing about
    where they are now, so status reads `unknown`."""

    __tablename__ = "tracking_pauses"

    user_id: Mapped[str] = mapped_column(
        String(36), fk("users.id", ondelete="CASCADE"), primary_key=True
    )
    paused_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)


class DrivePresence(Base):
    __tablename__ = "drive_presence"

    user_id: Mapped[str] = mapped_column(
        String(36), fk("users.id", ondelete="CASCADE"), primary_key=True
    )
    seen_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow, nullable=False)


class LiveLocation(Base):
    """Current live location for opt-in assistants. Strictly one row per user (overwritten on
    update), deleted immediately when no assistant wants it or tracking pauses: zero history."""

    __tablename__ = "live_locations"

    user_id: Mapped[str] = mapped_column(
        String(36), fk("users.id", ondelete="CASCADE"), primary_key=True
    )
    lat: Mapped[float] = mapped_column(Float, nullable=False)
    lng: Mapped[float] = mapped_column(Float, nullable=False)
    accuracy_m: Mapped[float | None] = mapped_column(Float)
    place_name: Mapped[str | None] = mapped_column(String(120))
    area: Mapped[str | None] = mapped_column(String(120))
    captured_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=utcnow, onupdate=utcnow, nullable=False
    )
