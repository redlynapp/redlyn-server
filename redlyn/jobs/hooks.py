"""What the scheduled jobs call in the other packages, behind small adapters.

The garage owns reminder due dates and the NHTSA recall lookup, the documents package owns
stored files, and the oauth package owns the connector's codes and tokens; the jobs only run
them on a schedule and keep a short note for the job log.

- refresh_reminders(db, user, today=...): garage.reminders.recompute_all for one user.
- check_recalls(db, http, user, now=..., proceed=...): garage.recalls.check_all for one user.
  If NHTSA failed for any car, it raises UpstreamFailed after keeping the cars that worked, so
  the run is retried (a retry finds no duplicates: campaigns already kept are updated, not
  added). `proceed` is asked before every request; a no (the account's switch went off) ends
  the run there, keeps the cars before it, and the note says so. Not retried: the person said stop.
- purge_deleted_files(db, settings, now): documents.storage.purge_deleted_files.
- purge_oauth(db, now): oauth.service.purge_expired.
- close_abandoned_scans(db, settings, now): fuel.scans.close_abandoned (receipt stacks left open).
- warn_abandoned_scans(db, settings, apns, user, now): fuel.scans.warn_expiring, its push first.
- scrub_tombstones(db): driving.scrub.scrub_tombstones (deleted drives and places that still
  hold location data, from before deletes cleared it) and scrub_copies (the copies in undo
  records and answered import rows).
- forget_old_batches(db): sorting.backlog.forget_old for everyone ("Sort the old ones" records
  past their Undo window).

The runner commits after a job returns and rolls back if it raises. The recall check commits
after each car (one car's failure loses nothing), and the OAuth purge commits its own deletes.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, datetime
from typing import Any

from sqlalchemy.orm import Session

from ..core.config import Settings
from ..core.http import Http, UpstreamFailed
from ..documents import storage as documents_storage
from ..driving import scrub as driving_scrub
from ..fuel import scans as fuel_scans
from ..garage import recalls as garage_recalls
from ..garage import reminders as garage_reminders
from ..models import User
from ..oauth import service as oauth_service
from ..sorting import backlog as sorting_backlog

log = logging.getLogger("redlyn.jobs")


def refresh_reminders(db: Session, user: User, *, today: date) -> str:
    changed = garage_reminders.recompute_all(db, user.id)
    return f"{changed} reminder(s) updated." if changed else "Reminders already up to date."


def check_recalls(
    db: Session,
    http: Http,
    user: User,
    *,
    now: datetime,
    proceed: Callable[[], bool] | None = None,
) -> str:
    result = garage_recalls.check_all(db, http, user.id, proceed=proceed or (lambda: True))
    note = f"{result.checked} car(s) checked, {result.new} new recall(s)"
    if result.skipped:
        note += f", {result.skipped} without a VIN or year, make and model"
    if result.stopped:
        return f"Stopped partway: automatic recall checks were turned off. {note} before that."
    if result.failed:
        raise UpstreamFailed("NHTSA", f"{note}; {len(result.failed)} car(s) failed")
    return note + "."


def close_abandoned_scans(db: Session, settings: Settings, now: datetime) -> int:
    return fuel_scans.close_abandoned(db, settings, now)


def scan_warning_waiting(db: Session, settings: Settings, user_id: str, now: datetime) -> bool:
    return fuel_scans.warning_waiting(db, settings, user_id, now)


def warn_abandoned_scans(
    db: Session, settings: Settings, apns: Any, user: User, now: datetime
) -> int:
    return fuel_scans.warn_expiring(db, settings, apns, user.id, now)


def purge_deleted_files(db: Session, settings: Settings, now: datetime) -> int:
    return documents_storage.purge_deleted_files(db, settings.files_dir, now=now)


def purge_oauth(db: Session, now: datetime) -> dict[str, int]:
    return oauth_service.purge_expired(db, now)


def scrub_tombstones(db: Session) -> int:
    return driving_scrub.scrub_tombstones(db)


def scrub_copies(db: Session) -> int:
    return driving_scrub.scrub_copies(db)


def forget_old_batches(db: Session) -> None:
    sorting_backlog.forget_old(db)


# The jobs look these up through the two functions below, so a test can stand in for them.

ReminderRefresher = Callable[..., str | None]
RecallChecker = Callable[..., str | None]


def reminder_refresher() -> ReminderRefresher:
    return refresh_reminders


def recall_checker() -> RecallChecker:
    return check_recalls
