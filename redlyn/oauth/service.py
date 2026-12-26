"""OAuth 2.1 for the Claude connector: clients, authorization codes and tokens.

What Claude's custom connectors do (https://claude.com/docs/connectors/building/authentication):
- a request to /mcp without a token gets 401 with `WWW-Authenticate: Bearer resource_metadata=...`;
- Claude reads the protected resource metadata (RFC 9728), then this server's authorization
  server metadata (RFC 8414), registers itself (RFC 7591, as a public client: no secret),
- sends the person to /oauth/authorize with PKCE (S256) and `resource` (RFC 8707) set to the
  /mcp URL, and swaps the code at /oauth/token (form-encoded), refreshing the same way.

Rules this module enforces:
- codes live 5 minutes and work once; a second use revokes every token the code produced;
- access tokens live 1 hour, refresh tokens 30 days, and refresh tokens rotate: presenting a
  spent (or revoked) refresh token revokes its whole family (everything from one sign-in);
- every code and token is stored only as a SHA-256 hash;
- a token is bound to one user, one client and the /mcp resource, and stops working the moment
  the user is turned off.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from ..core.config import Settings
from ..core.security import hash_token, new_token
from ..core.timestamps import utcnow
from ..models import OAuthClient, OAuthCode, OAuthToken, User

ACCESS_TOKEN_TTL = timedelta(hours=1)
REFRESH_TOKEN_TTL = timedelta(days=30)
CODE_TTL = timedelta(minutes=5)
# last_used_at is a hint for Settings -> Connections, not an audit log: write it at most this often.
LAST_USED_RESOLUTION = timedelta(minutes=5)

SCOPE_READ = "read"
OFFLINE_ACCESS = "offline_access"
# What /mcp offers. Unknown scopes in a request are ignored rather than refused (RFC 6749 3.3
# lets the server grant less than asked); the response always says what was granted.
RESOURCE_SCOPES = (SCOPE_READ,)
SERVER_SCOPES = (SCOPE_READ, OFFLINE_ACCESS)

AUTH_METHODS = ("none", "client_secret_post", "client_secret_basic")
GRANT_TYPES = ("authorization_code", "refresh_token")

# Prefixes make a leaked token recognizable (and greppable by secret scanners).
ACCESS_PREFIX = "rlat_"
REFRESH_PREFIX = "rlrt_"

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# Where Claude's custom connectors send people back after they allow access. Anyone can register
# a client (RFC 7591) and name it "Claude", so only these return addresses (plus loopback ones,
# for Claude Code on the person's own computer, and any the server's owner adds with
# OAUTH_REDIRECT_URIS) may be registered: a code can never be sent to a stranger's site.
CLAUDE_REDIRECT_URIS = (
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
)
MAX_REDIRECT_URIS = 10
MAX_URI_LENGTH = 2000
# RFC 7636 4.1: 43-128 characters from the unreserved set.
_PKCE_VALUE = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")


# --- Errors -----------------------------------------------------------------------------------


class OAuthError(Exception):
    """An RFC 6749 error. The router sends {"error", "error_description", "message"}."""

    def __init__(
        self, error: str, description: str, status: int = 400, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(description)
        self.error = error
        self.description = description
        self.status = status
        self.headers = headers or {}


def invalid_grant(description: str) -> OAuthError:
    return OAuthError("invalid_grant", description)


# --- URLs -------------------------------------------------------------------------------------


def issuer(settings: Settings) -> str:
    return settings.public_url


def resource_url(settings: Settings) -> str:
    """The connector URL people paste into Claude, and the audience of every access token."""
    return f"{settings.public_url}/mcp"


def resource_metadata_url(settings: Settings) -> str:
    return f"{settings.public_url}/.well-known/oauth-protected-resource"


def same_resource(a: str, b: str) -> bool:
    """Compare two resource URLs the way RFC 8707 audiences should be: scheme and host ignore
    case, a default port is the same as none, and a trailing slash doesn't matter."""
    return _normalize_url(a) == _normalize_url(b)


def _normalize_url(url: str) -> tuple[str, str, int | None, str, str] | None:
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if port == {"https": 443, "http": 80}.get(scheme):
        port = None
    return (scheme, (parts.hostname or "").lower(), port, parts.path.rstrip("/"), parts.query)


# --- Clients (RFC 7591) -----------------------------------------------------------------------


@dataclass(frozen=True)
class RegisteredClient:
    client: OAuthClient
    client_secret: str | None  # only shown once, at registration


