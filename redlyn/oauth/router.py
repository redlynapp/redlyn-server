"""OAuth 2.1 endpoints for the Claude connector (docs/API.md, "Claude connector").

- GET  /.well-known/oauth-protected-resource[/mcp]   RFC 9728: where /mcp gets its tokens
- GET  /.well-known/oauth-authorization-server       RFC 8414: this server's OAuth endpoints
- POST /oauth/register                               RFC 7591 dynamic client registration
- GET  /oauth/authorize                              the Redlyn sign-in + consent page
- POST /oauth/authorize                              the page's form: sign in, allow or cancel
- POST /oauth/token                                  authorization_code and refresh_token grants
- POST /oauth/revoke                                 RFC 7009

These endpoints speak OAuth, not the app's API: errors are RFC 6749 shaped
({"error", "error_description"}), with a `message` copy so they still read like every other
Redlyn error.
"""

from __future__ import annotations

import base64
import binascii
import json
from typing import Annotated, Any
from urllib.parse import unquote, urlencode, urlsplit

from fastapi import APIRouter, Form, Header, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import select

from ..auth import service as auth_service
from ..auth.router import LOGIN_FAILURES_PER_EMAIL, LOGIN_PER_IP
from ..core.deps import ConfigDep, DbSession, LimiterDep, client_ip
from ..core.errors import ApiError
from ..core.ratelimit import Limit
from ..core.security import burn_password_check, verify_password
from ..models import User
from . import pages, service
from .service import (
    AUTH_METHODS,
    GRANT_TYPES,
    RESOURCE_SCOPES,
    SERVER_SCOPES,
    AuthorizePageError,
    AuthorizeRequest,
    OAuthError,
    RedirectableError,
)

router = APIRouter(tags=["oauth"])

# Registration is open to anyone (that's what DCR is), so cap it per address.
REGISTER_PER_IP = Limit("oauth_register_ip", max_hits=30, window_seconds=3600)
# Client metadata is a few hundred bytes; don't buffer more than this from an anonymous caller.
MAX_REGISTRATION_BYTES = 64 * 1024

_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
_AUTHORIZE_PARAMS = (
    "response_type",
    "client_id",
    "redirect_uri",
    "state",
    "code_challenge",
    "code_challenge_method",
    "scope",
    "resource",
)


# --- Discovery --------------------------------------------------------------------------------


def _protected_resource(settings: ConfigDep) -> dict[str, Any]:
    return {
        "resource": service.resource_url(settings),
        "authorization_servers": [service.issuer(settings)],
        "scopes_supported": list(RESOURCE_SCOPES),
        "bearer_methods_supported": ["header"],
        "resource_name": "Redlyn",
    }


@router.get("/.well-known/oauth-protected-resource")
def protected_resource_metadata(settings: ConfigDep) -> dict[str, Any]:
    return _protected_resource(settings)


@router.get("/.well-known/oauth-protected-resource/mcp")
def protected_resource_metadata_for_mcp(settings: ConfigDep) -> dict[str, Any]:
    """RFC 9728 3.1: clients try the path-suffixed form first when the resource has a path."""
    return _protected_resource(settings)


@router.get("/.well-known/oauth-authorization-server")
def authorization_server_metadata(settings: ConfigDep) -> dict[str, Any]:
    base = service.issuer(settings)
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "revocation_endpoint": f"{base}/oauth/revoke",
        "scopes_supported": list(SERVER_SCOPES),
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": list(GRANT_TYPES),
        "token_endpoint_auth_methods_supported": list(AUTH_METHODS),
        "revocation_endpoint_auth_methods_supported": list(AUTH_METHODS),
        "code_challenge_methods_supported": ["S256"],
        "authorization_response_iss_parameter_supported": True,
        "service_documentation": "https://redlyn.app",
    }


# --- Registration -----------------------------------------------------------------------------


@router.post("/oauth/register", status_code=201)
async def register(
    request: Request, db: DbSession, limiter: LimiterDep, settings: ConfigDep
) -> Response:
    try:
        limiter.hit(REGISTER_PER_IP, client_ip(request))
    except ApiError as error:
        return _oauth_error(OAuthError(error.code, error.message, error.status, error.headers))
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > MAX_REGISTRATION_BYTES:
            return _oauth_error(OAuthError("too_large", "The client metadata is too large.", 413))
    try:
        metadata = json.loads(raw) if raw else None
    except (ValueError, UnicodeDecodeError):
        return _oauth_error(
            OAuthError("invalid_client_metadata", "The request body isn't valid JSON.")
        )
    try:
        registered = await run_in_threadpool(service.register_client, db, metadata, settings)
    except OAuthError as error:
        return _oauth_error(error)

    client = registered.client
    body: dict[str, Any] = {
        "client_id": client.client_id,
        "client_id_issued_at": int(client.created_at.timestamp()),
        "redirect_uris": client.redirect_uris,
        "grant_types": client.grant_types,
        "response_types": ["code"],
        "token_endpoint_auth_method": client.token_endpoint_auth_method,
        "scope": " ".join(SERVER_SCOPES),
    }
    if client.client_name:
        body["client_name"] = client.client_name
    if registered.client_secret:
        body["client_secret"] = registered.client_secret
        body["client_secret_expires_at"] = 0  # never
    return JSONResponse(body, status_code=201, headers=_NO_STORE)


