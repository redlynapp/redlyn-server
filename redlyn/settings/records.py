"""The `settings` and `irsRate` sync record types (docs/API.md, Record types)."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.orm import Session

from ..auth.schemas import normalize_email
from ..core import syncing
from ..core.syncing import PushChange, PushResult
from ..core.timestamps import format_utc
from ..driving import pushing
from ..driving.pushing import FieldsModel, get_own, invalid, not_found, parse_fields
from ..driving.units import check_timezone
from ..models import AppSettings, IrsRate, User
from . import rates

MAX_PREFS_BYTES = 16 * 1024


# --- settings ---------------------------------------------------------------------------------


class SettingsFields(FieldsModel):
    timezone: str = None  # type: ignore[assignment]
    daily_email_enabled: bool = None  # type: ignore[assignment]
    daily_email_address: str | None = Field(None, max_length=254)
    daily_email_hour: int = Field(None, ge=0, le=23)
    notify_drive_asks: bool = None  # type: ignore[assignment]
    notify_reminders: bool = None  # type: ignore[assignment]
    notify_recalls: bool = None  # type: ignore[assignment]
    notify_month_close: bool = None  # type: ignore[assignment]
    # Not sent (an older app doesn't know it) leaves it as it is; null is refused.
    auto_recall_checks: bool = None  # type: ignore[assignment]
    ask_below_confidence: float = Field(None, ge=0, le=1)
    # Not sent (an older phone doesn't know it) leaves it as it is; null is refused.
    ask_about_drives: Literal["unsure", "business", "never"] = None  # type: ignore[assignment]
    prefs: dict[str, Any] = None  # type: ignore[assignment]

    @field_validator("timezone")
    @classmethod
    def _zone(cls, value: str) -> str:
        return check_timezone(value)

    @field_validator("daily_email_address")
    @classmethod
    def _email(cls, value: str | None) -> str | None:
        # The same rule as sign-up: a bad address is rejected with invalid_email.
        return None if value is None else normalize_email(value)

    @field_validator("prefs")
    @classmethod
    def _small(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(json.dumps(value, separators=(",", ":"))) > MAX_PREFS_BYTES:
            raise ValueError("keep preferences under 16 KB")
        return value


def settings_to_json(row: AppSettings) -> dict[str, Any]:
    return {
        "id": row.user_id,
        "timezone": row.timezone,
        "dailyEmailEnabled": row.daily_email_enabled,
        "dailyEmailAddress": row.daily_email_address,
        "dailyEmailHour": row.daily_email_hour,
        "notifyDriveAsks": row.notify_drive_asks,
        "notifyReminders": row.notify_reminders,
        "notifyRecalls": row.notify_recalls,
        "notifyMonthClose": row.notify_month_close,
        "autoRecallChecks": row.auto_recall_checks,
        "askBelowConfidence": row.ask_below_confidence,
        "askAboutDrives": row.ask_about_drives or "unsure",
        "prefs": row.prefs or {},
        # Read-only: the daily email only goes to a confirmed address (the account's own email,
        # or one confirmed by the link Redlyn sends it).
        "dailyEmailConfirmed": bool(row.daily_email_address)
        and row.daily_email_address == row.daily_email_confirmed,
        "createdAt": format_utc(row.created_at),
        "updatedAt": format_utc(row.updated_at),
    }


def user_settings(db: Session, user: User) -> AppSettings:
    """The user's settings row (made at signup; made here if it's somehow missing)."""
    row = db.get(AppSettings, user.id)
    if row is None:
        row = AppSettings(user_id=user.id, field_clock={})
        db.add(row)
        db.flush()
    return row


def apply_settings_push(db: Session, user: User, change: PushChange) -> PushResult:
    if change.id != user.id:
        raise not_found("Settings use your account's id.")
    if change.deleted:
        raise invalid("deleted: settings can't be deleted.")
    row = user_settings(db, user)
    values = parse_fields(SettingsFields, change.fields).sent()
    before = row.daily_email_address
    applied = syncing.merge(db, row, values, change.updated_at)
    if {"timezone", "ask_below_confidence"} & set(applied):
        # Rule windows are local times and the bar decides what's asked: sort again.
        pushing.effects().rules_changed = True
    if "daily_email_address" in applied and row.daily_email_address != before:
        # Imported here, at call time: the emailer package imports reports, which import this.
        from ..emailer import confirm

        if confirm.address_changed(row, user, change.device_id):
            pushing.effects().email_to_confirm = True
    return PushResult.edited(row, applied)


# --- irsRate ----------------------------------------------------------------------------------


def _three_decimals(value: float) -> float:
    if Decimal(str(value)).as_tuple().exponent < -3:  # type: ignore[operator]
        raise ValueError("use at most 3 decimals, e.g. 0.725")
    return value


# Dollars per mile, like 0.725.
Rate = Annotated[float, AfterValidator(_three_decimals)]


def _mills(dollars: float) -> int:
    return round(Decimal(str(dollars)) * 1000)


class RatePeriodIn(BaseModel):
    """One period of an irsRate: `{"from": "2026-07-01", "to": "2026-12-31",
    "businessRate": 0.76}`, dates inclusive."""

    model_config = ConfigDict(extra="ignore", allow_inf_nan=False)

    start: date = Field(alias="from")
    end: date = Field(alias="to")
    business_rate: Rate = Field(alias="businessRate", gt=0, le=10)


class IrsRateFields(FieldsModel):
    tax_year: int = Field(None, ge=1990, le=2200)
    business_rate: Rate = Field(None, gt=0, le=10)
    # Null is the same as not sent: an older app's edit still waiting on the phone when it's updated
    # goes up as its businessRate with no periods.
    periods: list[RatePeriodIn] | None = Field(None, min_length=1, max_length=rates.MAX_PERIODS)
    notes: str | None = Field(None, max_length=2000)


def irs_rate_to_json(row: IrsRate) -> dict[str, Any]:
    return {
        "id": row.id,
        "taxYear": row.tax_year,
        # The first period's rate: what apps that know one rate per year read and write.
        "businessRate": row.business_rate_mills / 1000,
        "periods": [
            {"from": start.isoformat(), "to": end.isoformat(), "businessRate": mills / 1000}
            for start, end, mills in rates.stored_periods(row)
        ],
        "notes": row.notes,
        "createdAt": format_utc(row.created_at),
        "updatedAt": format_utc(row.updated_at),
    }


def apply_irs_rate_push(db: Session, user: User, change: PushChange) -> PushResult:
    """A user's own rates for a tax year (docs/API.md, irsRate).

    `periods` set the year's rates. `businessRate` sent without them is one rate for the whole
    year: what an app that predates periods sends, so its edit still means what it meant. Both
    columns are always written together, so their per-field clocks agree.
    """
    row = get_own(db, IrsRate, user.id, change.id)
    if change.deleted:
        if row is None:
            raise not_found()
        pushing.soft_delete(db, row)
        return PushResult.deleted()
    values = parse_fields(IrsRateFields, change.fields).sent()
    created = row is None
    year = values.get("tax_year") if created else values.get("tax_year", row.tax_year)
    if year is None:
        raise invalid("taxYear: Field required")

    sent_periods = values.pop("periods", None)
    sent_rate = values.pop("business_rate", None)
    periods: list[tuple[date, date, int]] | None = None
    if sent_periods is not None:
        periods = [(p.start, p.end, _mills(p.business_rate)) for p in sent_periods]
    elif sent_rate is not None:
        periods = [(date(year, 1, 1), date(year, 12, 31), _mills(sent_rate))]
    elif created:
        raise invalid("businessRate: Field required")
    elif row is not None and year != row.tax_year:
        current = rates.stored_periods(row)
        if len(current) != 1:
            raise invalid("periods: Send the new taxYear's periods with it.")
        periods = [(date(year, 1, 1), date(year, 12, 31), current[0][2])]
    if periods is not None:
        problem = rates.check_year_periods(year, periods)
        if problem:
            raise invalid(f"periods: {problem}")
        periods.sort()
        values["periods"] = [
            {"from": start.isoformat(), "to": end.isoformat(), "mills": mills}
            for start, end, mills in periods
        ]
        values["business_rate_mills"] = periods[0][2]

    if row is None:
        row = IrsRate(id=change.id, user_id=user.id, field_clock={})
        db.add(row)
    applied = syncing.merge(db, row, values, change.updated_at)
    # Last writer wins per field: an edit older than the record's periods may still move its
    # year. The record has to hold together afterwards, or the change is turned down.
    problem = rates.check_year_periods(row.tax_year, rates.stored_periods(row))
    if problem:
        raise invalid(f"periods: {problem}")
    return PushResult.created(row) if created else PushResult.edited(row, applied)