def redirect_uri_problem(uri: object) -> str | None:
    """Why a redirect URI can't be registered, or None if it's fine.

    Allowed: https URLs, and http on a loopback address (Claude Code's local callback,
    RFC 8252 7.3). No fragments, no user info, nothing else (no custom schemes, no javascript:).
    """
    if not isinstance(uri, str) or not uri:
        return "Each redirect URI must be a non-empty string."
    if len(uri) > MAX_URI_LENGTH:
        return "A redirect URI is too long."
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in uri):
        return "A redirect URI can't contain spaces or control characters."
    try:
        parts = urlsplit(uri)
        parts.port  # noqa: B018 (raises ValueError for a bad port)
    except ValueError:
        return f"{uri} isn't a valid URL."
    if parts.fragment or "#" in uri:
        return "A redirect URI can't have a fragment (#...)."
    if not parts.hostname or "@" in parts.netloc:
        return f"{uri} needs a host and can't carry a user name or password."
    if parts.scheme == "https":
        return None
    if parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS:
        return None
    return f"{uri} must use https (http is only allowed for localhost callbacks)."


def redirect_uri_trusted(uri: str, settings: Settings) -> bool:
    """Whether a (well-formed) redirect URI goes somewhere this server will send codes."""
    return is_loopback(uri) or uri in CLAUDE_REDIRECT_URIS or uri in settings.oauth_redirect_uris


def is_loopback(uri: str) -> bool:
    parts = urlsplit(uri)
    return parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS


def redirect_uri_allowed(requested: str, registered: list[str]) -> bool:
    """Exact match, except that a loopback callback may use any port (RFC 8252 7.3; Claude Code
    picks a new port each session). Scheme, host, path and query must still match exactly."""
    if requested in registered:
        return True
    if redirect_uri_problem(requested) is not None or not is_loopback(requested):
        return False
    wanted = urlsplit(requested)
    for uri in registered:
        if not is_loopback(uri):
            continue
        have = urlsplit(uri)
        if (have.hostname, have.path, have.query) == (wanted.hostname, wanted.path, wanted.query):
            return True
    return False


def register_client(db: Session, metadata: object, settings: Settings) -> RegisteredClient:
    """Dynamic client registration. Raises OAuthError with RFC 7591 codes."""
    if not isinstance(metadata, dict):
        raise OAuthError("invalid_client_metadata", "Send the client metadata as a JSON object.")

    redirect_uris = metadata.get("redirect_uris")
    if not isinstance(redirect_uris, list) or not redirect_uris:
        raise OAuthError("invalid_redirect_uri", "redirect_uris must list at least one URL.")
    if len(redirect_uris) > MAX_REDIRECT_URIS:
        raise OAuthError(
            "invalid_redirect_uri", f"Register at most {MAX_REDIRECT_URIS} redirect URIs."
        )
    for uri in redirect_uris:
        problem = redirect_uri_problem(uri)
        if problem:
            raise OAuthError("invalid_redirect_uri", problem)
        if not redirect_uri_trusted(uri, settings):
            raise OAuthError(
                "invalid_redirect_uri",
                f"{uri} isn't Claude's connector callback. This server only connects to Claude "
                "(and to apps on your own computer); its owner can allow others with "
                "OAUTH_REDIRECT_URIS.",
            )

    # RFC 7591 2: the default is client_secret_basic. Claude asks for "none" (a public client).
    auth_method = metadata.get("token_endpoint_auth_method", "client_secret_basic")
    if auth_method not in AUTH_METHODS:
        raise OAuthError(
            "invalid_client_metadata",
            "token_endpoint_auth_method must be none, client_secret_post or client_secret_basic.",
        )

    # RFC 7591's default is authorization_code alone, which would make a client that leaves the
    # field out sign in again every hour. Refresh tokens only ever go to the client that got the
    # code, so defaulting to both costs nothing.
    grant_types = metadata.get("grant_types", list(GRANT_TYPES))
    if (
        not isinstance(grant_types, list)
        or not grant_types
        or any(grant not in GRANT_TYPES for grant in grant_types)
        or "authorization_code" not in grant_types
    ):
        raise OAuthError(
            "invalid_client_metadata",
            "grant_types must include authorization_code, and may add refresh_token.",
        )

    response_types = metadata.get("response_types", ["code"])
    if response_types != ["code"]:
        raise OAuthError("invalid_client_metadata", 'response_types must be ["code"].')

    client_name = metadata.get("client_name")
    if client_name is not None and not isinstance(client_name, str):
        raise OAuthError("invalid_client_metadata", "client_name must be a string.")
    client_name = _clean_name(client_name)

    secret = None if auth_method == "none" else new_token()
    client = OAuthClient(
        client_id=str(uuid.uuid4()),
        client_secret_hash=hash_token(secret) if secret else None,
        client_name=client_name,
        redirect_uris=list(dict.fromkeys(redirect_uris)),
        grant_types=list(dict.fromkeys(grant_types)),
        token_endpoint_auth_method=auth_method,
        created_at=utcnow(),
    )
    db.add(client)
    db.commit()
    return RegisteredClient(client=client, client_secret=secret)


