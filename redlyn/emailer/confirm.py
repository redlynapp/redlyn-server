"""The daily email's address has to be confirmed before Redlyn sends it anything.

Anyone holding a device token can set `dailyEmailAddress` by push, so without this a stolen
token could point every day's drives (with their addresses) at a stranger, and on Cloud any
account could make the server mail any address. So:
- the account's own email needs nothing; any other address gets a link (valid 7 days), and the
  daily email (and its test) only go to an address that was confirmed;
- signing other devices out (a password change, the devices list, the admin turning the account
  off) drops an address that one of those devices set: the summaries stop until it's set and
  confirmed again from a device that's still signed in.

The phone sees `dailyEmailConfirmed` on the settings record. The link opens a small page on the
server (GET shows a button, POST confirms), so a mail scanner opening links can't confirm.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from html import escape
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.config import Settings
from ..core.db import lock_for_write
from ..core.http import Http
from ..core.ratelimit import Limit, RateLimiter
from ..core.security import hash_token, new_token
from ..core.syncing import touch
from ..core.timestamps import utcnow
from ..models import AppSettings, User
from .resend import Email, email_available, send

log = logging.getLogger("redlyn.emailer")

LINK_TTL = timedelta(days=7)
CONFIRM_PATH = "/email/confirm"
# Every way a link goes out (a push setting the address, the test button) shares these, so a
# device token can't make the server mail an address over and over.
LINKS_PER_ACCOUNT = Limit("email_link_account", max_hits=6, window_seconds=24 * 3600)
LINKS_PER_ADDRESS = Limit("email_link_address", max_hits=3, window_seconds=24 * 3600)
# A link for the same address sent this recently is still good: no second one.
RESEND_COOLDOWN = timedelta(minutes=10)


def confirmed(prefs: AppSettings | None) -> bool:
    """Whether the daily email may go to the address that's set now."""
    return (
        prefs is not None
        and bool(prefs.daily_email_address)
        and prefs.daily_email_address == prefs.daily_email_confirmed
    )


def address_changed(prefs: AppSettings, user: User, device_id: str | None) -> bool:
    """After a push changed the address. Returns whether a confirmation link should go out
    (after the push commits)."""
    prefs.daily_email_set_by = device_id
    # Any link out there was for the old address: it stops working.
    prefs.daily_email_confirm_hash = None
    prefs.daily_email_confirm_sent_at = None
    prefs.daily_email_confirm_for = None
    address = prefs.daily_email_address
    if address is not None and address == user.email:
        prefs.daily_email_confirmed = address  # the account's own email
    return bool(address) and not confirmed(prefs)


def send_link(
    db: Session, http: Http, settings: Settings, user: User, limiter: RateLimiter | None = None
) -> str | None:
    """Make a fresh confirmation link for the address that's waiting and email it. Commits the
    link first, so the one in the email always works. Returns the address, or None when there's
    nothing to confirm (or no email on this server).

    Under the write lock, so an address change can't slip between reading the address and
    saving its link. The link is tied to that address. A link sent for the same address in the
    last RESEND_COOLDOWN counts as this one; past that, LINKS_PER_ACCOUNT and LINKS_PER_ADDRESS
    apply (429)."""
    if not email_available(settings):
        return None
    lock_for_write(db)
    prefs = db.get(AppSettings, user.id)
    if prefs is not None:
        db.refresh(prefs)
    if prefs is None or not prefs.daily_email_address or confirmed(prefs):
        db.rollback()
        return None
    address = prefs.daily_email_address
    now = utcnow()
    sent_at = prefs.daily_email_confirm_sent_at
    if (
        prefs.daily_email_confirm_hash
        and prefs.daily_email_confirm_for == address
        and sent_at is not None
        and now - sent_at < RESEND_COOLDOWN
    ):
        db.rollback()
        return address
    if limiter is not None:
        try:
            limiter.hit(LINKS_PER_ACCOUNT, user.id)
            limiter.hit(LINKS_PER_ADDRESS, address.lower())
        except Exception:
            db.rollback()
            raise
    token = new_token()
    prefs.daily_email_confirm_hash = hash_token(token)
    prefs.daily_email_confirm_sent_at = now
    prefs.daily_email_confirm_for = address
    db.commit()
    send(http, settings, _link_email(settings, address, user.email, token))
    return address


