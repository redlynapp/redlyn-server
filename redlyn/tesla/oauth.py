"""Single-use, device-bound OAuth state and PKCE. All secrets stay on the server.

1. GET /api/tesla/connect (the app, signed in): a signed state bound to this account, a PKCE
   verifier, and the device that asked. The app opens the URL in ASWebAuthenticationSession.
2. GET /api/tesla/callback (Tesla's redirect, the browser, no sign-in): checks the state,
   parks the code, and redirects to redlyn://tesla/done?handoff=..., which the sheet catches.
3. POST /api/tesla/finish (the same device, signed in, with the handoff): exchanges the code.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import timedelta
from urllib.parse import urlencode

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.config import Settings
from ..core.deps import Auth
from ..core.errors import ApiError
from ..core.http import Http
from ..core.security import hash_token
from ..core.timestamps import utcnow
from ..models import Device, TeslaAccount, User
from .client import AUTHORIZE_URL, SCOPES, Tesla
from .security import account_lock, decrypt, encrypt, invalid_state, sign_state, state_user
from .vehicles import account_for, discover


def begin(db: Session, auth: Auth, settings: Settings) -> str:
    with account_lock(auth.user.id):
        account = account_for(db, auth.user.id)
        if account and account.refresh_token:
            raise ApiError(
                409, "tesla_already_connected", "Disconnect Tesla before connecting again."
            )
        if account is None:
            account = TeslaAccount(user_id=auth.user.id)
            db.add(account)
        state = sign_state(settings, auth.user.id)
        verifier = secrets.token_urlsafe(48)
        account.state_hash = hash_token(state)
        account.verifier = encrypt(settings, auth.user.id, "pkce", verifier)
        account.state_expires_at = utcnow() + timedelta(minutes=10)
        account.device_id = auth.device.id
        account.handoff_hash = account.auth_code = None  # a new start replaces an unfinished one
        db.commit()
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )
        # https://developer.tesla.com/docs/fleet-api/authentication/third-party-tokens
        return (
            AUTHORIZE_URL
            + "?"
            + urlencode(
                {
                    "client_id": settings.tesla_client_id,
                    "redirect_uri": settings.tesla_callback_url,
                    "response_type": "code",
                    "scope": SCOPES,
                    "state": state,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "require_requested_scopes": "true",
                }
            )
        )


APP_RETURN = "redlyn://tesla/done"
"""Where the callback sends the browser: the app's own scheme, which ASWebAuthenticationSession
catches (an https address would need an associated domain, which a self-hosted server can't
have). It carries no token, code or state; only a one-time handoff value, or an error code."""
HANDOFF_MINUTES = 10


def app_return(**params: str) -> str:
    return APP_RETURN + "?" + urlencode(params)


def receive(
    db: Session, settings: Settings, state: str, code: str | None, error: str | None
) -> str:
    """Tesla's redirect, with no sign-in (it's the browser). Park the code for the device that
    started the link and return the app address to send the browser to.

    Nothing is linked here. Whoever's browser signs in at Tesla, only the starting device, with
    its own bearer token AND the handoff value this redirect hands to its sign-in sheet, can
    finish (finish). A sign-in link sent to someone else can't tie their Tesla to the sender.
    """
    user_id = state_user(settings, state)
    with account_lock(user_id):
        now = utcnow()
        account = account_for(db, user_id)
        if (
            not account
            or not account.state_hash
            or not account.verifier
            or not account.state_expires_at
            or account.state_expires_at <= now
            or not hmac.compare_digest(account.state_hash, hash_token(state))
        ):
            raise invalid_state()
        user = db.scalar(select(User).where(User.id == user_id, User.disabled_at.is_(None)))
        device = db.scalar(
            select(Device).where(
                Device.user_id == user_id,
                Device.id == account.device_id,
                Device.revoked_at.is_(None),
            )
        )
        if user is None or device is None:
            raise invalid_state()
        account.state_hash = None  # one use
        if error or not code:
            _clear_pending(account)
            account.last_error = (
                "Tesla sign-in was cancelled." if error else "Tesla didn't return a sign-in code."
            )
            db.commit()
            raise ApiError(400, "tesla_access_denied", account.last_error)
        handoff = secrets.token_urlsafe(32)
        account.handoff_hash = hash_token(handoff)
        account.auth_code = encrypt(settings, user_id, "code", code)
        account.state_expires_at = now + timedelta(minutes=HANDOFF_MINUTES)
        db.commit()
        return handoff


def finish(db: Session, http: Http, settings: Settings, auth: Auth, handoff: str) -> None:
    """The app's sheet caught the redirect: the device that started the link swaps the parked
    code for Tesla tokens, which the server keeps encrypted."""
    user_id = auth.user.id
    with account_lock(user_id):
        now = utcnow()
        account = account_for(db, user_id)
        if (
            not account
            or not account.handoff_hash
            or not account.auth_code
            or not account.verifier
            or not account.state_expires_at
            or account.state_expires_at <= now
            or account.device_id != auth.device.id
            or not hmac.compare_digest(account.handoff_hash, hash_token(handoff))
        ):
            raise invalid_state()
        device = db.scalar(
            select(Device).where(
                Device.user_id == user_id, Device.id == auth.device.id, Device.revoked_at.is_(None)
            )
        )
        if device is None:
            raise invalid_state()
        verifier = decrypt(settings, user_id, "pkce", account.verifier)
        code = decrypt(settings, user_id, "code", account.auth_code)
        _clear_pending(account)
        db.commit()  # consumed before exchanging; replay cannot make a second request
        tesla = Tesla(db, http, settings, account, now)
        try:
            tesla.exchange(code, verifier)
        except ApiError as exc:
            account.last_error = exc.message
            db.commit()
            raise
        try:
            discover(tesla)
        except ApiError as exc:
            # The connection succeeded even if listing cars failed. GET /vehicles retries it.
            account.last_error = exc.message
            db.commit()


def _clear_pending(account: TeslaAccount) -> None:
    account.state_hash = account.verifier = account.device_id = None
    account.handoff_hash = account.auth_code = None
    account.state_expires_at = None
