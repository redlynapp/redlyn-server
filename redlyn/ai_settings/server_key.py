"""This server's own AI key, replaced from the app by an admin (self-hosted servers only).

A server starts on its settings file's key (ANTHROPIC_API_KEY or OPENAI_API_KEY). An admin can
replace it in Settings → AI without touching the file: the key is checked with the provider,
sealed with AI_KEY_SECRET, kept in `server_ai_key` and used from then on, ahead of the file's,
until it's removed. It never comes back out. One process serves the app (the image runs one
uvicorn worker), so the swap is replacing app.state.settings and app.state.ai; a call already
under way finishes on the old client.

Whether the key works, for the page: the newer of the admin's last check and the newest call made
on it for someone using Redlyn's AI, since it went in. A call that failed for another reason
(a timeout, a refusal) says nothing about the key and doesn't count.

Redlyn Cloud's key is Redlyn's money and stays in the settings file: no replacing it from the app.
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import datetime
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..core.config import Provider, Settings
from ..core.errors import ApiError
from ..core.timestamps import format_utc, utcnow
from ..models import AiChoice, AiRequest, ServerAiKey, User

log = logging.getLogger("redlyn.server_key")

ROW_ID = 1


# --- Where the server's key comes from ---------------------------------------------------------


def can_replace(settings: Settings) -> bool:
    """The app can replace this server's key: self-hosted, with a secret to seal it with."""
    return settings.mode == "selfhost" and settings.ai_key_secret is not None


def row_of(db: Session) -> ServerAiKey | None:
    return db.get(ServerAiKey, ROW_ID)


def _seal(settings: Settings, provider: Provider, key: str) -> str:
    assert settings.ai_key_secret is not None
    sealed = json.dumps(["server", provider, key]).encode()
    return Fernet(settings.ai_key_secret.encode()).encrypt(sealed).decode()


def _unseal(settings: Settings, row: ServerAiKey) -> str | None:
    if not row.key_ciphertext or not settings.ai_key_secret:
        return None
    try:
        sealed = Fernet(settings.ai_key_secret.encode()).decrypt(row.key_ciphertext.encode())
        owner, provider, key = json.loads(sealed)
    except (InvalidToken, ValueError, TypeError):
        return None
    if owner != "server" or provider != row.provider or not isinstance(key, str):
        return None
    return key


def load_at_start(app_state: Any) -> None:
    """At startup: a key an admin saved goes back in ahead of the settings file's."""
    settings: Settings = app_state.env_settings
    with app_state.sessionmaker() as db:
        row = row_of(db)
        if row is None or not row.key_ciphertext:
            return
        if not can_replace(settings):
            log.warning("This server has a key saved from the app but can't use it here (Cloud,")
            log.warning("or no AI_KEY_SECRET). It's using the settings file's key instead.")
            return
        key = _unseal(settings, row)
        if key is None:
            log.warning(
                "The AI key saved from the app can't be read with this server's AI_KEY_SECRET. "
                "Using the settings file's key instead; replace the key in Settings → AI."
            )
            return
        _use(app_state, row.provider, key, since=row.added_at)  # type: ignore[arg-type]


def _use(app_state: Any, provider: Provider, key: str, *, since: datetime | None) -> None:
    env: Settings = app_state.env_settings
    settings = replace(
        env,
        ai_provider=provider,
        anthropic_api_key=key if provider == "claude" else env.anthropic_api_key,
        openai_api_key=key if provider == "openai" else env.openai_api_key,
    )
    provider_client = app_state.build_server_ai(settings, provider, key)
    app_state.built_ai.append(provider_client)  # closed at shutdown, not now: calls may be on it
    app_state.server_ai = (settings, provider_client)  # one swap: core.ai.server_ai
    app_state.settings = settings
    app_state.ai = provider_client
    app_state.claude = provider_client
    app_state.server_key_since = since or utcnow()


def _use_settings_file(app_state: Any) -> None:
    app_state.server_ai = (app_state.env_settings, app_state.env_ai)
    app_state.settings = app_state.env_settings
    app_state.ai = app_state.env_ai
    app_state.claude = app_state.env_ai
    app_state.server_key_since = utcnow()


# --- Replacing it ------------------------------------------------------------------------------


