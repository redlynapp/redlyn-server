"""Tesla credentials, vehicle links, dated readings and the durable call budget."""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import Date, Float, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, IdMixin, OwnedMixin, SyncedRecord, UtcDateTime, fk


class TeslaAccount(Base):
    __tablename__ = "tesla_accounts"

    user_id: Mapped[str] = mapped_column(
        String(36), fk("users.id", ondelete="CASCADE"), primary_key=True
    )
    # Fernet ciphertext, including the PKCE verifier; never plaintext credentials.
    access_token: Mapped[str | None] = mapped_column(Text)
    refresh_token: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    connected_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    state_hash: Mapped[str | None] = mapped_column(String(64))
    verifier: Mapped[str | None] = mapped_column(Text)
    state_expires_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    device_id: Mapped[str | None] = mapped_column(String(36))
    # After Tesla's redirect: the sign-in code (Fernet ciphertext) waits here until the device
    # that started the link confirms with its own token and the one-time handoff value the
    # redirect gave the app (oauth.finish). Same 10-minute expiry as the state.
    handoff_hash: Mapped[str | None] = mapped_column(String(64))
    auth_code: Mapped[str | None] = mapped_column(Text)
    retry_after: Mapped[datetime | None] = mapped_column(UtcDateTime)
    last_error: Mapped[str | None] = mapped_column(String(300))


class TeslaVehicle(IdMixin, OwnedMixin, Base):
    __tablename__ = "tesla_vehicles"
    __table_args__ = (UniqueConstraint("user_id", "vin"),)

    vin: Mapped[str] = mapped_column(String(17), nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    car_id: Mapped[str | None] = mapped_column(String(36), fk("cars.id", ondelete="SET NULL"))
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    checked_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    attempted_on: Mapped[date | None] = mapped_column(Date)
    last_error: Mapped[str | None] = mapped_column(String(300))


class TeslaReading(SyncedRecord, Base):
    """History survives disconnect; shared with garage, reports, sync and export."""

    __tablename__ = "tesla_readings"
    __table_args__ = (
        UniqueConstraint("user_id", "car_id", "read_on"),
        Index("ix_tesla_readings_user_seq", "user_id", "sync_seq"),
    )

    car_id: Mapped[str] = mapped_column(String(36), fk("cars.id", ondelete="CASCADE"))
    read_on: Mapped[date] = mapped_column(Date, nullable=False)
    read_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    odometer: Mapped[float] = mapped_column(Float, nullable=False)
    battery_level: Mapped[int | None] = mapped_column(Integer)
    charging_state: Mapped[str | None] = mapped_column(String(32))


class TeslaCall(OwnedMixin, Base):
    __tablename__ = "tesla_calls"
    __table_args__ = (Index("ix_tesla_calls_user_created", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    endpoint: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    status_code: Mapped[int | None] = mapped_column(Integer)
    # Conservative reservation: also counts failures/timeouts, never an invoice estimate.
    cost_microusd: Mapped[int] = mapped_column(Integer, nullable=False)