def _clean_name(name: str | None) -> str | None:
    if name is None:
        return None
    # Shown on the consent page: keep it one short line of printable text.
    cleaned = "".join(ch for ch in name if ch.isprintable()).strip()[:200]
    return cleaned or None


def get_client(db: Session, client_id: str | None) -> OAuthClient | None:
    if not client_id or len(client_id) > 64:
        return None
    return db.get(OAuthClient, client_id)


def authenticate_client(
    db: Session,
    *,
    form_client_id: str | None,
    form_client_secret: str | None,
    basic: tuple[str, str] | None,
) -> OAuthClient:
    """Who is calling the token or revoke endpoint. Raises 401 invalid_client."""
    if basic is not None:
        client_id, secret = basic
        if form_client_id and form_client_id != client_id:
            raise _invalid_client(basic=True)
    else:
        client_id, secret = form_client_id, form_client_secret

    client = get_client(db, client_id)
    if client is None:
        raise _invalid_client(basic=basic is not None)
    if client.token_endpoint_auth_method == "none":
        return client  # a public client: PKCE stands in for the secret
    if not secret or client.client_secret_hash is None:
        raise _invalid_client(basic=basic is not None)
    if not hmac.compare_digest(hash_token(secret), client.client_secret_hash):
        raise _invalid_client(basic=basic is not None)
    return client


def _invalid_client(*, basic: bool) -> OAuthError:
    headers = {"WWW-Authenticate": 'Basic realm="redlyn"'} if basic else None
    return OAuthError("invalid_client", "Unknown client or wrong client secret.", 401, headers)


# --- Authorization requests -------------------------------------------------------------------


@dataclass(frozen=True)
class AuthorizeRequest:
    """A checked /oauth/authorize request."""

    client: OAuthClient
    redirect_uri: str
    state: str | None
    code_challenge: str
    scope: str
    resource: str


class RedirectableError(Exception):
    """A bad authorize request that can safely go back to the (already checked) redirect URI."""

    def __init__(self, redirect_uri: str, error: str, description: str, state: str | None) -> None:
        super().__init__(description)
        self.redirect_uri = redirect_uri
        self.error = error
        self.description = description
        self.state = state


class AuthorizePageError(Exception):
    """A bad authorize request that must not redirect anywhere (unknown client or bad redirect
    URI): show a plain page instead, so the server can't be used as an open redirector."""


def check_authorize_request(
    db: Session, settings: Settings, params: dict[str, str | None]
) -> AuthorizeRequest:
    client = get_client(db, params.get("client_id"))
    if client is None:
        raise AuthorizePageError(
            "This sign-in link doesn't come from a connected app. Start again from Claude."
        )
    redirect_uri = params.get("redirect_uri")
    if (
        not redirect_uri
        or not redirect_uri_allowed(redirect_uri, client.redirect_uris)
        or not redirect_uri_trusted(redirect_uri, settings)  # a client registered before
    ):
        raise AuthorizePageError(
            "This sign-in link has a return address the app didn't register. "
            "Start again from Claude."
        )

    state = params.get("state")
    if state is not None and len(state) > 2000:
        raise AuthorizePageError("This sign-in link is too long. Start again from Claude.")

    def fail(error: str, description: str) -> RedirectableError:
        return RedirectableError(redirect_uri, error, description, state)

    if params.get("response_type") != "code":
        raise fail("unsupported_response_type", "response_type must be code.")
    challenge = params.get("code_challenge")
    if not challenge:
        raise fail("invalid_request", "code_challenge is required (PKCE).")
    if params.get("code_challenge_method") != "S256":
        raise fail("invalid_request", "code_challenge_method must be S256.")
    if not _PKCE_VALUE.match(challenge):
        raise fail("invalid_request", "code_challenge isn't a valid S256 challenge.")

    resource = params.get("resource")
    if resource is None or resource == "":
        resource = resource_url(settings)
    elif not same_resource(resource, resource_url(settings)):
        raise fail(
            "invalid_target", f"This server only issues tokens for {resource_url(settings)}."
        )

    return AuthorizeRequest(
        client=client,
        redirect_uri=redirect_uri,
        state=state,
        code_challenge=challenge,
        scope=granted_scope(params.get("scope")),
        resource=resource_url(settings),
    )


