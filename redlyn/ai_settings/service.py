"""The person's answer in Settings → AI, and the consent line behind it.

Nothing goes to any AI until they answer (core/access.py). The line names the provider and what
goes to it, as App Review guideline 5.1.2(i) asks. The server writes it, so what's on the screen
is what the code actually sends; if the sorting prompt, the receipt reader or the manual questions
start sending something new, change the line here and bump CONSENT_VERSION (core/access.py), which
asks everyone who said yes to the old line again.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.access import (
    CONSENT_VERSION,
    EARLIER_CONSENT_VERSION,
    chose_on_device,
    own_key,
    redlyn_ai_offered,
    route_for,
    seal_key,
)
from ..core.config import Provider, Settings
from ..core.errors import ApiError
from ..core.ratelimit import Limit
from ..core.timestamps import format_utc, utcnow
from ..driving.pushing import begin_write
from ..models import AiChoice, AiRequest, User
from . import server_key

log = logging.getLogger("redlyn.ai_settings")

KEY_SAVES = Limit("ai_key_save", max_hits=20, window_seconds=3600)
"""Saving a key calls the provider once to check it."""

PROVIDER_NAMES: dict[Provider, str] = {"claude": "Anthropic (Claude)", "openai": "OpenAI"}
KEY_LABELS: dict[Provider, str] = {"claude": "Claude", "openai": "OpenAI"}
KEY_HINTS: dict[Provider, str] = {
    "claude": "From console.anthropic.com. Starts with sk-ant-.",
    "openai": "From platform.openai.com. Starts with sk-.",
}
NOT_NOW = "Redlyn keeps working on your rules and the after-drive ask."

_WHAT_GOES = (
    "your drives' places, addresses, times and miles (imported drives too), your past drives and "
    "how you sorted them, your saved places, car details and work hours, receipt photos (with when "
    "they were taken) and PDFs, your car's specs, service, fuel, reminders, to-dos and recalls, "
    "what you tell Redlyn you did to your car, and your questions about your car with your "
    "uploaded manual's text or PDF"
)
_WHAT_FOR = (
    "to sort drives, read receipts, fill in your car's specs, log car work and answer questions "
    "(it may search the web for your car's details and manual)"
)

ON_DEVICE_PROVIDER = "apple"
"""What the consent names for Apple Intelligence on the phone. No call ever goes to it from here."""
ON_DEVICE_CONSENT = (
    "Sorting and receipt reading use Apple Intelligence, which runs on this iPhone. What it reads "
    "goes to no AI company. Your server keeps your drives and receipt photos as it does now, with "
    "the tag or reading the iPhone came to."
)


def consent_line(provider: Provider, *, own: bool) -> str:
    name = PROVIDER_NAMES[provider]
    if own:
        return f"Redlyn sends {_WHAT_GOES} to {name}, on your key, {_WHAT_FOR}. {name} bills you."
    return f"Redlyn sends {_WHAT_GOES} to {name} {_WHAT_FOR}."


def describe(app_state: Any, db: Session, user: User) -> dict[str, Any]:
    """GET /api/ai/settings: where the person stands and what each choice would send."""
    settings: Settings = app_state.settings
    row = db.get(AiChoice, user.id)
    route = route_for(db, user, settings)
    offered = redlyn_ai_offered(db, user, settings)
    server_provider = settings.selected_ai_provider
    own_keys = settings.ai_key_secret is not None
    on_device = chose_on_device(db, user.id)
    return {
        "choice": row.choice if row is not None else "undecided",
        "active": route.active or on_device,
        "provider": route.provider,
        # They said yes to something that no longer holds (another provider now, a lost key), or
        # to the earlier line, which doesn't cover the newer features: ask with the new one.
        "needsConsent": (
            row is not None
            and row.choice not in ("off", "on_device")
            and (not route.active or not route.full)
        )
        or (row is not None and row.choice == "on_device" and not on_device),
        "consentedAt": _stamp(row.consented_at if row is not None else None),
        # The version of the consent lines below; send it back with a yes.
        "consentVersion": CONSENT_VERSION,
        "defaultChoice": "redlyn" if offered else ("own_key" if own_keys else "off"),
        "notNow": NOT_NOW,
        "redlynAi": {
            "available": offered,
            "provider": server_provider,
            "providerName": PROVIDER_NAMES[server_provider] if server_provider else None,
            "consent": consent_line(server_provider, own=False) if server_provider else None,
            "detail": _redlyn_detail(settings, offered),
            # The provider turned the server's key down on its newest call: AI is on, but every
            # call fails until the key is replaced. Drives sort on rules and the ask meanwhile.
            "problem": _redlyn_problem(app_state, db, offered),
        },
        # Admins on a self-hosted server: the key itself, and replacing it from here.
        "serverKey": server_key.describe(app_state, db, user),
        "ownKey": {
            "available": own_keys,
            "saved": bool(row is not None and row.key_ciphertext),
            "provider": row.key_provider if row is not None else None,
            "addedAt": _stamp(row.key_added_at if row is not None else None),
            "problem": _key_problem(db, settings, user, row),
        },
        "providers": [
            {
                "id": provider,
                "name": KEY_LABELS[provider],
                "providerName": PROVIDER_NAMES[provider],
                "consent": consent_line(provider, own=True),
                # Redlyn's AI's line on this provider, for an admin replacing the server's key.
                "serverConsent": consent_line(provider, own=False),
                "keyHint": KEY_HINTS[provider],
            }
            for provider in PROVIDER_NAMES
        ],
        # This server takes it. Whether this iPhone can do it, only the phone knows.
        "onDevice": {"available": True, "reason": None, "consent": ON_DEVICE_CONSENT},
        # A placeholder: OpenAI offers this to partners only.
        "chatgptSignIn": {"available": False, "note": "Not available yet."},
    }


def _redlyn_detail(settings: Settings, offered: bool) -> str:
    if settings.selected_ai_provider is None:
        return "This server has no AI key."
    if not offered:
        return "Comes with Redlyn Cloud."
    if settings.mode == "cloud":
        return "Included with Redlyn Cloud."
    return "Uses the key set up on this server."


def _redlyn_problem(app_state: Any, db: Session, offered: bool) -> str | None:
    if not offered:
        return None
    status, _ = server_key.key_status(app_state, db)
    return "key_rejected" if status == "rejected" else None


def _key_problem(db: Session, settings: Settings, user: User, row: AiChoice | None) -> str | None:
    if row is None or not row.key_ciphertext:
        return None
    if own_key(settings, row) is None:
        return "unreadable"
    if row.choice != "own_key" or row.key_added_at is None:
        return None
    # The newest call since the key went in: did the provider turn it down?
    last = db.scalar(
        select(AiRequest)
        .where(AiRequest.user_id == user.id, AiRequest.created_at >= row.key_added_at)
        .order_by(AiRequest.created_at.desc(), AiRequest.id.desc())
        .limit(1)
    )
    if last is not None and (last.error or "").startswith("bad_api_key"):
        return "rejected"
    return None


def choose(
    db: Session,
    user: User,
    settings: Settings,
    choice: str,
    consent: bool,
    provider: str | None,
    version: str | None = None,
) -> None:
    """PUT /api/ai/settings. Off needs nothing; a yes needs the consent the person just saw."""
    begin_write(db, user.id)
    row = db.get(AiChoice, user.id)
    if choice == "off":
        row = row or _new_row(db, user)
        row.choice = "off"
        _clear_consent(row)
    elif choice == "redlyn":
        if not redlyn_ai_offered(db, user, settings):
            raise ApiError(409, "ai_not_offered", "Redlyn's AI isn't available on this account.")
        current = settings.selected_ai_provider
        _check_consent(consent, provider, current, version)
        row = row or _new_row(db, user)
        row.choice = "redlyn"
        _set_consent(row, current, version)
    elif choice == "on_device":
        _check_consent(consent, provider, ON_DEVICE_PROVIDER, version)
        row = row or _new_row(db, user)
        row.choice = "on_device"
        _set_consent(row, ON_DEVICE_PROVIDER, CONSENT_VERSION)  # its line didn't change
    else:  # own_key
        if row is None or not row.key_ciphertext:
            raise ApiError(409, "no_key", "Add your key first.")
        _check_consent(consent, provider, row.key_provider, version)
        row.choice = "own_key"
        _set_consent(row, row.key_provider, version)
    row.revision += 1
    db.commit()


def save_key(
    app_state: Any,
    db: Session,
    user: User,
    provider: str,
    key: str,
    consent: bool,
    version: str | None = None,
) -> bool | None:
    """PUT /api/ai/key: encrypt it, keep it, use it from now on. It never comes back out.
    Returns whether the provider took it (None: it couldn't say right now, so it's saved).
    If they answered Settings → AI while the provider was checking, that later answer stands and
    the key isn't kept: 409 ai_choice_changed."""
    settings: Settings = app_state.settings
    if settings.ai_key_secret is None:
        raise ApiError(503, "own_keys_off", "This server isn't set up to keep your own key.")
    _check_consent(consent, provider, provider, version)
    key = key.strip()
    if not (20 <= len(key) <= 512) or not key.isascii() or any(c.isspace() for c in key):
        # Says nothing about what was sent, and it's never logged.
        raise ApiError(422, "bad_api_key", "That doesn't look like an API key. Paste it again.")
    answered = db.scalar(select(AiChoice.revision).where(AiChoice.user_id == user.id))
    checker = app_state.ai_for_key(provider, key)
    try:
        accepted = checker.check_key()
    finally:
        checker.close()
    if accepted is False:
        raise ApiError(422, "bad_api_key", f"{KEY_LABELS[provider]} turned that key down.")

    sealed = seal_key(settings, user.id, key)
    begin_write(db, user.id)
    row = db.get(AiChoice, user.id, populate_existing=True)
    if (row.revision if row is not None else None) != answered:
        raise ApiError(
            409, "ai_choice_changed", "Your AI choice changed while Redlyn checked that key."
        )
    row = row or _new_row(db, user)
    row.key_provider = provider
    row.key_ciphertext = sealed
    row.key_added_at = utcnow()
    row.choice = "own_key"
    _set_consent(row, provider, version)
    row.revision += 1
    db.commit()
    return accepted


