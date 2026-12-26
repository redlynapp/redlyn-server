"""The scheduled jobs (docs/API.md, "Jobs and notifications").

| Job            | When                                              | Run key      |
| -------------- | ------------------------------------------------- | ------------ |
| tesla_odometer | daily, from 18:00 local                           | "2026-10-28" |
| month_close    | the 1st, from 00:05 in the user's time zone       | "2026-10"    |
| reminders      | daily, from 00:15 local                           | "2026-10-28" |
| recall_check   | weekly, from Monday 06:00 UTC                     | "2026-W44"   |
| daily_email    | daily at dailyEmailHour local, for up to 6 hours  | "2026-10-28" |
| scan_warning   | daily, 09:00 to 20:00 local, if a stack needs it  | "2026-10-28" |
| cleanup        | daily, from 04:00 UTC, once for the whole server  | "2026-10-28" |

Booked, not on the clock (BOOKED_JOBS, runner.run_booked):

| Job               | When                                          | Run key       |
| ----------------- | --------------------------------------------- | ------------- |
| tesla_after_drive | 90 s after a finished drive in a linked Tesla | the trip's id |

A run that's due but missed (the server was down) happens as soon as the server is back,
within its period: a daily email is skipped after its 6-hour window rather than arriving at
night, a missed month close still opens later in the month. They run in this order, so the
email sees fresh due dates and an opened month close.
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

from sqlalchemy import delete, exists, or_, select
from sqlalchemy.orm import Session

from ..core.config import Settings
from ..emailer import confirm as email_confirm
from ..emailer.daily import daily_email
from ..emailer.resend import email_available, send
from ..models import AppSettings, Assistant, Car, DrivePresence, JobRun, LiveLocation, Reminder
from ..reports.month_close import ensure_month_close
from ..reports.periods import Month, day_start_utc, local_date
from ..tesla.after_drive import JOB as TESLA_AFTER_DRIVE_JOB
from ..tesla.jobs import JOB as TESLA_JOB
from . import hooks
from .base import Account, Context, Job

DAILY_EMAIL_WINDOW_HOURS = 6
REMINDERS_AT = time(0, 15)
MONTH_CLOSE_AT = time(0, 5)
RECALL_CHECK_AT = time(6, 0)  # UTC, Mondays
CLEANUP_AT = time(4, 0)  # UTC
SCAN_WARNING_FROM = time(9, 0)  # local, like the phone's reminders: never a push in the night
SCAN_WARNING_UNTIL = time(20, 0)
JOB_RUN_DAYS = 90


# month_close: open the month that just ended, so the phone asks for odometer photos.


def _month_close_due(now: datetime, account: Account | None) -> str | None:
    assert account is not None
    local = now.astimezone(account.zone)
    if local.day == 1 and local.time() < MONTH_CLOSE_AT:
        return None
    return Month.of(local.date()).previous().key


def _month_close_eligible(
    db: Session, settings: Settings, account: Account | None, now: datetime
) -> bool:
    # Only months the account was around for: someone who joins on the 15th gets no close for
    # the month before.
    assert account is not None
    this_month = Month.of(local_date(now, account.zone))
    return account.user.created_at < day_start_utc(this_month.first, account.zone)


def _month_close_run(ctx: Context) -> str:
    assert ctx.account is not None
    month = Month.of(local_date(ctx.now, ctx.account.zone)).previous()
    row, created = ensure_month_close(ctx.db, ctx.user.id, month, ctx.now)
    if created:
        return f"Opened {month.label} for closing."
    return f"{month.label} was already {'closed' if row.closed_at else 'open'}."


# reminders: due dates move as the odometer does (the garage package works them out).


def _reminders_due(now: datetime, account: Account | None) -> str | None:
    assert account is not None
    local = now.astimezone(account.zone)
    return local.date().isoformat() if local.time() >= REMINDERS_AT else None


def _reminders_eligible(
    db: Session, settings: Settings, account: Account | None, now: datetime
) -> bool:
    assert account is not None
    return bool(
        db.scalar(
            select(
                exists().where(
                    Reminder.user_id == account.user.id,
                    Reminder.deleted_at.is_(None),
                    Reminder.enabled.is_(True),
                )
            )
        )
    )


def _reminders_run(ctx: Context) -> str | None:
    assert ctx.account is not None
    refresh = hooks.reminder_refresher()
    return refresh(ctx.db, ctx.user, today=local_date(ctx.now, ctx.account.zone))


# recall_check: the weekly NHTSA lookup (the garage package does the lookup). Only for accounts
# with Automatic recall checks on (settings.autoRecallChecks): off means no automatic request to
# NHTSA at all, the VIN decode included, and the switch is read fresh before every request of a
# run under way, so turning it off mid-run stops the next one. A check the person starts (POST
# /api/cars/{id}/recalls/check) doesn't come through here and isn't affected.


def week_key(now: datetime) -> str:
    """The ISO week of the latest Monday-06:00-UTC slot at or before `now`."""
    now = now.astimezone(UTC)
    monday = now.date() - timedelta(days=now.weekday())
    slot = datetime.combine(monday, RECALL_CHECK_AT, tzinfo=UTC)
    if now < slot:
        slot -= timedelta(days=7)
    year, week, _ = slot.isocalendar()
    return f"{year}-W{week:02d}"


def _recall_due(now: datetime, account: Account | None) -> str | None:
    return week_key(now)


def _recall_wanted(db: Session, user_id: str) -> bool:
    """The account's switch, read now rather than from the copy loaded at the start of the tick:
    the person may have turned it off since. Off leaves no run behind, so turning it on later in
    the week still gets that week's check."""
    prefs = db.get(AppSettings, user_id)
    if prefs is not None:
        db.refresh(prefs)
    return prefs is not None and prefs.auto_recall_checks