def granted_scope(requested: str | None) -> str:
    """Read access is the only thing on offer; offline_access is kept if asked for."""
    words = (requested or "").split()
    granted = [SCOPE_READ]
    if OFFLINE_ACCESS in words:
        granted.append(OFFLINE_ACCESS)
    return " ".join(granted)


def issue_code(db: Session, request: AuthorizeRequest, user: User) -> str:
    code = new_token()
    now = utcnow()
    db.add(
        OAuthCode(
            code_hash=hash_token(code),
            client_id=request.client.client_id,
            user_id=user.id,
            redirect_uri=request.redirect_uri,
            code_challenge=request.code_challenge,
            code_challenge_method="S256",
            scope=request.scope,
            resource=request.resource,
            created_at=now,
            expires_at=now + CODE_TTL,
        )
    )
    db.commit()
    return code


# --- Tokens -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class TokenSet:
    access_token: str
    refresh_token: str | None
    expires_in: int
    scope: str


def exchange_code(
    db: Session,
    settings: Settings,
    client: OAuthClient,
    *,
    code: str | None,
    redirect_uri: str | None,
    code_verifier: str | None,
    resource: str | None,
) -> TokenSet:
    if "authorization_code" not in client.grant_types:
        raise OAuthError("unauthorized_client", "This client can't use authorization codes.")
    if not code or not code_verifier or not redirect_uri:
        raise OAuthError("invalid_request", "code, code_verifier and redirect_uri are required.")

    code_hash = hash_token(code)
    row = db.get(OAuthCode, code_hash)
    if row is None or row.client_id != client.client_id:
        raise invalid_grant("That authorization code isn't valid.")
    now = utcnow()
    if row.used_at is not None:
        # RFC 6749 4.1.2: a code used twice was probably stolen; revoke what it produced.
        revoke_family(db, _family_for_code(code_hash), now)
        db.commit()
        raise invalid_grant("That authorization code was already used.")
    if row.expires_at <= now:
        raise invalid_grant("That authorization code has expired. Connect again.")
    if redirect_uri != row.redirect_uri:
        raise invalid_grant("redirect_uri doesn't match the one used to get the code.")
    if not pkce_matches(code_verifier, row.code_challenge):
        raise invalid_grant("code_verifier doesn't match the code_challenge.")
    if resource and not same_resource(resource, row.resource or resource_url(settings)):
        raise OAuthError("invalid_target", "That resource isn't the one this code was issued for.")
    user = db.get(User, row.user_id)
    if user is None or user.disabled_at is not None:
        raise invalid_grant("That account can't connect right now.")

    # Claim the code atomically, so two racing exchanges can't both win.
    # The claim also checks the code is still live: a password change ("sign out other devices")
    # or the admin turning the account off can end it between the reads above and this write.
    claimed = db.execute(
        update(OAuthCode)
        .where(
            OAuthCode.code_hash == code_hash,
            OAuthCode.used_at.is_(None),
            OAuthCode.expires_at > now,
        )
        .values(used_at=now)
    ).rowcount
    if claimed != 1:
        # Lost a race with another exchange of the same code: one of the two is a copy, so what
        # the code produced is revoked too (as for a code used twice in a row), and that's
        # committed before answering.
        db.rollback()
        revoke_family(db, _family_for_code(code_hash), utcnow())
        db.commit()
        raise invalid_grant("That authorization code was already used.")

    tokens = _issue_tokens(
        db,
        client,
        user_id=row.user_id,
        scope=row.scope or SCOPE_READ,
        resource=row.resource or resource_url(settings),
        family_id=_family_for_code(code_hash),
        now=now,
    )
    client.last_used_at = now
    db.commit()
    return tokens