def replace_key(
    app_state: Any, db: Session, admin: User, provider: Provider, key: str
) -> bool | None:
    """PUT /api/ai/server-key: check it with the provider, keep it sealed, use it from now on.
    Returns whether the provider took it (None: it couldn't say right now, so it's saved)."""
    settings: Settings = app_state.env_settings
    if settings.mode != "selfhost":
        raise ApiError(409, "server_key_fixed", "Redlyn Cloud's AI key can't be changed here.")
    if settings.ai_key_secret is None:
        raise ApiError(
            503,
            "server_keys_off",
            "Add AI_KEY_SECRET to the server's settings file first, so it can keep the key.",
        )
    key = key.strip()
    if not (20 <= len(key) <= 512) or not key.isascii() or any(c.isspace() for c in key):
        raise ApiError(422, "bad_api_key", "That doesn't look like an API key. Paste it again.")
    checker = app_state.ai_for_key(provider, key)
    try:
        accepted = checker.check_key()
    finally:
        checker.close()
    if accepted is False:
        raise ApiError(422, "bad_api_key", "The provider turned that key down.")

    now = utcnow()
    row = row_of(db) or ServerAiKey(id=ROW_ID)
    row.provider = provider
    row.key_ciphertext = _seal(settings, provider, key)
    row.added_at = now
    row.added_by = admin.id
    row.checked_at = now if accepted else None
    row.check_ok = True if accepted else None
    db.add(row)
    db.commit()
    _use(app_state, provider, key, since=now)
    log.info("An admin replaced this server's AI key from the app (%s).", provider)
    return accepted


def remove_key(app_state: Any, db: Session) -> None:
    """DELETE /api/ai/server-key: back to the settings file's key, if it has one."""
    row = row_of(db)
    if row is not None:
        db.delete(row)
        db.commit()
    _use_settings_file(app_state)


def check_key(app_state: Any, db: Session) -> bool | None:
    """POST /api/ai/server-key/check: ask the provider about the key in use. Costs nothing."""
    if app_state.settings.selected_ai_provider is None:
        raise ApiError(409, "no_server_key", "This server has no AI key to check.")
    result = app_state.ai.check_key()
    if result is not None:
        row = row_of(db) or ServerAiKey(id=ROW_ID)
        row.checked_at = utcnow()
        row.check_ok = result
        db.add(row)
        db.commit()
    return result


# --- Does it work? ------------------------------------------------------------------------------


def key_status(app_state: Any, db: Session) -> tuple[str, datetime | None]:
    """working | rejected | unchecked, and when that was last seen, for the key in use now."""
    settings: Settings = app_state.settings
    provider = settings.selected_ai_provider
    if provider is None:
        return "unchecked", None
    since: datetime = app_state.server_key_since
    seen: list[tuple[datetime, bool]] = []
    row = row_of(db)
    checked = row is not None and row.checked_at is not None and row.check_ok is not None
    if checked and row.checked_at >= since:  # type: ignore[union-attr, operator]
        seen.append((row.checked_at, row.check_ok))  # type: ignore[union-attr, arg-type]
    call = db.scalar(
        select(AiRequest)
        .join(AiChoice, AiChoice.user_id == AiRequest.user_id)
        .where(
            AiChoice.choice == "redlyn",
            AiChoice.consented_at.is_not(None),
            AiRequest.created_at >= AiChoice.consented_at,
            AiRequest.created_at >= since,
            AiRequest.provider == provider,
            or_(AiRequest.ok.is_(True), AiRequest.error.like("bad_api_key%")),
        )
        .order_by(AiRequest.created_at.desc(), AiRequest.id.desc())
        .limit(1)
    )
    if call is not None:
        seen.append((call.created_at, call.ok))
    if not seen:
        return "unchecked", None
    at, ok = max(seen, key=lambda item: item[0])
    return ("working" if ok else "rejected"), at


def describe(app_state: Any, db: Session, user: User) -> dict[str, Any] | None:
    """The page's "This server's key" section: admins on a self-hosted server only."""
    env: Settings = app_state.env_settings
    if not user.is_admin or env.mode != "selfhost":
        return None
    settings: Settings = app_state.settings
    row = row_of(db)
    from_app = row is not None and bool(row.key_ciphertext) and app_state.ai is not app_state.env_ai
    provider = settings.selected_ai_provider
    status, seen_at = key_status(app_state, db)
    return {
        "canReplace": can_replace(env),
        "provider": provider,
        "source": ("app" if from_app else "settings_file") if provider else None,
        "addedAt": format_utc(row.added_at) if from_app and row and row.added_at else None,
        "status": status,
        "checkedAt": format_utc(seen_at) if seen_at else None,
    }