# --- Authorization (the sign-in page) ---------------------------------------------------------


@router.get("/oauth/authorize", response_class=HTMLResponse)
def authorize_page(request: Request, db: DbSession, settings: ConfigDep) -> Response:
    params = request.query_params
    if any(len(params.getlist(name)) > 1 for name in _AUTHORIZE_PARAMS):
        return _error_page("This sign-in link repeats a setting. Start again from Claude.")
    values = {name: params.get(name) for name in _AUTHORIZE_PARAMS}
    try:
        auth_request = service.check_authorize_request(db, settings, values)
    except AuthorizePageError as error:
        return _error_page(str(error))
    except RedirectableError as error:
        return _redirect_error(error, settings)
    return _consent_page(auth_request, values, settings)


@router.post("/oauth/authorize", response_class=HTMLResponse)
def authorize_submit(
    request: Request,
    db: DbSession,
    settings: ConfigDep,
    limiter: LimiterDep,
    response_type: Annotated[str | None, Form()] = None,
    client_id: Annotated[str | None, Form()] = None,
    redirect_uri: Annotated[str | None, Form()] = None,
    state: Annotated[str | None, Form()] = None,
    code_challenge: Annotated[str | None, Form()] = None,
    code_challenge_method: Annotated[str | None, Form()] = None,
    scope: Annotated[str | None, Form()] = None,
    resource: Annotated[str | None, Form()] = None,
    email: Annotated[str | None, Form()] = None,
    password: Annotated[str | None, Form()] = None,
    decision: Annotated[str | None, Form()] = None,
) -> Response:
    values = {
        "response_type": response_type,
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": code_challenge_method,
        "scope": scope,
        "resource": resource,
    }
    try:
        auth_request = service.check_authorize_request(db, settings, values)
    except AuthorizePageError as error:
        return _error_page(str(error))
    except RedirectableError as error:
        return _redirect_error(error, settings)

    if decision == "deny":
        return _redirect(
            auth_request.redirect_uri,
            {
                "error": "access_denied",
                "error_description": "The Redlyn account owner said no.",
                "state": auth_request.state,
            },
            settings,
        )

    typed_email = (email or "").strip().lower()[:254]

    def again(message: str, status: int, headers: dict[str, str] | None = None) -> Response:
        return _consent_page(
            auth_request,
            values,
            settings,
            email=typed_email,
            error=message,
            status=status,
            extra_headers=headers,
        )

    if decision != "allow":
        return again("Choose Allow or Cancel.", 400)
    if not typed_email or not password or len(password) > 1024:
        return again("Enter your Redlyn email and password.", 400)

    # The same limits as the app's sign-in, sharing its counters: a password guesser gets no
    # extra tries by coming in through the connector.
    try:
        limiter.hit(LOGIN_PER_IP, client_ip(request))
        limiter.check(LOGIN_FAILURES_PER_EMAIL, typed_email)
    except ApiError as error:
        return again(error.message, error.status, error.headers)

    user = db.scalar(select(User).where(User.email == typed_email))
    if user is None:
        burn_password_check(password)
    if user is None or not verify_password(user.password_hash, password):
        limiter.add(LOGIN_FAILURES_PER_EMAIL, typed_email)
        return again("That email and password don't match.", 401)
    # The password checked must still be the account's when the code is issued (a password
    # change racing this sign-in would otherwise leave a code that outlives it).
    checked = user.password_hash
    try:
        auth_service.confirm_still_current(db, user, checked)
    except ApiError as error:
        db.rollback()
        if error.status == 401:
            return again("That email and password don't match.", 401)
        return again("This account is turned off. Ask the server's admin.", 403)

    code = service.issue_code(db, auth_request, user)
    return _redirect(
        auth_request.redirect_uri, {"code": code, "state": auth_request.state}, settings
    )


def _consent_page(
    auth_request: AuthorizeRequest,
    values: dict[str, str | None],
    settings: ConfigDep,
    *,
    email: str = "",
    error: str | None = None,
    status: int = 200,
    extra_headers: dict[str, str] | None = None,
) -> Response:
    hidden = {name: value for name, value in values.items() if value is not None}
    redirect = urlsplit(auth_request.redirect_uri)
    html = pages.authorize_page(
        client_name=auth_request.client.client_name,
        redirect_host=redirect.hostname or auth_request.redirect_uri,
        loopback=service.is_loopback(auth_request.redirect_uri),
        server_host=urlsplit(settings.public_url).netloc or settings.public_url,
        hidden=hidden,
        email=email,
        error=error,
    )
    # Browsers apply form-action to the redirect after the form posts, so the app's callback
    # origin has to be allowed too.
    form_targets = f"'self' {redirect.scheme}://{redirect.netloc}"
    headers = {**_page_headers(form_targets), **(extra_headers or {})}
    return HTMLResponse(html, status_code=status, headers=headers)