def refresh(
    db: Session,
    settings: Settings,
    client: OAuthClient,
    *,
    refresh_token: str | None,
    scope: str | None,
    resource: str | None,
) -> TokenSet:
    if "refresh_token" not in client.grant_types:
        raise OAuthError("unauthorized_client", "This client can't use refresh tokens.")
    if not refresh_token:
        raise OAuthError("invalid_request", "refresh_token is required.")

    row = db.scalar(
        select(OAuthToken).where(
            OAuthToken.token_hash == hash_token(refresh_token), OAuthToken.kind == "refresh"
        )
    )
    if row is None or row.client_id != client.client_id:
        raise invalid_grant("That refresh token isn't valid.")
    now = utcnow()
    if row.revoked_at is not None:
        # A spent (rotated) or revoked refresh token came back: someone kept a copy. Shut down
        # the whole sign-in, so a thief and the real client both have to start over.
        revoke_family(db, row.family_id, now)
        db.commit()
        raise invalid_grant("That refresh token was already used. Connect again.")
    if row.expires_at <= now:
        raise invalid_grant("That refresh token has expired. Connect again.")
    if resource and not same_resource(resource, row.resource or resource_url(settings)):
        raise OAuthError("invalid_target", "That resource isn't the one this token was issued for.")
    user = db.get(User, row.user_id)
    if user is None or user.disabled_at is not None:
        raise invalid_grant("That account can't connect right now.")

    granted = set((row.scope or SCOPE_READ).split())
    if scope is not None and scope.strip():
        asked = set(scope.split())
        if not asked <= granted:
            raise OAuthError("invalid_scope", "A refresh can't ask for more than was granted.")
        granted = asked

    family_id = row.family_id
    spent = db.execute(
        update(OAuthToken)
        .where(OAuthToken.id == row.id, OAuthToken.revoked_at.is_(None))
        .values(revoked_at=now, last_used_at=now)
    ).rowcount
    if spent != 1:
        # Replayed at the same moment as the real refresh: the one that lost the race is a
        # copy, so the whole sign-in is cut off (the winner's new tokens included), committed
        # before answering.
        db.rollback()
        revoke_family(db, family_id, utcnow())
        db.commit()
        raise invalid_grant("That refresh token was already used. Connect again.")

    tokens = _issue_tokens(
        db,
        client,
        user_id=row.user_id,
        scope=" ".join(sorted(granted, key=SERVER_SCOPES.index)) if granted else SCOPE_READ,
        resource=row.resource or resource_url(settings),
        family_id=row.family_id,
        now=now,
    )
    client.last_used_at = now
    db.commit()
    return tokens


def _issue_tokens(
    db: Session,
    client: OAuthClient,
    *,
    user_id: str,
    scope: str,
    resource: str,
    family_id: str,
    now: datetime,
) -> TokenSet:
    access = ACCESS_PREFIX + new_token()
    db.add(
        OAuthToken(
            token_hash=hash_token(access),
            kind="access",
            client_id=client.client_id,
            user_id=user_id,
            scope=scope,
            resource=resource,
            family_id=family_id,
            created_at=now,
            expires_at=now + ACCESS_TOKEN_TTL,
        )
    )
    refresh_value = None
    if "refresh_token" in client.grant_types:
        refresh_value = REFRESH_PREFIX + new_token()
        db.add(
            OAuthToken(
                token_hash=hash_token(refresh_value),
                kind="refresh",
                client_id=client.client_id,
                user_id=user_id,
                scope=scope,
                resource=resource,
                family_id=family_id,
                created_at=now,
                expires_at=now + REFRESH_TOKEN_TTL,
            )
        )
    return TokenSet(
        access_token=access,
        refresh_token=refresh_value,
        expires_in=int(ACCESS_TOKEN_TTL.total_seconds()),
        scope=scope,
    )


def _family_for_code(code_hash: str) -> str:
    """The token family a code starts. Derived from the code's hash, so a replayed code can find
    (and revoke) the tokens it produced without a column linking them."""
    return str(uuid.UUID(hex=code_hash[:32]))


def pkce_matches(verifier: str, challenge: str) -> bool:
    if not _PKCE_VALUE.match(verifier):
        return False
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    expected = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return hmac.compare_digest(expected, challenge)


def revoke_family(db: Session, family_id: str, now: datetime | None = None) -> None:
    db.execute(
        update(OAuthToken)
        .where(OAuthToken.family_id == family_id, OAuthToken.revoked_at.is_(None))
        .values(revoked_at=now or utcnow())
    )


def revoke_token(db: Session, client: OAuthClient, token: str | None) -> None:
    """RFC 7009. Revoking either token of a sign-in ends the whole sign-in (its family).
    Unknown tokens and other clients' tokens are silently ignored, as the RFC asks."""
    if not token:
        return
    row = db.scalar(select(OAuthToken).where(OAuthToken.token_hash == hash_token(token)))
    if row is None or row.client_id != client.client_id:
        return
    revoke_family(db, row.family_id)
    db.commit()