def _recall_eligible(
    db: Session, settings: Settings, account: Account | None, now: datetime
) -> bool:
    assert account is not None
    if not _recall_wanted(db, account.user.id):
        return False
    today = local_date(now, account.zone)
    return bool(
        db.scalar(
            select(
                exists().where(
                    Car.user_id == account.user.id,
                    Car.deleted_at.is_(None),
                    or_(Car.sold_on.is_(None), Car.sold_on > today),
                )
            )
        )
    )


def _recall_run(ctx: Context) -> str | None:
    # Once more right before asking NHTSA, as the daily email does before sending, and then
    # again before every request the lookup makes (the garage asks `proceed`).
    if not _recall_wanted(ctx.db, ctx.user.id):
        return "Not checked: automatic recall checks are off for this account."
    check = hooks.recall_checker()
    return check(
        ctx.db,
        ctx.http,
        ctx.user,
        now=ctx.now,
        proceed=lambda: _recall_wanted(ctx.db, ctx.user.id),
    )


# daily_email: yesterday's drives, unanswered, running totals, what's coming up.


def _daily_email_due(now: datetime, account: Account | None) -> str | None:
    assert account is not None
    prefs = account.prefs
    if prefs is None:
        return None
    local = now.astimezone(account.zone)
    hour = min(max(prefs.daily_email_hour, 0), 23)
    if hour <= local.hour < hour + DAILY_EMAIL_WINDOW_HOURS:
        return local.date().isoformat()
    return None


def _daily_email_eligible(
    db: Session, settings: Settings, account: Account | None, now: datetime
) -> bool:
    # No RESEND_API_KEY: skip quietly, and leave no run behind, so the email still goes out
    # today if the admin adds the key and restarts.
    assert account is not None
    # Read now, not from the copy loaded at the start of the tick: the address may have
    # changed (or been removed) since.
    prefs = db.get(AppSettings, account.user.id)
    return (
        email_available(settings)
        and prefs is not None
        and prefs.daily_email_enabled
        and bool(prefs.daily_email_address)
        # Only to the account's own email or an address confirmed by its link.
        and email_confirm.confirmed(prefs)
    )


def _daily_email_run(ctx: Context) -> str:
    assert ctx.account is not None
    # Right before sending, check again against the account as it is now: still on, still
    # the confirmed address, the account still enabled. Work built for an address that's no
    # longer current is dropped.
    prefs = ctx.db.get(AppSettings, ctx.user.id)
    if prefs is not None:
        ctx.db.refresh(prefs)
    ctx.db.refresh(ctx.user)
    if (
        prefs is None
        or not prefs.daily_email_enabled
        or not prefs.daily_email_address
        or not email_confirm.confirmed(prefs)
        or ctx.user.disabled_at is not None
    ):
        return "Not sent: the daily email's address changed or was turned off."
    address = prefs.daily_email_address
    email = daily_email(ctx.db, ctx.user, ctx.now, to=address)
    # The same key on a retry: Resend won't send the same email twice.
    key = f"redlyn/daily_email/{ctx.user.id}/{ctx.run_key}"
    sent = send(ctx.http, ctx.settings, email, idempotency_key=key)
    if sent.duplicate:
        return "Resend already had this email, so it wasn't sent twice."
    return f"Sent ({sent.id})." if sent.id else "Sent."


# scan_warning: the push 3 days before a receipt stack left open is thrown away.


def _scan_warning_due(now: datetime, account: Account | None) -> str | None:
    assert account is not None
    local = now.astimezone(account.zone)
    if SCAN_WARNING_FROM <= local.time() < SCAN_WARNING_UNTIL:
        return local.date().isoformat()
    return None