def remove_key(db: Session, user: User) -> None:
    """DELETE /api/ai/key. Using it stops at once; they're back to Off until they choose again."""
    begin_write(db, user.id)
    row = db.get(AiChoice, user.id)
    if row is not None:
        row.key_provider = None
        row.key_ciphertext = None
        row.key_added_at = None
        if row.choice == "own_key":
            row.choice = "off"
            _clear_consent(row)
        row.revision += 1
    db.commit()


def export_json(db: Session, user_id: str) -> dict[str, Any] | None:
    """For "Export everything": the answer, never the key."""
    row = db.get(AiChoice, user_id)
    if row is None:
        return None
    return {
        "choice": row.choice,
        "consentedProvider": row.consented_provider,
        "consentVersion": row.consent_version,
        "consentedAt": _stamp(row.consented_at),
        "ownKeyProvider": row.key_provider,
        "ownKeyAddedAt": _stamp(row.key_added_at),
    }


def _new_row(db: Session, user: User) -> AiChoice:
    row = AiChoice(user_id=user.id, choice="off", revision=0)
    db.add(row)
    return row


def _check_consent(
    consent: bool, provider: str | None, expected: str | None, version: str | None = None
) -> None:
    if not consent:
        raise ApiError(422, "consent_required", "Redlyn needs your yes before it sends anything.")
    if provider != expected:
        # The line they read named someone else (the server changed providers since).
        raise ApiError(409, "consent_outdated", "The AI provider changed. Read the new line first.")
    check_version(version)


def check_version(version: str | None) -> None:
    """The line they read is the one this server sends now (when the app says which it read)."""
    if version is not None and version != CONSENT_VERSION:
        raise ApiError(
            409, "consent_outdated", "What Redlyn sends has changed. Read the new line first."
        )


def _set_consent(row: AiChoice, provider: str | None, version: str | None = None) -> None:
    """A yes that says which line it read (a newer app) is to the current line. One that
    doesn't (an older app) counts only as a yes to the earlier line: it may have been read
    before this server changed it, so it doesn't cover what the new line added."""
    row.consented_provider = provider
    row.consent_version = CONSENT_VERSION if version == CONSENT_VERSION else EARLIER_CONSENT_VERSION
    row.consented_at = utcnow()


def _clear_consent(row: AiChoice) -> None:
    row.consented_provider = None
    row.consent_version = None
    row.consented_at = None


def _stamp(value: datetime | None) -> str | None:
    return format_utc(value) if value is not None else None
