"""Account changes, the Connections screen, and "Export everything"."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .. import __version__
from ..ai_settings import service as ai_settings_service
from ..assistants import service as assistants_service
from ..core import syncing
from ..core.access import effective_access
from ..core.config import Settings
from ..core.errors import ApiError
from ..core.ratelimit import Limit, RateLimiter
from ..core.security import hash_password, password_problem, verify_password
from ..core.timestamps import format_utc, utcnow
from ..documents import service as documents_service
from ..documents import storage as documents_storage
from ..fuel import ingest as fuel_ingest
from ..models import Device, Document, ImportRoute, TripPoint, User
from ..oauth import service as oauth_service
from ..trips import queries as trip_queries

log = logging.getLogger("redlyn.settings")

# Wrong passwords on the account routes, per account (a stolen device token can't guess forever).
PASSWORD_FAILURES = Limit("account_password_fail", max_hits=5, window_seconds=900)

EXPORT_BATCH = 1000


# --- Connections ------------------------------------------------------------------------------


def connections(db: Session, user: User, settings: Settings) -> dict[str, Any]:
    connector = oauth_service.connector_status(db, user.id)
    last_receipt = fuel_ingest.last_receipt_at(db, user.id)
    result = {
        "server": {"publicUrl": settings.public_url, "version": __version__, "mode": settings.mode},
        "claudeConnector": {
            "url": oauth_service.resource_url(settings),
            "connected": connector.connected,
            "lastUsedAt": _stamp(connector.last_used_at),
        },
        "fuelIngest": {
            # The old server-wide key. On for this account: the server has it and it may post
            # here. Named assistants (below) replace it.
            "enabled": settings.receipt_ingest_key is not None
            and fuel_ingest.may_post_to(settings, user),
            "lastReceiptAt": _stamp(last_receipt),
        },
        "assistants": {"count": assistants_service.count(db, user.id)},
        "ai": {"available": effective_access(db, user, settings).ai},
        "email": {"available": settings.resend_api_key is not None},
    }
    if settings.chatgpt_plan_enabled:
        # Placeholder only. Identity, consent, protected credentials and per-user routing
        # must be implemented before this can ever report available.
        result["chatgptPlan"] = {"available": False, "status": "not_implemented"}
    return result


def _stamp(value) -> str | None:
    return format_utc(value) if value is not None else None


# --- Password and account ---------------------------------------------------------------------


def check_password(limiter: RateLimiter, user: User, password: str) -> None:
    """401 bad_credentials for a wrong password; 429 after 5 wrong tries in 15 minutes."""
    limiter.check(PASSWORD_FAILURES, user.id)
    if not verify_password(user.password_hash, password):
        limiter.add(PASSWORD_FAILURES, user.id)
        raise ApiError(401, "bad_credentials", "That password isn't right.")


def change_password(
    db: Session,
    limiter: RateLimiter,
    user: User,
    device: Device,
    current: str,
    new: str,
    sign_out_others: bool,
) -> None:
    checked = user.password_hash
    check_password(limiter, user, current)
    problem = password_problem(new, user.email)
    if problem:
        raise ApiError(422, "weak_password", problem)
    new_hash = hash_password(new)
    # Under the write lock, against the account as it is now: a sign-in racing this either
    # lands before (and is signed out below, with the others) or sees the new password.
    from ..auth.service import confirm_still_current

    confirm_still_current(db, user, checked)
    user.password_hash = new_hash
    if sign_out_others:
        from ..push.tokens import drop_devices

        drop_devices(db, user.id, keep=device.id)
        db.execute(
            update(Device)
            .where(Device.user_id == user.id, Device.id != device.id, Device.revoked_at.is_(None))
            .values(revoked_at=utcnow())
        )
        # The Claude connector is signed in as this account too.
        oauth_service.revoke_user_tokens(db, user.id)
        # And a daily-email address one of those devices set stops getting the summaries.
        from ..emailer import confirm as email_confirm

        email_confirm.drop_address_set_by(db, user.id, keep=device.id)
    db.commit()


def delete_account(
    db: Session, limiter: RateLimiter, settings: Settings, user: User, password: str
) -> None:
    """Delete the account, every record (the database cascades) and every file. Can't be undone."""
    check_password(limiter, user, password)
    if user.is_admin:
        others = db.scalar(select(func.count()).select_from(User).where(User.id != user.id)) or 0
        other_admins = (
            db.scalar(
                select(func.count())
                .select_from(User)
                .where(User.id != user.id, User.is_admin.is_(True), User.disabled_at.is_(None))
            )
            or 0
        )
        if others and not other_admins:
            raise ApiError(
                409,
                "conflict",
                "You're this server's only admin. Make someone else an admin first.",
            )

    files = [doc.file_path for doc in _documents(db, user.id, live=False) if doc.file_path]
    db.delete(user)
    db.commit()

    for relative in files:
        documents_storage.remove(settings.files_dir, relative)
    try:
        documents_storage.delete_user_files(settings.files_dir, user.id)
    except OSError:
        log.warning("Couldn't remove a deleted account's files folder")


# --- Export -----------------------------------------------------------------------------------