def revoke_user_tokens(db: Session, user_id: str) -> None:
    """Disconnect every connector sign-in a user has (account turned off, password changed with
    "sign out other devices"), including codes handed out but not yet swapped for tokens: a
    code got with a stolen password would otherwise still be good for its five minutes. The
    caller commits."""
    now = utcnow()
    db.execute(
        update(OAuthToken)
        .where(OAuthToken.user_id == user_id, OAuthToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    db.execute(
        update(OAuthCode)
        .where(
            OAuthCode.user_id == user_id,
            OAuthCode.used_at.is_(None),
            OAuthCode.expires_at > now,
        )
        .values(expires_at=now)
    )


# --- Checking access tokens at /mcp -----------------------------------------------------------


@dataclass(frozen=True)
class ConnectorAccess:
    """Who a valid /mcp access token speaks for."""

    user_id: str
    client_id: str
    scopes: tuple[str, ...]
    expires_at: datetime
    resource: str


def verify_access_token(db: Session, settings: Settings, token: str) -> ConnectorAccess | None:
    """The user behind a /mcp bearer token, or None if it isn't a live access token for this
    server's /mcp (expired, revoked, a refresh token, another resource, or a turned-off user)."""
    if not token.startswith(ACCESS_PREFIX) or len(token) > 200:
        return None
    row = db.execute(
        select(OAuthToken, User)
        .join(User, User.id == OAuthToken.user_id)
        .where(OAuthToken.token_hash == hash_token(token), OAuthToken.kind == "access")
    ).first()
    if row is None:
        return None
    access, user = row
    now = utcnow()
    if access.revoked_at is not None or access.expires_at <= now or user.disabled_at is not None:
        return None
    if not same_resource(access.resource or "", resource_url(settings)):
        return None
    if access.last_used_at is None or now - access.last_used_at >= LAST_USED_RESOLUTION:
        access.last_used_at = now
        db.execute(
            update(OAuthClient)
            .where(OAuthClient.client_id == access.client_id)
            .values(last_used_at=now)
        )
        db.commit()
    return ConnectorAccess(
        user_id=user.id,
        client_id=access.client_id,
        scopes=tuple((access.scope or SCOPE_READ).split()),
        expires_at=access.expires_at,
        resource=access.resource or resource_url(settings),
    )


# --- For other packages -----------------------------------------------------------------------


@dataclass(frozen=True)
class ConnectorStatus:
    connected: bool
    last_used_at: datetime | None


def connector_status(db: Session, user_id: str) -> ConnectorStatus:
    """For GET /api/connections: is Claude connected (a live sign-in), and when was it last used."""
    now = utcnow()
    live = db.scalar(
        select(func.count())
        .select_from(OAuthToken)
        .where(
            OAuthToken.user_id == user_id,
            OAuthToken.revoked_at.is_(None),
            OAuthToken.expires_at > now,
        )
    )
    last_used = db.scalar(
        select(func.max(OAuthToken.last_used_at)).where(OAuthToken.user_id == user_id)
    )
    return ConnectorStatus(connected=bool(live), last_used_at=last_used)


def purge_expired(db: Session, now: datetime | None = None) -> dict[str, int]:
    """For the daily cleanup job: drop codes that can't be used any more, tokens past their
    expiry (a spent refresh token is kept until then, so a replay is still caught), and clients
    that registered over a day ago but never finished a sign-in (Claude registers a new client
    for every fresh connection). Clients that did sign in are kept: Claude remembers its
    client_id and reuses it when it reconnects. Commits."""
    now = now or utcnow()
    day_ago = now - timedelta(days=1)
    codes = db.execute(
        delete(OAuthCode).where(or_(OAuthCode.expires_at <= day_ago, OAuthCode.used_at <= day_ago))
    ).rowcount
    tokens = db.execute(delete(OAuthToken).where(OAuthToken.expires_at <= day_ago)).rowcount
    has_codes = select(OAuthCode.client_id).where(OAuthCode.client_id == OAuthClient.client_id)
    clients = db.execute(
        delete(OAuthClient).where(
            OAuthClient.created_at <= day_ago,
            OAuthClient.last_used_at.is_(None),
            ~has_codes.exists(),
        )
    ).rowcount
    db.commit()
    return {"codes": codes, "tokens": tokens, "clients": clients}