def _error_page(message: str) -> Response:
    return HTMLResponse(pages.error_page(message), status_code=400, headers=_page_headers("'none'"))


def _page_headers(form_action: str) -> dict[str, str]:
    return pages.page_headers(form_action)


def _redirect(redirect_uri: str, params: dict[str, str | None], settings: ConfigDep) -> Response:
    query = {name: value for name, value in params.items() if value is not None}
    query["iss"] = service.issuer(settings)  # RFC 9207: which server answered
    joiner = "&" if urlsplit(redirect_uri).query else "?"
    # 303 so the browser follows with a GET (a 307 would re-POST the password to the app).
    return RedirectResponse(
        redirect_uri + joiner + urlencode(query),
        status_code=303,
        headers={**_NO_STORE, "Referrer-Policy": "no-referrer"},
    )


def _redirect_error(error: RedirectableError, settings: ConfigDep) -> Response:
    return _redirect(
        error.redirect_uri,
        {"error": error.error, "error_description": error.description, "state": error.state},
        settings,
    )


# --- Tokens -----------------------------------------------------------------------------------


@router.post("/oauth/token")
def token(
    db: DbSession,
    settings: ConfigDep,
    authorization: Annotated[str | None, Header()] = None,
    grant_type: Annotated[str | None, Form()] = None,
    code: Annotated[str | None, Form()] = None,
    redirect_uri: Annotated[str | None, Form()] = None,
    code_verifier: Annotated[str | None, Form()] = None,
    refresh_token: Annotated[str | None, Form()] = None,
    scope: Annotated[str | None, Form()] = None,
    resource: Annotated[str | None, Form()] = None,
    client_id: Annotated[str | None, Form()] = None,
    client_secret: Annotated[str | None, Form()] = None,
) -> Response:
    try:
        client = service.authenticate_client(
            db,
            form_client_id=client_id,
            form_client_secret=client_secret,
            basic=_basic_credentials(authorization),
        )
        if grant_type == "authorization_code":
            tokens = service.exchange_code(
                db,
                settings,
                client,
                code=code,
                redirect_uri=redirect_uri,
                code_verifier=code_verifier,
                resource=resource,
            )
        elif grant_type == "refresh_token":
            tokens = service.refresh(
                db, settings, client, refresh_token=refresh_token, scope=scope, resource=resource
            )
        elif not grant_type:
            raise OAuthError(
                "invalid_request",
                "grant_type is required. Send the form as application/x-www-form-urlencoded.",
            )
        else:
            raise OAuthError("unsupported_grant_type", f"grant_type {grant_type} isn't supported.")
    except OAuthError as error:
        return _oauth_error(error)

    body: dict[str, Any] = {
        "access_token": tokens.access_token,
        "token_type": "Bearer",
        "expires_in": tokens.expires_in,
        "scope": tokens.scope,
    }
    if tokens.refresh_token:
        body["refresh_token"] = tokens.refresh_token
    return JSONResponse(body, headers=_NO_STORE)


@router.post("/oauth/revoke")
def revoke(
    db: DbSession,
    authorization: Annotated[str | None, Header()] = None,
    token: Annotated[str | None, Form()] = None,
    token_type_hint: Annotated[str | None, Form()] = None,
    client_id: Annotated[str | None, Form()] = None,
    client_secret: Annotated[str | None, Form()] = None,
) -> Response:
    del token_type_hint  # every token is looked up the same way
    try:
        client = service.authenticate_client(
            db,
            form_client_id=client_id,
            form_client_secret=client_secret,
            basic=_basic_credentials(authorization),
        )
        if not token:
            raise OAuthError("invalid_request", "token is required.")
    except OAuthError as error:
        return _oauth_error(error)
    service.revoke_token(db, client, token)
    return Response(status_code=200, headers=_NO_STORE)


def _basic_credentials(header: str | None) -> tuple[str, str] | None:
    """client_secret_basic (RFC 6749 2.3.1): both halves are form-urlencoded before base64."""
    if not header:
        return None
    scheme, _, encoded = header.partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(encoded.strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        raise OAuthError(
            "invalid_client",
            "The Basic credentials can't be read.",
            401,
            {"WWW-Authenticate": 'Basic realm="redlyn"'},
        ) from None
    client_id, sep, secret = decoded.partition(":")
    if not sep:
        raise OAuthError(
            "invalid_client",
            "The Basic credentials can't be read.",
            401,
            {"WWW-Authenticate": 'Basic realm="redlyn"'},
        )
    return unquote(client_id.replace("+", " ")), unquote(secret.replace("+", " "))


def _oauth_error(error: OAuthError) -> JSONResponse:
    return JSONResponse(
        {
            "error": error.error,
            "error_description": error.description,
            "message": error.description,
        },
        status_code=error.status,
        headers={**_NO_STORE, **error.headers},
    )
