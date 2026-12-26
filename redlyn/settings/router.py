"""Routes: /api/settings, /api/settings/irs-rates, /api/connections, /api/account*, /api/export
(docs/API.md, section 13). Settings and IRS rates are edited through sync."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse
from pydantic import Field
from sqlalchemy import and_, or_, select
from starlette.types import Receive, Scope, Send

from ..auth.schemas import NewPassword
from ..core.deps import AuthDep, ConfigDep, CurrentUser, DbSession, LimiterDep
from ..core.schema import ApiModel
from ..core.timestamps import format_utc, parse_utc
from ..driving.paging import CursorQuery, LimitQuery, bad_cursor, decode_cursor, encode_cursor
from ..models import IrsRate
from . import service
from .irs_defaults import IRS_BUSINESS_RATES
from .records import irs_rate_to_json, settings_to_json, user_settings

# Declare full paths on each route (e.g. "/api/...") so docs/API.md reads the same as the code.
router = APIRouter(tags=["settings"])


@router.get("/api/settings")
def get_settings(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    row = user_settings(db, user)
    db.commit()
    return settings_to_json(row)


@router.get("/api/settings/irs-rates")
def list_irs_rates(
    user: CurrentUser, db: DbSession, limit: LimitQuery = 50, cursor: CursorQuery = None
) -> dict[str, Any]:
    """The user's own rates, newest tax year first (within a year, the most recently changed
    first: that one wins), and Redlyn's built-in IRS rates as `defaults`."""
    stmt = select(IrsRate).where(IrsRate.user_id == user.id, IrsRate.deleted_at.is_(None))
    if cursor is not None:
        year, updated_text, last_id = decode_cursor(cursor, size=3)
        if not (
            isinstance(year, int) and isinstance(updated_text, str) and isinstance(last_id, str)
        ):
            raise bad_cursor()
        try:
            updated = parse_utc(updated_text)
        except ValueError:
            raise bad_cursor() from None
        stmt = stmt.where(
            or_(
                IrsRate.tax_year < year,
                and_(
                    IrsRate.tax_year == year,
                    or_(
                        IrsRate.updated_at < updated,
                        and_(IrsRate.updated_at == updated, IrsRate.id < last_id),
                    ),
                ),
            )
        )
    stmt = stmt.order_by(IrsRate.tax_year.desc(), IrsRate.updated_at.desc(), IrsRate.id.desc())
    rows = list(db.scalars(stmt.limit(limit + 1)))
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        last = rows[-1]
        next_cursor = encode_cursor([last.tax_year, format_utc(last.updated_at), last.id])
    return {
        "items": [irs_rate_to_json(r) for r in rows],
        "nextCursor": next_cursor,
        "defaults": irs_defaults_json(),
    }


def irs_defaults_json() -> list[dict[str, Any]]:
    """Redlyn's built-in IRS business rates (irs_defaults.py), oldest first. The app uses them
    for any year without the user's own rate, so its totals match the server's."""
    return [
        {
            "from": period.start.isoformat(),
            "to": period.end.isoformat(),
            "businessRate": period.mills / 1000,
            "source": period.source,
        }
        for period in IRS_BUSINESS_RATES
    ]


@router.get("/api/connections")
def get_connections(user: CurrentUser, db: DbSession, settings: ConfigDep) -> dict[str, Any]:
    return service.connections(db, user, settings)


class PasswordChange(ApiModel):
    current_password: str = Field(min_length=1, max_length=1024)
    new_password: NewPassword  # 422 weak_password if it's too weak
    sign_out_other_devices: bool = False


@router.post("/api/account/password", status_code=204)
def change_password(
    body: PasswordChange, auth: AuthDep, db: DbSession, limiter: LimiterDep
) -> Response:
    service.change_password(
        db,
        limiter,
        auth.user,
        auth.device,
        body.current_password,
        body.new_password,
        body.sign_out_other_devices,
    )
    return Response(status_code=204)


class AccountDelete(ApiModel):
    password: str = Field(min_length=1, max_length=1024)


@router.delete("/api/account", status_code=204)
def delete_account(
    body: AccountDelete, user: CurrentUser, db: DbSession, settings: ConfigDep, limiter: LimiterDep
) -> Response:
    service.delete_account(db, limiter, settings, user, body.password)
    return Response(status_code=204)


class _ExportResponse(FileResponse):
    """The archive, sent whole, then deleted however the sending ends (done, an error, the client
    hanging up), with the account's export slot held until then. A Range header is ignored: a
    one-time archive is sent in full, and a refused range would skip the clean-up."""

    def __init__(self, path: Path, release: Callable[[], None], **kwargs: Any) -> None:
        super().__init__(path, **kwargs)
        self._archive = path
        self._release = release

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope = dict(scope)
        scope["headers"] = [(k, v) for k, v in scope.get("headers", []) if k.lower() != b"range"]
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._archive.unlink(missing_ok=True)
            self._release()


@router.get("/api/export")
def export_everything(
    request: Request, user: CurrentUser, db: DbSession, settings: ConfigDep
) -> FileResponse:
    gate: service.ExportGate = request.app.state.export_gate
    release = gate.acquire(user.id)
    try:
        path = service.build_export(db, settings, user)
    except BaseException:
        release()
        raise
    return _ExportResponse(
        path,
        release,
        media_type="application/zip",
        filename=f"redlyn-export-{date.today().isoformat()}.zip",
    )
