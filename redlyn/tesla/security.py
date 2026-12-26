"""Credential encryption and signed, user-bound OAuth state. No credentials in logs."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from threading import RLock

from cryptography.fernet import Fernet, InvalidToken

from ..core.config import Settings
from ..core.errors import ApiError

# The server is one process (core/db.py). Serialize refresh, callback, polling and disconnect
# for each user, without holding SQLite's writer lock while waiting on Tesla. Stripes bound memory.
_LOCKS = [RLock() for _ in range(64)]


def account_lock(user_id: str) -> RLock:
    return _LOCKS[int(hashlib.sha256(user_id.encode()).hexdigest(), 16) % len(_LOCKS)]


def require_enabled(settings: Settings) -> None:
    if not settings.tesla_enabled:
        raise ApiError(503, "tesla_disabled", "Tesla isn't configured on this server.")


def encrypt(settings: Settings, user_id: str, kind: str, value: str) -> str:
    payload = json.dumps([user_id, kind, value]).encode()
    return Fernet(settings.tesla_token_key.encode()).encrypt(payload).decode()


def decrypt(settings: Settings, user_id: str, kind: str, value: str) -> str:
    try:
        payload = Fernet(settings.tesla_token_key.encode()).decrypt(value.encode())
        owner, purpose, token = json.loads(payload)
        if owner != user_id or purpose != kind or not isinstance(token, str):
            raise ValueError
        return token
    except (InvalidToken, ValueError, TypeError, AttributeError):
        raise ApiError(
            503, "tesla_key_error", "Tesla credentials couldn't be read. Check TESLA_TOKEN_KEY."
        ) from None


def sign_state(settings: Settings, user_id: str) -> str:
    payload = f"{user_id}.{secrets.token_urlsafe(32)}"
    return f"{payload}.{_signature(settings, payload)}"


def state_user(settings: Settings, state: str) -> str:
    payload, _, signature = state.rpartition(".")
    if not signature or not hmac.compare_digest(
        signature.encode(), _signature(settings, payload).encode()
    ):
        raise invalid_state()
    return payload.partition(".")[0]


def _signature(settings: Settings, payload: str) -> str:
    # Domain separation from the encryption key (which never leaves this process).
    key = hmac.digest(settings.tesla_token_key.encode(), b"redlyn-tesla-state-v1", "sha256")
    return (
        base64.urlsafe_b64encode(hmac.digest(key, payload.encode(), "sha256")).decode().rstrip("=")
    )


def invalid_state() -> ApiError:
    return ApiError(
        400, "tesla_invalid_state", "This Tesla sign-in expired. Start again in Redlyn."
    )
