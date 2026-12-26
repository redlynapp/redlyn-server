"""One attempt per linked car per local day, only reading a car already online."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from ..core.config import Settings
from ..core.errors import ApiError
from ..jobs.base import Account, Context, Job
from ..models import TeslaAccount
from .client import Tesla
from .reads import read_vehicle
from .security import account_lock
from .vehicles import account_for, linked, match


def due(now: datetime, account: Account | None) -> str | None:
    assert account is not None
    local = now.astimezone(account.zone)
    return local.date().isoformat() if local.hour >= 18 else None


def eligible(db: Session, settings: Settings, account: Account | None, now: datetime) -> bool:
    assert account is not None
    return settings.tesla_enabled and bool(
        db.scalar(
            select(
                exists().where(
                    TeslaAccount.user_id == account.user.id,
                    TeslaAccount.refresh_token.is_not(None),
                )
            )
        )
    )


def run(ctx: Context) -> str:
    assert ctx.account is not None
    user_id = ctx.user.id
    with account_lock(user_id):
        # Recheck after claiming the job: disconnect or disabling may have happened meanwhile.
        account = account_for(ctx.db, user_id)
        ctx.db.refresh(ctx.user)
        if (
            not ctx.settings.tesla_enabled
            or not account
            or not account.refresh_token
            or ctx.user.disabled_at
        ):
            return "Tesla is disconnected or disabled."
        tesla = Tesla(ctx.db, ctx.http, ctx.settings, account, ctx.now)
        today = ctx.now.astimezone(ctx.account.zone).date()
        saved = skipped = failed = 0
        for vehicle in linked(ctx.db, user_id):
            match(ctx.db, vehicle)
            if vehicle.car_id is None or vehicle.attempted_on == today:
                skipped += 1
                continue
            # Commit before I/O. A crash, retry, or a manual run cannot poll the car twice today.
            vehicle.attempted_on = today
            vehicle.last_error = None
            ctx.db.commit()
            try:
                # Never wakes the car: the summary first, vehicle_data only if it's online.
                read = read_vehicle(ctx.db, tesla, vehicle, ctx.account.zone)
            except ApiError as exc:
                vehicle.last_error = exc.message
                account.last_error = exc.message
                ctx.db.commit()
                failed += 1
                if exc.code in STOP_CODES:
                    break
                continue
            if read.reading is None:
                skipped += 1  # asleep, offline, fell asleep mid-read, or unlinked meanwhile
            else:
                saved += 1
        return f"Saved {saved} Tesla reading(s); skipped {skipped}; failed {failed}."


# Problems that stop every further call for this user today (or until they reconnect).
STOP_CODES = (
    "tesla_rate_limited",
    "tesla_budget_exceeded",
    "tesla_reconnect_required",
    "tesla_scopes_required",
)


JOB = Job(
    "tesla_odometer",
    per_user=True,
    due=due,
    eligible=eligible,
    run=run,
    description="Reads online Teslas once daily from 18:00 local, without waking them.",
)