def send_link_in_background(app_state: Any, user_id: str) -> None:
    """After a push set a new address: email its link (the push has already answered)."""
    with app_state.sessionmaker() as db:
        user = db.get(User, user_id)
        if user is None or user.disabled_at is not None:
            return
        try:
            send_link(
                db, app_state.http, app_state.settings, user, getattr(app_state, "limiter", None)
            )
        except Exception:
            log.exception("Couldn't send the daily email's confirmation link")
            db.rollback()


def confirm(db: Session, token: str, now: datetime | None = None) -> AppSettings | None:
    """Confirm the address a link was sent for. Commits. None if the link isn't valid any more
    (used, replaced by a newer one, expired, or the address changed since)."""
    if not token or len(token) > 200:
        return None
    lock_for_write(db)  # against an address change landing mid-confirm
    prefs = db.scalar(
        select(AppSettings).where(AppSettings.daily_email_confirm_hash == hash_token(token))
    )
    now = now or utcnow()
    if (
        prefs is None
        or prefs.daily_email_confirm_sent_at is None
        or now - prefs.daily_email_confirm_sent_at > LINK_TTL
        or not prefs.daily_email_address
        # Only the address the link was sent to, and only while it's still the one set.
        or prefs.daily_email_confirm_for != prefs.daily_email_address
    ):
        db.rollback()
        return None
    prefs.daily_email_confirmed = prefs.daily_email_confirm_for
    prefs.daily_email_confirm_hash = None
    prefs.daily_email_confirm_sent_at = None
    prefs.daily_email_confirm_for = None
    touch(db, prefs, ["daily_email_confirmed"])  # the phone sees dailyEmailConfirmed by pull
    db.commit()
    return prefs


def drop_address_set_by(
    db: Session, user_id: str, *, devices: set[str] | None = None, keep: str | None = None
) -> bool:
    """Other devices were signed out: drop the daily email's address if one of them set it.

    `devices`: the devices signed out (None: every device but `keep`). The account's own email
    stays. The caller commits. Returns whether the address was dropped.
    """
    prefs = db.get(AppSettings, user_id)
    user = db.get(User, user_id)
    if prefs is None or user is None or not prefs.daily_email_address:
        return False
    if prefs.daily_email_address == user.email:
        return False
    set_by = prefs.daily_email_set_by
    if devices is not None:
        if set_by not in devices:
            return False
    elif set_by is not None and set_by == keep:
        return False
    prefs.daily_email_address = None
    prefs.daily_email_confirmed = None
    prefs.daily_email_confirm_hash = None
    prefs.daily_email_confirm_sent_at = None
    prefs.daily_email_confirm_for = None
    prefs.daily_email_set_by = None
    touch(db, prefs, ["daily_email_address", "daily_email_confirmed"])
    log.info("Dropped a daily-email address set by a device that was signed out")
    return True


def _link_email(settings: Settings, to: str, account: str, token: str) -> Email:
    link = f"{settings.public_url}{CONFIRM_PATH}?token={token}"
    text = (
        f"Someone asked for Redlyn's daily driving summary for the account {account} to come "
        f"to this address.\n\nIf that was you, confirm it here (the link works for 7 days):\n"
        f"{link}\n\nIf it wasn't, ignore this email and nothing will be sent here."
    )
    html = (
        f"<p>Someone asked for Redlyn's daily driving summary for the account "
        f"<b>{escape(account)}</b> to come to this address.</p>"
        f'<p>If that was you, <a href="{escape(link)}">confirm this address</a> '
        f"(the link works for 7 days).</p>"
        "<p>If it wasn't, ignore this email and nothing will be sent here.</p>"
    )
    return Email(to=to, subject="Redlyn: confirm your daily email address", text=text, html=html)
