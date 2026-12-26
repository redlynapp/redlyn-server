"""Durable UTC-day call reservations, including failed attempts. No automatic HTTP retries."""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..core.config import Settings
from ..core.db import lock_for_write
from ..core.errors import ApiError
from ..core.timestamps import to_utc
from ..models import TeslaAccount, TeslaCall

# https://developer.tesla.com/ (Data: 500 requests/$1), checked 2026-10-28.
# Conservatively reserve that price for EVERY Fleet GET, even account summaries and failures.
# Auth is free: https://developer.tesla.com/docs/fleet-api/authentication/third-party-tokens
DATA_MICROUSD = 2000


def usage(db: Session, user_id: str, now: datetime) -> tuple[int, int]:
    start = to_utc(now).replace(hour=0, minute=0, second=0, microsecond=0)
    count, cost = db.execute(
        select(func.count(TeslaCall.id), func.coalesce(func.sum(TeslaCall.cost_microusd), 0)).where(
            TeslaCall.user_id == user_id,
            TeslaCall.created_at >= start,
            TeslaCall.created_at < start + timedelta(days=1),
        )
    ).one()
    return count, cost


def reserve(
    db: Session, settings: Settings, account: TeslaAccount, endpoint: str, now: datetime
) -> TeslaCall:
    lock_for_write(db)
    if account.retry_after and now < account.retry_after:
        db.rollback()
        raise limited(account.retry_after, now)
    calls, cost = usage(db, account.user_id, now)
    price = 0 if endpoint == "token" else DATA_MICROUSD
    if (
        calls >= settings.tesla_daily_call_limit
        or cost + price > settings.tesla_daily_budget_cents * 10000
    ):
        db.rollback()
        raise exceeded()
    # https://developer.tesla.com/docs/fleet-api/billing-and-limits: realtime is 60/min/device.
    # A stricter 30/min/account includes token and summary requests and survives restarts.
    recent = db.scalar(
        select(func.count())
        .select_from(TeslaCall)
        .where(
            TeslaCall.user_id == account.user_id,
            TeslaCall.created_at > now - timedelta(minutes=1),
        )
    )
    if recent >= 30:
        db.rollback()
        raise limited(now + timedelta(minutes=1), now)
    call = TeslaCall(
        user_id=account.user_id, endpoint=endpoint, created_at=now, cost_microusd=price
    )
    db.add(call)
    db.commit()  # reserve before sending; a crash cannot erase a billable attempt
    return call


def room(db: Session, settings: Settings, user_id: str, now: datetime) -> int:
    """How many more Fleet GETs today's call limit and budget leave for this user. A read takes
    two (the summary, then vehicle_data); checking first means a read is never cut off halfway,
    after the summary was already paid for."""
    calls, cost = usage(db, user_id, now)
    by_calls = settings.tesla_daily_call_limit - calls
    by_cost = (settings.tesla_daily_budget_cents * 10000 - cost) // DATA_MICROUSD
    return max(0, min(by_calls, by_cost))


def exceeded() -> ApiError:
    return ApiError(
        429,
        "tesla_budget_exceeded",
        "Today's Tesla limit is used up. Redlyn reads your car again tomorrow.",
    )


def limited(until: datetime, now: datetime) -> ApiError:
    seconds = max(1, math.ceil((until - now).total_seconds()))
    return ApiError(
        429,
        "tesla_rate_limited",
        "Tesla asked us to wait. Try again later.",
        headers={"Retry-After": str(seconds)},
    )


def retry_at(header: str | None, now: datetime) -> datetime:
    try:
        seconds = int(header)
        return now + timedelta(seconds=max(60, seconds))
    except (ValueError, TypeError, OverflowError):
        try:
            return max(now + timedelta(minutes=1), to_utc(parsedate_to_datetime(header)))
        except (ValueError, TypeError, AttributeError, OverflowError):
            return now + timedelta(minutes=15)
