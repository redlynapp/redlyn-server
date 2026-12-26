"""/mcp: the Claude connector, a remote MCP server over Streamable HTTP (docs/API.md, "Claude
connector").

Every request is checked here before the MCP SDK sees it:
1. An Origin header, if present, must be this server, claude.ai or claude.com (MCP spec: guard
   against DNS rebinding from a browser).
2. Only POST is served. The server is stateless and read-only, so it never opens a server-to-
   client stream: GET and DELETE get 405, as the Streamable HTTP spec allows.
3. A valid OAuth access token for this server's /mcp. Without one: 401 with
   `WWW-Authenticate: Bearer resource_metadata="<PUBLIC_URL>/.well-known/oauth-protected-resource"`,
   which is what starts Claude's sign-in. A named assistant's own key (rlya_...) also gets in, but
   its only tool is assistant_status.
Then the token's user id goes on the request scope, where the tools read it.

The SDK runs stateless with plain JSON responses: no sessions to lose on a restart, nothing kept
in memory between calls.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, FastAPI
from fastapi.concurrency import run_in_threadpool
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.transport_security import TransportSecuritySettings
from starlette.authentication import AuthCredentials
from starlette.datastructures import Headers
from starlette.types import Receive, Scope, Send

from ..assistants import service as assistants
from ..assistants.router import STATUS_READS
from ..core.config import Settings
from ..core.security import hash_token
from ..oauth import service as oauth
from .server import ASSISTANT_ID_KEY, USER_ID_KEY, build_server

# One line per request at INFO from the SDK is noise in the server log; keep its warnings.
logging.getLogger("mcp").setLevel(logging.WARNING)

# Browsers that may call /mcp directly (Claude's web app). Requests from servers carry no Origin.
CLAUDE_ORIGINS = ("https://claude.ai", "https://claude.com")
READ = oauth.SCOPE_READ
ASSISTANT_SCOPE = "assistant_status"


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    server = build_server(app.state.sessionmaker, app.state.settings.public_url)
    # Builds the SDK's session manager; the Starlette app it returns isn't used (requests come
    # through McpEndpoint below, after the token check).
    server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        # Host checking is the SDK's DNS-rebinding guard for unauthenticated local servers.
        # /mcp always needs a bearer token, and behind proxies the Host header varies, so the
        # Origin check in McpEndpoint is the guard here instead.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    app.state.mcp_session_manager = server.session_manager
    async with server.session_manager.run():
        yield


router = APIRouter(tags=["mcp"], lifespan=_lifespan)


class McpEndpoint:
    """The ASGI app behind /mcp."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        app = scope["app"]
        settings: Settings = app.state.settings
        headers = Headers(scope=scope)

        origin = headers.get("origin")
        if origin and not _origin_allowed(origin, settings):
            await _json(
                send, 403, {"error": "forbidden", "message": "That origin can't call /mcp."}
            )
            return

        if scope["method"] != "POST":  # the route already only admits POST; belt and braces
            await _json(
                send,
                405,
                {"error": "method_not_allowed", "message": "This connector answers POST only."},
                {"Allow": "POST"},
            )
            return

        token = _bearer(headers.get("authorization"))
        if token is None:
            await _unauthorized(send, settings, None)
            return
        if assistants.is_assistant_key(token):
            await self._as_assistant(app, settings, scope, receive, send, token)
            return
        access = await run_in_threadpool(_verify, app, settings, token)
        if access is None:
            await _unauthorized(send, settings, "The access token is expired, revoked or wrong.")
            return
        if READ not in access.scopes:
            await _json(
                send,
                403,
                {"error": "insufficient_scope", "message": "This token can't read Redlyn data."},
                {"WWW-Authenticate": f'Bearer error="insufficient_scope", scope="{READ}"'},
            )
            return

        # Who this request speaks for. The tools read USER_ID_KEY; the SDK's own helpers (which
        # bind request state to a principal) read the user and the context variable.
        user = AuthenticatedUser(
            AccessToken(
                token=hash_token(token),  # the SDK never needs the token itself
                client_id=access.client_id,
                scopes=list(access.scopes),
                expires_at=int(access.expires_at.timestamp()),
                resource=access.resource,
                subject=access.user_id,
            )
        )
        scope[USER_ID_KEY] = access.user_id
        scope["user"] = user
        scope["auth"] = AuthCredentials(list(access.scopes))
        reset = auth_context_var.set(user)
        try:
            await app.state.mcp_session_manager.handle_request(scope, receive, send)
        finally:
            auth_context_var.reset(reset)

    async def _as_assistant(
        self, app: Any, settings: Settings, scope: Scope, receive: Receive, send: Send, key: str
    ) -> None:
        found = await run_in_threadpool(_verify_assistant, app, key)
        if found is None:
            await _unauthorized(send, settings, "That assistant key isn't right.")
            return
        app.state.limiter.hit(STATUS_READS, found.assistant_id)
        user = AuthenticatedUser(
            AccessToken(
                token=hash_token(key),
                client_id=f"assistant:{found.assistant_id}",
                scopes=[ASSISTANT_SCOPE],
                subject=found.user_id,
            )
        )
        scope[USER_ID_KEY] = found.user_id
        scope[ASSISTANT_ID_KEY] = found.assistant_id
        scope["user"] = user
        scope["auth"] = AuthCredentials([ASSISTANT_SCOPE])
        reset = auth_context_var.set(user)
        try:
            await app.state.mcp_session_manager.handle_request(scope, receive, send)
        finally:
            auth_context_var.reset(reset)


