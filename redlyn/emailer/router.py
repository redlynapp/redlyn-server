"""POST /api/settings/daily-email/test: send the daily summary now (docs/API.md, section 13),
and /email/confirm: the page the daily email's confirmation link opens."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Form
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import select

from ..core.deps import ConfigDep, CurrentUser, DbSession, LimiterDep
from ..core.errors import ApiError
from ..core.http import HttpDep
from ..core.ratelimit import Limit
from ..models import AppSettings
from ..oauth.pages import page_headers
from ..reports.clock import Now
from . import confirm, pages
from .daily import daily_email
from .resend import EmailUnavailable, email_available, send

# Declare full paths on each route (e.g. "/api/...") so docs/API.md reads the same as the code.
router = APIRouter(tags=["emailer"])

# Each test sends a real email to an address the user typed: keep it from becoming a spam cannon.
TEST_EMAILS_PER_USER = Limit("daily_email_test", max_hits=10, window_seconds=3600)


@router.post("/api/settings/daily-email/test", status_code=202)
def send_test_email(
    db: DbSession,
    user: CurrentUser,
    settings: ConfigDep,
    http: HttpDep,
    limiter: LimiterDep,
    now: Now,
) -> JSONResponse:
    if not email_available(settings):
        raise EmailUnavailable()
    address = db.scalar(
        select(AppSettings.daily_email_address).where(AppSettings.user_id == user.id)
    )
    if not address:
        raise ApiError(
            409,
            "no_email_address",
            "Add an address for the daily email first (Settings, Reports).",
        )
    limiter.hit(TEST_EMAILS_PER_USER, user.id)
    if not confirm.confirmed(db.get(AppSettings, user.id)):
        # Nothing but the confirmation link goes to an address that hasn't been confirmed.
        confirm.send_link(db, http, settings, user, limiter)
        raise ApiError(
            409,
            "email_unconfirmed",
            f"Confirm {address} first: Redlyn just sent it a link. The daily email starts once "
            "it's confirmed.",
        )
    send(http, settings, daily_email(db, user, now, to=address, test=True))
    return JSONResponse({"sentTo": address}, status_code=202)


# --- The confirmation link -----------------------------------------------------------------------


@router.get(confirm.CONFIRM_PATH, response_class=HTMLResponse, include_in_schema=False)
def confirm_page(token: str = "") -> HTMLResponse:
    """What the link opens: a button, so a mail scanner that opens links can't confirm."""
    return _page(pages.confirm_page(token))


@router.post(confirm.CONFIRM_PATH, response_class=HTMLResponse, include_in_schema=False)
def confirm_address(db: DbSession, token: Annotated[str, Form()] = "") -> HTMLResponse:
    prefs = confirm.confirm(db, token)
    if prefs is None:
        return _page(pages.confirm_failed(), status=400)
    return _page(pages.confirmed(prefs.daily_email_address or ""))


def _page(html: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        html,
        status_code=status,
        headers=page_headers("'self'"),
    )