def _scan_warning_eligible(
    db: Session, settings: Settings, account: Account | None, now: datetime
) -> bool:
    assert account is not None
    return hooks.scan_warning_waiting(db, settings, account.user.id, now)


def _scan_warning_run(ctx: Context) -> str:
    sent = hooks.warn_abandoned_scans(ctx.db, ctx.settings, ctx.apns, ctx.user, ctx.now)
    return f"Warned about {sent} receipt stack(s)."


# cleanup: deleted documents' files after 30 days, deleted drives' and places' leftover location
# data, spent OAuth codes and tokens, old job runs, stacks of receipts left open for 30 days.


def _cleanup_due(now: datetime, account: Account | None) -> str | None:
    now = now.astimezone(UTC)
    return now.date().isoformat() if now.time() >= CLEANUP_AT else None


def _cleanup_eligible(
    db: Session, settings: Settings, account: Account | None, now: datetime
) -> bool:
    return True


def _cleanup_run(ctx: Context) -> str:
    stacks = hooks.close_abandoned_scans(ctx.db, ctx.settings, ctx.now)
    files = hooks.purge_deleted_files(ctx.db, ctx.settings, ctx.now)
    scrubbed = hooks.scrub_tombstones(ctx.db)
    hooks.forget_old_batches(ctx.db)
    copies = hooks.scrub_copies(ctx.db)
    runs = ctx.db.execute(
        delete(JobRun).where(JobRun.started_at < ctx.now - timedelta(days=JOB_RUN_DAYS))
    ).rowcount
    # A drive flag no phone came back to clear (status sharing keeps no history).
    ctx.db.execute(
        delete(DrivePresence).where(DrivePresence.seen_at < ctx.now - timedelta(hours=1))
    )
    # Live location keeps no history: drop rows older than a day or with no opted-in assistant.
    active_precise_users = select(Assistant.user_id).where(
        Assistant.status_sharing.is_(True),
        Assistant.status_paused.is_(False),
        Assistant.precise_location.is_(True),
        Assistant.status_expires_at > ctx.now,
    )
    ctx.db.execute(
        delete(LiveLocation).where(
            (LiveLocation.updated_at < ctx.now - timedelta(hours=24))
            | LiveLocation.user_id.not_in(active_precise_users)
        )
    )
    ctx.db.commit()
    oauth = hooks.purge_oauth(ctx.db, ctx.now)
    note = (
        f"Removed {files} deleted document file(s), {oauth['codes']} OAuth code(s), "
        f"{oauth['tokens']} OAuth token(s), {oauth['clients']} unused OAuth client(s) "
        f"and {runs} old job run(s)."
    )
    if stacks:
        note += f" Threw away {stacks} receipt stack(s) left open for 30 days."
    if scrubbed:
        note += f" Cleared the location data of {scrubbed} deleted drive(s) and place(s)."
    if copies:
        note += f" Cleared {copies} leftover copy(ies) in import and undo records."
    return note


JOBS: dict[str, Job] = {
    job.name: job
    for job in (
        TESLA_JOB,
        Job(
            "month_close",
            per_user=True,
            due=_month_close_due,
            eligible=_month_close_eligible,
            run=_month_close_run,
            description="Opens last month for closing, on the 1st at 00:05 local.",
        ),
        Job(
            "reminders",
            per_user=True,
            due=_reminders_due,
            eligible=_reminders_eligible,
            run=_reminders_run,
            description="Recomputes reminder due dates, daily.",
        ),
        Job(
            "recall_check",
            per_user=True,
            due=_recall_due,
            eligible=_recall_eligible,
            run=_recall_run,
            description=(
                "Looks up NHTSA recalls for every car, Mondays at 06:00 UTC, for accounts with "
                "automatic recall checks on."
            ),
        ),
        Job(
            "daily_email",
            per_user=True,
            due=_daily_email_due,
            eligible=_daily_email_eligible,
            run=_daily_email_run,
            description="Sends the daily summary at each user's chosen hour.",
        ),
        Job(
            "scan_warning",
            per_user=True,
            due=_scan_warning_due,
            eligible=_scan_warning_eligible,
            run=_scan_warning_run,
            description="Warns by push 3 days before a receipt stack left open is thrown away.",
        ),
        Job(
            "cleanup",
            per_user=False,
            due=_cleanup_due,
            eligible=_cleanup_eligible,
            run=_cleanup_run,
            description="Removes old deleted files, spent OAuth codes and tokens, old job runs.",
        ),
    )
}


# One-off runs booked by the app for a moment (base.book), never on the clock. Not in JOBS, so
# POST /api/admin/jobs/{job}/run doesn't run them; GET /api/admin/jobs lists their runs.
BOOKED_JOBS: dict[str, Job] = {job.name: job for job in (TESLA_AFTER_DRIVE_JOB,)}