# POST only: Starlette answers anything else with 405 and `Allow: POST` (the error handler
# keeps the header), before the endpoint runs.
router.add_route("/mcp", McpEndpoint(), methods=["POST"], include_in_schema=False)


@dataclass(frozen=True)
class _AssistantCaller:
    assistant_id: str
    user_id: str


def _verify_assistant(app: Any, key: str) -> _AssistantCaller | None:
    with app.state.sessionmaker() as db:
        found = assistants.verify(db, key)
        return _AssistantCaller(found[0].id, found[1].id) if found is not None else None


def _verify(app: Any, settings: Settings, token: str) -> oauth.ConnectorAccess | None:
    with app.state.sessionmaker() as db:
        return oauth.verify_access_token(db, settings, token)


def _bearer(header: str | None) -> str | None:
    scheme, _, value = (header or "").partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        return None
    return value.strip()


def _origin_allowed(origin: str, settings: Settings) -> bool:
    own = urlsplit(settings.public_url)
    allowed = {f"{own.scheme}://{own.netloc}".lower(), *CLAUDE_ORIGINS}
    return origin.rstrip("/").lower() in allowed


async def _unauthorized(send: Send, settings: Settings, problem: str | None) -> None:
    metadata = oauth.resource_metadata_url(settings)
    if problem is None:
        # RFC 6750 3.1: no error code when the request had no credentials at all.
        challenge = f'Bearer resource_metadata="{metadata}"'
        body = {"error": "unauthorized", "message": "Sign in to Redlyn to use this connector."}
    else:
        challenge = (
            f'Bearer error="invalid_token", error_description="{problem}", '
            f'resource_metadata="{metadata}"'
        )
        body = {"error": "invalid_token", "error_description": problem, "message": problem}
    await _json(send, 401, body, {"WWW-Authenticate": challenge})


async def _json(
    send: Send, status: int, body: dict[str, Any], headers: dict[str, str] | None = None
) -> None:
    payload = json.dumps(body).encode()
    raw_headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(payload)).encode()),
        (b"cache-control", b"no-store"),
    ]
    raw_headers.extend(
        (name.lower().encode(), value.encode()) for name, value in (headers or {}).items()
    )
    await send({"type": "http.response.start", "status": status, "headers": raw_headers})
    await send({"type": "http.response.body", "body": payload})
