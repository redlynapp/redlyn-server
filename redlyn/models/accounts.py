"""People, their devices, what they've paid for, and their settings."""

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

from .base import (
    Base,
    IdMixin,
    OwnedMixin,
    SyncedRecord,
    SyncMixin,
    TimestampMixin,
    UtcDateTime,
    enum_str,
    fk,
)


class User(IdMixin, TimestampMixin, Base):
    __tablename__ = "users"

    email: Mapped[str] = mapped_column(String(254), unique=True, nullable=False)  # lowercased
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    disabled_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    # The last change number handed out for this user's rows (see core/syncing.py).
    sync_seq: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class Device(IdMixin, OwnedMixin, Base):
    """One signed-in phone (or other client). Its bearer token is stored only as a SHA-256 hash."""

    __tablename__ = "devices"
    __table_args__ = (Index("ix_devices_user_id", "user_id"),)

    name: Mapped[str] = mapped_column(String(100), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    last_seen_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    # APNs tokens are distinct from the bearer token used to sign in.
    apns_token: Mapped[str | None] = mapped_column(String(200))
    push_to_start_token: Mapped[str | None] = mapped_column(String(512))
    apns_environment: Mapped[str | None] = mapped_column(enum_str())


class Entitlement(IdMixin, OwnedMixin, TimestampMixin, Base):
    """One grant of paid features: a StoreKit subscription or an admin's grant.

    A user's access is the union of their active grants (not revoked, not expired).
    """

    __tablename__ = "entitlements"
    __table_args__ = (
        Index("ix_entitlements_user_id", "user_id"),
        UniqueConstraint("source", "original_transaction_id"),
    )

    cloud: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    ai: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    source: Mapped[str] = mapped_column(enum_str(), nullable=False)  # storekit | admin
    product_id: Mapped[str | None] = mapped_column(String(100))
    original_transaction_id: Mapped[str | None] = mapped_column(String(64))
    latest_transaction_id: Mapped[str | None] = mapped_column(String(64))
    environment: Mapped[str | None] = mapped_column(enum_str())  # sandbox | production
    expires_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    # The transaction Apple refunded and the end of the period it paid for: replaying that same
    # transaction (from the app, or a stale notification) never restores access.
    refunded_transaction_id: Mapped[str | None] = mapped_column(String(64))
    refunded_until: Mapped[datetime | None] = mapped_column(UtcDateTime)
    granted_by_user_id: Mapped[str | None] = mapped_column(
        String(36), fk("users.id", ondelete="SET NULL")
    )
    note: Mapped[str | None] = mapped_column(Text)


class AppSettings(TimestampMixin, SyncMixin, Base):
    """One row per user, keyed by the user's id. Created at signup."""

    __tablename__ = "app_settings"

    user_id: Mapped[str] = mapped_column(
        String(36), fk("users.id", ondelete="CASCADE"), primary_key=True
    )
    timezone: Mapped[str] = mapped_column(String(64), default="UTC", nullable=False)
    daily_email_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    daily_email_address: Mapped[str | None] = mapped_column(String(254))
    daily_email_hour: Mapped[int] = mapped_column(Integer, default=7, nullable=False)  # local
    notify_drive_asks: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    notify_reminders: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    notify_recalls: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    notify_month_close: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # The weekly NHTSA recall check (jobs recall_check). Off for a new account until the person
    # turns it on; migration 0021 left it on for accounts that existed before the switch did.
    # A check the person starts themselves doesn't look at it.
    auto_recall_checks: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # Sorting asks the user when its confidence is below this (0..1).
    ask_below_confidence: Mapped[float] = mapped_column(Float, default=0.8, nullable=False)
    # Which unsure drives are asked about (migration 0023): unsure (all, as before) | business
    # (only ones that look like business; the rest are Personal by default) | never.
    ask_about_drives: Mapped[str] = mapped_column(
        enum_str(), default="unsure", server_default="unsure", nullable=False
    )
    # Small future preferences that don't deserve a column (and a migration).
    prefs: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    # The daily email only goes to the account's own email or an address confirmed by a link
    # sent to it (emailer/confirm.py). Server-side only: never pushed by the phone.
    daily_email_confirmed: Mapped[str | None] = mapped_column(String(254))
    daily_email_confirm_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    daily_email_confirm_sent_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    # The address the pending link was sent to: it confirms that address only, and only while
    # it's still the one set.
    daily_email_confirm_for: Mapped[str | None] = mapped_column(String(254))
    # The device that set daily_email_address: signing that device out from another one drops
    # an address it set (a stolen token can't keep the summaries coming).
    daily_email_set_by: Mapped[str | None] = mapped_column(String(36))


def _whole_year_periods(context: Any) -> list[dict[str, Any]]:
    """A row made without periods has its rate for the whole tax year."""
    params = context.get_current_parameters()
    year, mills = params["tax_year"], params["business_rate_mills"]
    return [{"from": f"{year:04d}-01-01", "to": f"{year:04d}-12-31", "mills": mills}]


class IrsRate(SyncedRecord, Base):
    """The user's own IRS standard mileage rates for one tax year, in periods (the IRS changed
    the 2026 rate on July 1). Without one, a year uses Redlyn's built-in IRS rates
    (settings/irs_defaults.py); see settings/rates.py for which rate a day gets."""

    __tablename__ = "irs_rates"
    __table_args__ = (
        Index("ix_irs_rates_user_year", "user_id", "tax_year"),
        Index("ix_irs_rates_user_seq", "user_id", "sync_seq"),
    )

    tax_year: Mapped[int] = mapped_column(Integer, nullable=False)
    # Thousandths of a dollar per mile: 700 = $0.70/mi. Integers keep money exact.
    # The first period's rate, kept for apps that only know one rate per year.
    business_rate_mills: Mapped[int] = mapped_column(Integer, nullable=False)
    # [{"from": "2026-01-01", "to": "2026-06-30", "mills": 725}, ...]: oldest first, covering
    # January 1 to December 31 with no gaps or overlaps.
    periods: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=_whole_year_periods
    )
    notes: Mapped[str | None] = mapped_column(Text)