class ExportGate:
    """One export at a time per account: each one copies every file the account has into a zip
    on the same disk as the database, so repeated requests could fill it."""

    def __init__(self) -> None:
        self._busy: set[str] = set()
        self._lock = threading.Lock()

    def acquire(self, user_id: str) -> Callable[[], None]:
        """Takes the account's slot; returns the release (safe to call more than once). The
        export route holds it until the archive has been sent or the client went away."""
        with self._lock:
            if user_id in self._busy:
                raise ApiError(
                    429,
                    "rate_limited",
                    "Your export is still being made. Try again in a minute.",
                    headers={"Retry-After": "60"},
                )
            self._busy.add(user_id)
        released = False

        def release() -> None:
            nonlocal released
            with self._lock:
                if not released:
                    released = True
                    self._busy.discard(user_id)

        return release

    @contextmanager
    def hold(self, user_id: str) -> Iterator[None]:
        release = self.acquire(user_id)
        try:
            yield
        finally:
            release()


def remove_abandoned_exports(settings: Settings) -> int:
    """Deletes export archives left by a crash or a restart mid-download (at startup)."""
    removed = 0
    for path in (settings.data_dir / "tmp").glob("export-*.zip"):
        try:
            path.unlink()
            removed += 1
        except OSError:
            log.warning("Couldn't remove an abandoned export %s", path.name)
    return removed


def build_export(db: Session, settings: Settings, user: User) -> Path:
    """A zip with redlyn-export.json (every record of every type, and GPS points) and files/ with
    every document's file. Written to a temporary file the caller deletes after sending."""
    tmp_dir = settings.data_dir / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix="export-", suffix=".zip", dir=tmp_dir)
    os.close(handle)
    path = Path(name)
    try:
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            with archive.open("redlyn-export.json", "w", force_zip64=True) as raw:
                _write_json(db, user, raw)
            for doc in _documents(db, user.id, live=True):
                source = _file_of(settings, doc)
                if source is None or not source.is_file():
                    log.warning("Export: document %s has no file", doc.id)
                    continue
                archive.write(
                    source,
                    f"files/{doc.id}{source.suffix.lower()}",
                    compress_type=zipfile.ZIP_STORED,
                )
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def _write_json(db: Session, user: User, raw: IO[bytes]) -> None:
    def put(text: str) -> None:
        raw.write(text.encode("utf-8"))

    head = {
        "format": "redlyn-export",
        "formatVersion": 1,
        "serverVersion": __version__,
        "exportedAt": format_utc(utcnow()),
        "user": {"id": user.id, "email": user.email, "createdAt": format_utc(user.created_at)},
        # The answers, never a key.
        "aiChoice": ai_settings_service.export_json(db, user.id),
        "assistants": assistants_service.export_json(db, user.id),
    }
    put(json.dumps(head)[:-1])
    put(', "records": {')
    for index, (name, sync_type) in enumerate(sorted(syncing.registered().items())):
        model = sync_type.model
        stmt = select(model).where(model.user_id == user.id)
        if hasattr(model, "deleted_at"):
            stmt = stmt.where(model.deleted_at.is_(None))
        put(("," if index else "") + json.dumps(name) + ": [")
        first = True
        for row in db.scalars(stmt.execution_options(yield_per=EXPORT_BATCH)):
            put(("" if first else ",") + json.dumps(sync_type.to_json(row)))
            first = False
        put("]")
    put('}, "points": {')
    live_trips = trip_queries.live_ids(user.id)
    stmt = (
        select(TripPoint)
        .where(TripPoint.user_id == user.id, TripPoint.trip_id.in_(live_trips))
        .order_by(TripPoint.trip_id, TripPoint.ts)
        .execution_options(yield_per=EXPORT_BATCH)
    )
    current: str | None = None
    for point in db.scalars(stmt):
        if point.trip_id != current:
            put(("]," if current is not None else "") + json.dumps(point.trip_id) + ": [")
            current = point.trip_id
            first = True
        put(("" if first else ",") + json.dumps(_point(point)))
        first = False
    put("]" if current is not None else "")
    # Imported drives' lines: no times, so they aren't points. Encoded polylines by trip id.
    put('}, "importRoutes": {')
    routes = (
        select(ImportRoute.trip_id, ImportRoute.polyline)
        .where(ImportRoute.user_id == user.id, ImportRoute.trip_id.in_(live_trips))
        .order_by(ImportRoute.trip_id)
        .execution_options(yield_per=EXPORT_BATCH)
    )
    first = True
    for trip_id, polyline in db.execute(routes):
        put(("" if first else ",") + json.dumps(trip_id) + ": " + json.dumps(polyline))
        first = False
    put("}}")


def _point(point: TripPoint) -> dict[str, Any]:
    return {
        "ts": format_utc(point.ts),
        "lat": point.lat,
        "lon": point.lon,
        "speed": point.speed,
        "accuracy": point.accuracy,
        "course": point.course,
        "altitude": point.altitude,
    }


def _documents(db: Session, user_id: str, *, live: bool) -> list[Document]:
    return documents_service.user_documents(db, user_id, live=live)


def _file_of(settings: Settings, doc: Document) -> Path | None:
    """A document's file, only if it really is inside the files folder."""
    if not doc.file_path:
        return None
    try:
        return documents_storage.resolve(settings.files_dir, doc.file_path)
    except ApiError:
        return None
