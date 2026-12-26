"""OAuth 2.1 for the Claude connector: discovery, registration, the sign-in page, tokens, and
the attacks it has to stand up to (bad PKCE, redirect tampering, code and token replay)."""

from __future__ import annotations

import base64
from datetime import timedelta
from urllib.parse import urlsplit

import pytest
from connector_helpers import (
    CLAUDE_CALLBACK,
    PASSWORD,
    authorize_params,
    connect,
    exchange,
    get_code,
    mcp,
    pkce,
    redirect_query,
    refresh,
    register,
    submit,
)
from helpers import bearer, signup
from sqlalchemy import select, update

from redlyn.core.security import hash_token
from redlyn.core.timestamps import utcnow
from redlyn.models import OAuthClient, OAuthCode, OAuthToken, User
from redlyn.oauth import service

RESOURCE = "http://localhost:8080/mcp"


@pytest.fixture
def server(client):
    signup(client)
    return client


def _db(client):
    return client.app.state.sessionmaker()


def _oauth_error(response, status, code):
    assert response.status_code == status, response.text
    body = response.json()
    assert body["error"] == code
    assert body["error_description"] and body["message"] == body["error_description"]
    assert response.headers["cache-control"] == "no-store"
    return body


def _mcp_ok(client, token):
    return mcp(client, token, "tools/list").status_code == 200


# --- Discovery --------------------------------------------------------------------------------


def test_protected_resource_metadata_at_both_paths(make_client):
    client = make_client(PUBLIC_URL="https://api.redlyn.test/")
    for path in (
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-protected-resource/mcp",
    ):
        body = client.get(path).json()
        assert body["resource"] == "https://api.redlyn.test/mcp"
        assert body["authorization_servers"] == ["https://api.redlyn.test"]
        assert body["scopes_supported"] == ["read"]
        assert body["bearer_methods_supported"] == ["header"]
        # RFC 9728 doesn't define logo_uri or OAuth client registration branding here.
        assert not {"logo_uri", "resource_logo_uri", "client_name", "client_uri"} & body.keys()


def test_authorization_server_metadata(make_client):
    client = make_client(PUBLIC_URL="https://api.redlyn.test")
    body = client.get("/.well-known/oauth-authorization-server").json()

    assert body["issuer"] == "https://api.redlyn.test"
    assert body["authorization_endpoint"] == "https://api.redlyn.test/oauth/authorize"
    assert body["token_endpoint"] == "https://api.redlyn.test/oauth/token"
    assert body["registration_endpoint"] == "https://api.redlyn.test/oauth/register"
    assert body["revocation_endpoint"] == "https://api.redlyn.test/oauth/revoke"
    assert body["code_challenge_methods_supported"] == ["S256"]
    assert body["response_types_supported"] == ["code"]
    assert set(body["grant_types_supported"]) == {"authorization_code", "refresh_token"}
    assert "none" in body["token_endpoint_auth_methods_supported"]
    assert "offline_access" in body["scopes_supported"]
    # Claude would switch to Client ID Metadata Documents if this were advertised; we use DCR.
    assert "client_id_metadata_document_supported" not in body
    # RFC 8414 defines service_documentation, but no authorization-server logo field.
    assert not {"logo_uri", "client_name", "client_uri"} & body.keys()


def test_mcp_without_a_token_points_claude_at_the_metadata(make_client):
    client = make_client(PUBLIC_URL="https://api.redlyn.test")
    response = mcp(client, None, "initialize")

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == (
        'Bearer resource_metadata="https://api.redlyn.test/.well-known/oauth-protected-resource"'
    )
    assert response.json()["error"] == "unauthorized"


# --- Dynamic client registration --------------------------------------------------------------


def test_register_public_client(server):
    body = register(server)

    assert body["token_endpoint_auth_method"] == "none"
    assert "client_secret" not in body
    assert body["redirect_uris"] == [CLAUDE_CALLBACK]
    assert body["grant_types"] == ["authorization_code", "refresh_token"]
    assert body["client_name"] == "Claude"
    assert isinstance(body["client_id_issued_at"], int)


def test_register_defaults_to_a_confidential_client(server):
    response = server.post("/oauth/register", json={"redirect_uris": [CLAUDE_CALLBACK]})

    assert response.status_code == 201
    body = response.json()
    assert body["token_endpoint_auth_method"] == "client_secret_basic"
    assert len(body["client_secret"]) >= 43
    assert body["client_secret_expires_at"] == 0
    assert body["grant_types"] == ["authorization_code", "refresh_token"]
    assert body["response_types"] == ["code"]
    with _db(server) as db:
        stored = db.get(OAuthClient, body["client_id"])
        assert stored.client_secret_hash == hash_token(body["client_secret"])


@pytest.mark.parametrize(
    "uris",
    [
        [],
        ["http://evil.example/callback"],
        ["javascript:alert(1)"],
        ["https://claude.ai/cb#frag"],
        ["claude://callback"],
        ["https://user:pw@claude.ai/cb"],
        ["/relative/path"],
        ["https://claude.ai/cb with space"],
        [f"https://claude.ai/{'a' * 2100}"],
        [CLAUDE_CALLBACK] * 11,
        "https://claude.ai/cb",
        [42],
        # Well-formed, but not Claude's callback: a stranger's site can't collect codes.
        ["https://claude-ai.evil.example/cb"],
        ["https://claude.ai/cb"],
        ["https://claude.ai.evil.example/api/mcp/auth_callback"],
        [CLAUDE_CALLBACK, "https://evil.example/callback"],
    ],
)
def test_register_rejects_unsafe_redirect_uris(server, uris):
    response = server.post("/oauth/register", json={"redirect_uris": uris})
    _oauth_error(response, 400, "invalid_redirect_uri")


@pytest.mark.parametrize(
    "overrides",
    [
        {"token_endpoint_auth_method": "private_key_jwt"},
        {"grant_types": ["client_credentials"]},
        {"grant_types": ["refresh_token"]},
        {"grant_types": "authorization_code"},
        {"response_types": ["token"]},
        {"client_name": 7},
    ],
)
def test_register_rejects_bad_metadata(server, overrides):
    body = {"redirect_uris": [CLAUDE_CALLBACK], **overrides}
    _oauth_error(server.post("/oauth/register", json=body), 400, "invalid_client_metadata")


def test_register_rejects_non_json(server):
    response = server.post("/oauth/register", content=b"redirect_uris=x")
    _oauth_error(response, 400, "invalid_client_metadata")
    _oauth_error(
        server.post("/oauth/register", json=[CLAUDE_CALLBACK]), 400, "invalid_client_metadata"
    )
    _oauth_error(
        server.post("/oauth/register", content=b"\xff\xfe"), 400, "invalid_client_metadata"
    )


def test_register_refuses_huge_bodies(server):
    padding = "x" * (70 * 1024)
    body = {"redirect_uris": [CLAUDE_CALLBACK], "client_name": "Claude", "junk": padding}
    _oauth_error(server.post("/oauth/register", json=body), 413, "too_large")


def test_register_takes_claudes_callbacks_and_the_owners_own(make_client):
    server = make_client(OAUTH_REDIRECT_URIS="https://tools.example.com/oauth/cb")
    for uri in (
        "https://claude.ai/api/mcp/auth_callback",
        "https://claude.com/api/mcp/auth_callback",
        "https://tools.example.com/oauth/cb",
    ):
        assert register(server, redirect_uris=[uri])["redirect_uris"] == [uri]


def test_a_client_registered_with_a_strangers_callback_cant_get_codes(server):
    """A registration from before the allow-list (or slipped into the database) still can't
    send anyone's code to an outside site: the sign-in page refuses it."""
    registration = register(server)
    with _db(server) as db:
        db.get(OAuthClient, registration["client_id"]).redirect_uris = [
            "https://claude-ai.evil.example/cb"
        ]
        db.commit()
    _, challenge = pkce()
    params = authorize_params(
        registration["client_id"], challenge, redirect_uri="https://claude-ai.evil.example/cb"
    )
    page = server.get("/oauth/authorize", params=params, follow_redirects=False)
    assert page.status_code == 400
    assert "location" not in page.headers
    assert "has a return address" in page.text
    assert 'name="password"' not in page.text  # no sign-in form at all


def test_register_accepts_loopback_http_for_claude_code(server):
    body = register(server, redirect_uris=["http://localhost/callback", "http://127.0.0.1/cb"])
    assert body["redirect_uris"] == ["http://localhost/callback", "http://127.0.0.1/cb"]


def test_register_is_rate_limited_per_address(server):
    for _ in range(30):
        register(server)
    response = server.post("/oauth/register", json={"redirect_uris": [CLAUDE_CALLBACK]})
    assert response.status_code == 429
    assert response.json()["error"] == "rate_limited"
    assert int(response.headers["retry-after"]) > 0


def test_client_name_is_cleaned(server):
    body = register(server, client_name="  Claude\u0000\n  ")
    assert body["client_name"] == "Claude"


# --- The sign-in page -------------------------------------------------------------------------


def test_authorize_page_shows_who_is_asking(server):
    client_id = register(server)["client_id"]
    _, challenge = pkce()
    response = server.get("/oauth/authorize", params=authorize_params(client_id, challenge))

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    html = response.text
    assert "Claude" in html and "claude.ai" in html
    assert 'name="password"' in html and 'type="password"' in html
    assert "can only read" in html
    # A drive's addresses go too, so the page says so.
    assert "Places, addresses (or coordinates), miles, tags, business purposes and notes." in html
    # The request rides along in the form, escaped.
    assert f'value="{challenge}"' in html
    assert 'value="state-123"' in html
    csp = response.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in csp
    assert "default-src 'none'" in csp
    assert "form-action 'self' https://claude.ai" in csp
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"
    assert "<script" not in html


def test_authorize_page_escapes_everything(server):
    client_id = register(server, client_name='<script>alert("x")</script>')["client_id"]
    _, challenge = pkce()
    params = authorize_params(client_id, challenge, state='"><img src=x onerror=alert(1)>')
    html = server.get("/oauth/authorize", params=params).text

    assert "<script>alert" not in html
    assert "&lt;script&gt;" in html
    assert "<img src=x" not in html
    assert "&quot;&gt;&lt;img" in html


@pytest.mark.parametrize(
    "overrides",
    [
        {"client_id": "not-a-client"},
        {"client_id": None},
        {"redirect_uri": "https://evil.example/callback"},
        {"redirect_uri": "https://claude.ai/api/mcp/auth_callback/"},
        {"redirect_uri": "https://claude.ai/api/mcp/auth_callback?x=1"},
        {"redirect_uri": "https://claude.ai.evil.example/api/mcp/auth_callback"},
        {"redirect_uri": "https://claude.ai@evil.example/api/mcp/auth_callback"},
        {"redirect_uri": "http://claude.ai/api/mcp/auth_callback"},
        {"redirect_uri": "https://CLAUDE.ai/api/mcp/auth_callback"},
        {"redirect_uri": None},
    ],
)
def test_authorize_never_redirects_to_an_unregistered_address(server, overrides):
    client_id = register(server)["client_id"]
    _, challenge = pkce()
    params = authorize_params(client_id, challenge, **overrides)

    for response in (
        server.get("/oauth/authorize", params=params, follow_redirects=False),
        submit(server, params),
    ):
        assert response.status_code == 400
        assert "location" not in response.headers
        assert "This link doesn" in response.text
        assert "form-action 'none'" in response.headers["content-security-policy"]


def test_authorize_rejects_repeated_parameters(server):
    client_id = register(server)["client_id"]
    _, challenge = pkce()
    query = "&".join(f"{k}={v}" for k, v in authorize_params(client_id, challenge).items())
    response = server.get(f"/oauth/authorize?{query}&redirect_uri=https://evil.example/cb")
    assert response.status_code == 400
    assert "location" not in response.headers


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"response_type": "token"}, "unsupported_response_type"),
        ({"code_challenge": None}, "invalid_request"),
        ({"code_challenge_method": "plain"}, "invalid_request"),
        ({"code_challenge_method": None}, "invalid_request"),
        ({"code_challenge": "too-short"}, "invalid_request"),
        ({"resource": "https://other.example/mcp"}, "invalid_target"),
    ],
)
def test_authorize_errors_go_back_to_the_app(server, overrides, error):
    client_id = register(server)["client_id"]
    _, challenge = pkce()
    response = server.get(
        "/oauth/authorize",
        params=authorize_params(client_id, challenge, **overrides),
        follow_redirects=False,
    )

    query = redirect_query(response)
    assert response.headers["location"].startswith(CLAUDE_CALLBACK + "?")
    assert query["error"] == error
    assert query["state"] == "state-123"
    assert query["iss"] == "http://localhost:8080"


def test_resource_is_optional_and_case_insensitive(server):
    for resource in (None, "HTTP://LOCALHOST:8080/mcp/", "http://localhost:8080/mcp"):
        tokens = connect(server, resource=resource)
        assert _mcp_ok(server, tokens["access_token"])


def test_allow_sends_a_code_back_with_state_and_issuer(server):
    client_id = register(server)["client_id"]
    _, challenge = pkce()
    response = submit(server, authorize_params(client_id, challenge))

    assert response.status_code == 303  # never 307: the password must not be re-posted
    location = response.headers["location"]
    assert location.startswith(CLAUDE_CALLBACK + "?")
    query = redirect_query(response)
    assert set(query) == {"code", "state", "iss"}
    assert query["state"] == "state-123"
    assert query["iss"] == "http://localhost:8080"
    assert response.headers["referrer-policy"] == "no-referrer"


def test_cancel_tells_the_app_no(server):
    client_id = register(server)["client_id"]
    _, challenge = pkce()
    response = submit(server, authorize_params(client_id, challenge), password="", decision="deny")

    query = redirect_query(response)
    assert query["error"] == "access_denied"
    assert query["state"] == "state-123"
    assert "code" not in query


def test_wrong_password_shows_the_page_again(server):
    client_id = register(server)["client_id"]
    _, challenge = pkce()
    params = authorize_params(client_id, challenge)

    response = submit(server, params, password="not the password")
    assert response.status_code == 401
    assert "location" not in response.headers
    assert "don&#x27;t match" in response.text or "don't match" in response.text
    assert 'value="alex@example.com"' in response.text  # the email is kept, the password isn't
    assert "not the password" not in response.text

    unknown = submit(server, params, email="nobody@example.com")
    assert unknown.status_code == 401


def test_connector_sign_in_shares_the_apps_password_limits(server):
    client_id = register(server)["client_id"]
    _, challenge = pkce()
    params = authorize_params(client_id, challenge)
    for _ in range(5):
        assert submit(server, params, password="wrong password").status_code == 401

    blocked = submit(server, params)  # even the right password waits
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) > 0
    assert "Too many attempts" in blocked.text
    login = server.post(
        "/api/auth/login",
        json={"email": "alex@example.com", "password": PASSWORD, "deviceName": "iPad"},
    )
    assert login.status_code == 429


def test_disabled_account_cannot_connect(server):
    with _db(server) as db:
        db.execute(update(User).values(disabled_at=utcnow()))
        db.commit()
    client_id = register(server)["client_id"]
    _, challenge = pkce()
    response = submit(server, authorize_params(client_id, challenge))
    assert response.status_code == 403
    assert "turned off" in response.text


def test_missing_decision_or_credentials_shows_the_page(server):
    client_id = register(server)["client_id"]
    _, challenge = pkce()
    params = authorize_params(client_id, challenge)
    assert submit(server, params, decision="maybe").status_code == 400
    assert submit(server, params, email="").status_code == 400


def test_loopback_callback_may_use_any_port_and_gets_a_warning(server):
    registration = register(server, redirect_uris=["http://localhost/callback"])
    _, challenge = pkce()
    params = authorize_params(
        registration["client_id"], challenge, redirect_uri="http://localhost:53121/callback"
    )

    page = server.get("/oauth/authorize", params=params)
    assert page.status_code == 200
    assert "runs on your own computer" in page.text
    assert "form-action 'self' http://localhost:53121" in page.headers["content-security-policy"]
    response = submit(server, params)
    assert response.headers["location"].startswith("http://localhost:53121/callback?")

    # The port is free; the host and path aren't.
    for uri in (
        "http://localhost:53121/other",
        "http://evil.example:53121/callback",
        "https://localhost:53121/callback",
    ):
        bad = server.get(
            "/oauth/authorize", params={**params, "redirect_uri": uri}, follow_redirects=False
        )
        assert bad.status_code == 400 and "location" not in bad.headers


# --- Tokens -----------------------------------------------------------------------------------


def test_full_connection(server):
    tokens = connect(server)

    assert tokens["token_type"] == "Bearer"
    assert tokens["expires_in"] == 3600
    assert tokens["scope"] == "read"
    assert tokens["access_token"].startswith("rlat_")
    assert tokens["refresh_token"].startswith("rlrt_")
    assert _mcp_ok(server, tokens["access_token"])


def test_token_response_is_not_cached(server):
    registration, code, verifier = get_code(server)
    response = exchange(server, registration["client_id"], code, verifier)
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"


def test_offline_access_is_granted_when_asked(server):
    tokens = connect(server, scope="read offline_access something_else")
    assert tokens["scope"] == "read offline_access"


def test_codes_and_tokens_are_stored_only_as_hashes(server):
    registration, code, verifier = get_code(server)
    tokens = exchange(server, registration["client_id"], code, verifier).json()

    with _db(server) as db:
        assert db.get(OAuthCode, hash_token(code)) is not None
        hashes = set(db.scalars(select(OAuthToken.token_hash)))
    assert hash_token(tokens["access_token"]) in hashes
    assert hash_token(tokens["refresh_token"]) in hashes
    raw = (server.app.state.settings.database_path).read_bytes()
    wal = server.app.state.settings.database_path.with_name("redlyn.sqlite-wal")
    raw += wal.read_bytes() if wal.exists() else b""
    for secret in (code, tokens["access_token"], tokens["refresh_token"]):
        assert secret.encode() not in raw


def test_bad_pkce_is_refused(server):
    registration, code, verifier = get_code(server)
    client_id = registration["client_id"]
    other_verifier, _ = pkce()

    _oauth_error(exchange(server, client_id, code, other_verifier), 400, "invalid_grant")
    _oauth_error(exchange(server, client_id, code, "short"), 400, "invalid_grant")
    _oauth_error(exchange(server, client_id, code, verifier[:-1] + "!"), 400, "invalid_grant")
    _oauth_error(exchange(server, client_id, code, None), 400, "invalid_request")
    # The challenge itself isn't a valid verifier (that would make PKCE pointless).
    _, challenge = pkce()
    _oauth_error(exchange(server, client_id, code, challenge), 400, "invalid_grant")

    # A failed guess doesn't burn the code: the real client still gets its tokens.
    assert exchange(server, client_id, code, verifier).status_code == 200


def test_token_redirect_uri_must_match_exactly(server):
    registration, code, verifier = get_code(server)
    client_id = registration["client_id"]
    for uri in (
        "https://evil.example/callback",
        CLAUDE_CALLBACK + "/",
        CLAUDE_CALLBACK + "?x=1",
        None,
    ):
        response = exchange(server, client_id, code, verifier, redirect_uri=uri)
        assert response.status_code == 400
        assert response.json()["error"] in ("invalid_grant", "invalid_request")
    assert exchange(server, client_id, code, verifier).status_code == 200


def test_loopback_code_needs_the_same_port_at_the_token_endpoint(server):
    registration = register(server, redirect_uris=["http://127.0.0.1/callback"])
    _, code, verifier = get_code(
        server, registration=registration, redirect_uri="http://127.0.0.1:4111/callback"
    )
    client_id = registration["client_id"]
    swapped = exchange(
        server, client_id, code, verifier, redirect_uri="http://127.0.0.1:4112/callback"
    )
    _oauth_error(swapped, 400, "invalid_grant")
    ok = exchange(server, client_id, code, verifier, redirect_uri="http://127.0.0.1:4111/callback")
    assert ok.status_code == 200


def test_code_replay_revokes_what_it_produced(server):
    registration, code, verifier = get_code(server)
    client_id = registration["client_id"]
    tokens = exchange(server, client_id, code, verifier).json()
    assert _mcp_ok(server, tokens["access_token"])

    _oauth_error(exchange(server, client_id, code, verifier), 400, "invalid_grant")

    assert mcp(server, tokens["access_token"], "tools/list").status_code == 401
    _oauth_error(refresh(server, client_id, tokens["refresh_token"]), 400, "invalid_grant")


def test_code_expires(server):
    registration, code, verifier = get_code(server)
    with _db(server) as db:
        db.execute(update(OAuthCode).values(expires_at=utcnow() - timedelta(seconds=1)))
        db.commit()
    _oauth_error(exchange(server, registration["client_id"], code, verifier), 400, "invalid_grant")


def test_code_only_works_for_the_client_it_was_issued_to(server):
    _, code, verifier = get_code(server)
    thief = register(server, client_name="Not Claude")
    _oauth_error(exchange(server, thief["client_id"], code, verifier), 400, "invalid_grant")


def test_code_resource_must_match(server):
    registration, code, verifier = get_code(server)
    response = exchange(
        server, registration["client_id"], code, verifier, resource="https://other.example/mcp"
    )
    _oauth_error(response, 400, "invalid_target")


def test_refresh_rotates(server):
    tokens = connect(server)
    response = refresh(server, tokens["client_id"], tokens["refresh_token"])

    assert response.status_code == 200
    fresh = response.json()
    assert fresh["refresh_token"] != tokens["refresh_token"]
    assert fresh["access_token"] != tokens["access_token"]
    assert fresh["expires_in"] == 3600
    assert _mcp_ok(server, fresh["access_token"])
    # The old access token keeps working until it expires (Claude may still have a call in
    # flight); the old refresh token is spent.
    assert _mcp_ok(server, tokens["access_token"])


def test_refresh_token_replay_revokes_the_whole_sign_in(server):
    """A stolen refresh token: whoever uses it second (thief or real client) trips the alarm,
    and every token from that sign-in stops working."""
    tokens = connect(server)
    client_id = tokens["client_id"]
    stolen = tokens["refresh_token"]

    fresh = refresh(server, client_id, stolen).json()  # the real client rotates
    _oauth_error(refresh(server, client_id, stolen), 400, "invalid_grant")  # the thief replays

    assert mcp(server, fresh["access_token"], "tools/list").status_code == 401
    assert mcp(server, tokens["access_token"], "tools/list").status_code == 401
    _oauth_error(refresh(server, client_id, fresh["refresh_token"]), 400, "invalid_grant")


def test_a_refresh_that_loses_a_race_with_a_copy_cuts_off_the_sign_in(server, monkeypatch):
    """The copy and the real refresh arrive together. The one that loses the claim
    is still a replay, so the whole sign-in is revoked, not just turned away."""
    tokens = connect(server)
    client_id = tokens["client_id"]
    racer = hash_token(tokens["refresh_token"])
    real_update = service.update
    raced: list[bool] = []

    def update_after_the_other_one_won(model):
        if model is OAuthToken and not raced:
            raced.append(True)
            with _db(server) as other:  # the other request spends the token first
                other.execute(
                    real_update(OAuthToken)
                    .where(OAuthToken.token_hash == racer)
                    .values(revoked_at=utcnow())
                )
                other.commit()
        return real_update(model)

    monkeypatch.setattr(service, "update", update_after_the_other_one_won)
    _oauth_error(refresh(server, client_id, tokens["refresh_token"]), 400, "invalid_grant")
    monkeypatch.undo()

    assert raced
    assert mcp(server, tokens["access_token"], "tools/list").status_code == 401


def test_a_code_exchange_that_loses_a_race_revokes_what_the_code_produced(server, monkeypatch):
    registration, code, verifier = get_code(server)
    client_id = registration["client_id"]
    first = exchange(server, client_id, code, verifier).json()
    # Pretend the first exchange's claim landed just after this one read the code as unused.
    with _db(server) as db:
        db.execute(update(OAuthCode).values(used_at=None))
        db.commit()
    real_update = service.update

    def claimed_by_the_other(model):
        if model is OAuthCode:
            with _db(server) as other:
                other.execute(real_update(OAuthCode).values(used_at=utcnow()))
                other.commit()
        return real_update(model)

    monkeypatch.setattr(service, "update", claimed_by_the_other)
    _oauth_error(exchange(server, client_id, code, verifier), 400, "invalid_grant")
    monkeypatch.undo()
    assert mcp(server, first["access_token"], "tools/list").status_code == 401


def test_replay_does_not_touch_other_sign_ins(server):
    first = connect(server)
    second = connect(server)
    refresh(server, first["client_id"], first["refresh_token"])
    refresh(server, first["client_id"], first["refresh_token"])  # replay: first is revoked

    assert _mcp_ok(server, second["access_token"])
    assert refresh(server, second["client_id"], second["refresh_token"]).status_code == 200


def test_refresh_token_only_works_for_its_client(server):
    tokens = connect(server)
    thief = register(server, client_name="Thief")
    _oauth_error(refresh(server, thief["client_id"], tokens["refresh_token"]), 400, "invalid_grant")
    # The real client is unaffected.
    assert refresh(server, tokens["client_id"], tokens["refresh_token"]).status_code == 200


def test_tokens_cannot_stand_in_for_each_other(server):
    tokens = connect(server)
    _oauth_error(refresh(server, tokens["client_id"], tokens["access_token"]), 400, "invalid_grant")
    assert mcp(server, tokens["refresh_token"], "tools/list").status_code == 401


def test_refresh_token_expires(server):
    tokens = connect(server)
    with _db(server) as db:
        db.execute(
            update(OAuthToken)
            .where(OAuthToken.kind == "refresh")
            .values(expires_at=utcnow() - timedelta(seconds=1))
        )
        db.commit()
    _oauth_error(
        refresh(server, tokens["client_id"], tokens["refresh_token"]), 400, "invalid_grant"
    )


def test_refresh_cannot_widen_scope(server):
    tokens = connect(server)
    response = refresh(
        server, tokens["client_id"], tokens["refresh_token"], scope="read offline_access"
    )
    _oauth_error(response, 400, "invalid_scope")
    narrowed = connect(server, scope="read offline_access")
    ok = refresh(server, narrowed["client_id"], narrowed["refresh_token"], scope="read")
    assert ok.json()["scope"] == "read"


def test_client_without_refresh_grant_gets_no_refresh_token(server):
    registration = register(server, grant_types=["authorization_code"])
    _, code, verifier = get_code(server, registration=registration)
    body = exchange(server, registration["client_id"], code, verifier).json()
    assert "refresh_token" not in body
    assert _mcp_ok(server, body["access_token"])


def test_token_endpoint_errors(server):
    registration, code, verifier = get_code(server)
    client_id = registration["client_id"]

    _oauth_error(
        server.post("/oauth/token", data={"grant_type": "password", "client_id": client_id}),
        400,
        "unsupported_grant_type",
    )
    json_body = server.post(
        "/oauth/token", json={"grant_type": "authorization_code", "client_id": client_id}
    )
    assert json_body.status_code in (400, 401)
    unknown = exchange(server, "no-such-client", code, verifier)
    _oauth_error(unknown, 401, "invalid_client")
    _oauth_error(exchange(server, client_id, "not-a-code", verifier), 400, "invalid_grant")


def test_confidential_client_must_authenticate(server):
    registration = register(server, token_endpoint_auth_method="client_secret_basic")
    client_id, secret = registration["client_id"], registration["client_secret"]

    def code_and_verifier():
        _, code, verifier = get_code(server, registration=registration)
        return code, verifier

    code, verifier = code_and_verifier()
    no_secret = exchange(server, client_id, code, verifier)
    _oauth_error(no_secret, 401, "invalid_client")
    wrong = exchange(server, client_id, code, verifier, client_secret="wrong")
    _oauth_error(wrong, 401, "invalid_client")

    basic = base64.b64encode(f"{client_id}:wrong".encode()).decode()
    response = server.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": CLAUDE_CALLBACK,
        },
        headers={"Authorization": f"Basic {basic}"},
    )
    _oauth_error(response, 401, "invalid_client")
    assert response.headers["www-authenticate"].startswith("Basic")

    basic = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
    response = server.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": CLAUDE_CALLBACK,
        },
        headers={"Authorization": f"Basic {basic}"},
    )
    assert response.status_code == 200

    code, verifier = code_and_verifier()
    posted = exchange(server, client_id, code, verifier, client_secret=secret)
    assert posted.status_code == 200

    garbled = server.post(
        "/oauth/token", data={"grant_type": "refresh_token"}, headers={"Authorization": "Basic %%%"}
    )
    _oauth_error(garbled, 401, "invalid_client")


def test_revoke_ends_the_sign_in(server):
    tokens = connect(server)
    response = server.post(
        "/oauth/revoke", data={"token": tokens["refresh_token"], "client_id": tokens["client_id"]}
    )
    assert response.status_code == 200

    assert mcp(server, tokens["access_token"], "tools/list").status_code == 401
    _oauth_error(
        refresh(server, tokens["client_id"], tokens["refresh_token"]), 400, "invalid_grant"
    )


def test_revoke_with_an_access_token(server):
    tokens = connect(server)
    server.post(
        "/oauth/revoke",
        data={
            "token": tokens["access_token"],
            "token_type_hint": "access_token",
            "client_id": tokens["client_id"],
        },
    )
    assert mcp(server, tokens["access_token"], "tools/list").status_code == 401


def test_revoke_ignores_unknown_and_other_clients_tokens(server):
    tokens = connect(server)
    other = register(server, client_name="Other")

    assert (
        server.post(
            "/oauth/revoke", data={"token": "nope", "client_id": other["client_id"]}
        ).status_code
        == 200
    )
    response = server.post(
        "/oauth/revoke", data={"token": tokens["access_token"], "client_id": other["client_id"]}
    )
    assert response.status_code == 200
    assert _mcp_ok(server, tokens["access_token"])  # someone else's client can't revoke it
    _oauth_error(
        server.post("/oauth/revoke", data={"token": "x", "client_id": "nobody"}),
        401,
        "invalid_client",
    )
    _oauth_error(
        server.post("/oauth/revoke", data={"client_id": other["client_id"]}), 400, "invalid_request"
    )


# --- /mcp token checks ------------------------------------------------------------------------


def test_expired_access_token_is_refused(server):
    tokens = connect(server)
    with _db(server) as db:
        db.execute(
            update(OAuthToken)
            .where(OAuthToken.kind == "access")
            .values(expires_at=utcnow() - timedelta(seconds=1))
        )
        db.commit()
    response = mcp(server, tokens["access_token"], "tools/list")
    assert response.status_code == 401
    challenge = response.headers["www-authenticate"]
    assert challenge.startswith('Bearer error="invalid_token"')
    assert 'resource_metadata="http://localhost:8080/.well-known/oauth-protected-resource"' in (
        challenge
    )


def test_garbage_and_app_tokens_are_refused_at_mcp(server):
    device_token = server.post(
        "/api/auth/login",
        json={"email": "alex@example.com", "password": PASSWORD, "deviceName": "iPad"},
    ).json()["token"]
    for token in (device_token, "rlat_" + "x" * 43, "x" * 500, "rlat_"):
        assert mcp(server, token, "tools/list").status_code == 401
    assert server.post("/mcp", headers={"Authorization": "Basic abc"}).status_code == 401


def test_connector_tokens_do_not_work_on_the_app_api(server):
    tokens = connect(server)
    for token in (tokens["access_token"], tokens["refresh_token"]):
        assert server.get("/api/me", headers=bearer(token)).status_code == 401


def test_token_for_another_resource_is_refused(make_client):
    """A token is bound to the /mcp URL it was issued for (RFC 8707 audience)."""
    first = make_client(PUBLIC_URL="https://one.example")
    signup(first)
    tokens = connect(first, resource="https://one.example/mcp")
    assert _mcp_ok(first, tokens["access_token"])

    second = make_client(PUBLIC_URL="https://two.example")  # same database, different address
    assert mcp(second, tokens["access_token"], "tools/list").status_code == 401


def test_turning_off_the_account_stops_its_tokens(server):
    tokens = connect(server)
    with _db(server) as db:
        db.execute(update(User).values(disabled_at=utcnow()))
        db.commit()
    assert mcp(server, tokens["access_token"], "tools/list").status_code == 401
    _oauth_error(
        refresh(server, tokens["client_id"], tokens["refresh_token"]), 400, "invalid_grant"
    )


# --- Helpers other packages use ---------------------------------------------------------------


def test_connector_status(server):
    with _db(server) as db:
        user_id = db.scalar(select(User.id))
        assert service.connector_status(db, user_id).connected is False

    tokens = connect(server)
    mcp(server, tokens["access_token"], "tools/list")
    with _db(server) as db:
        status = service.connector_status(db, user_id)
        assert status.connected is True
        assert status.last_used_at is not None
        client = db.get(OAuthClient, tokens["client_id"])
        assert client.last_used_at is not None

        service.revoke_user_tokens(db, user_id)
        db.commit()
        assert service.connector_status(db, user_id).connected is False


def test_purge_expired(server):
    tokens = connect(server)
    abandoned = register(server, client_name="Abandoned")
    with _db(server) as db:
        db.execute(update(OAuthClient).values(created_at=utcnow() - timedelta(days=2)))
        db.commit()
        counts = service.purge_expired(db)
        assert counts["clients"] == 1  # never finished signing in
        assert db.get(OAuthClient, abandoned["client_id"]) is None
        assert db.get(OAuthClient, tokens["client_id"]) is not None  # Claude reuses this one
        assert counts["tokens"] == 0

        later = utcnow() + timedelta(days=32)
        counts = service.purge_expired(db, now=later)
        assert counts["tokens"] == 2 and counts["codes"] == 1
        assert db.scalar(select(OAuthToken.id)) is None


def test_same_resource():
    assert service.same_resource("https://A.example/mcp/", "https://a.example:443/mcp")
    assert not service.same_resource("https://a.example/mcp", "https://a.example/mcp2")
    assert not service.same_resource("http://a.example/mcp", "https://a.example/mcp")
    assert not service.same_resource("https://a.example:99999/mcp", "https://a.example/mcp")


def test_family_ids_are_derived_from_the_code():
    code_hash = hash_token("abc")
    family = service._family_for_code(code_hash)
    assert family == service._family_for_code(code_hash)
    assert len(family) == 36
    assert urlsplit(f"https://x/{family}").path  # a plain uuid string


def test_signing_out_other_devices_also_kills_codes_not_yet_swapped(client):
    """Someone with the stolen password got a code (and kept its PKCE verifier). The owner
    changes the password and signs out everything else: that code must be dead too."""
    session = signup(client).json()
    registration, code, verifier = get_code(client)

    changed = client.post(
        "/api/account/password",
        json={
            "currentPassword": PASSWORD,
            "newPassword": "a brand new phrase",
            "signOutOtherDevices": True,
        },
        headers=bearer(session["token"]),
    )
    assert changed.status_code == 204, changed.text

    _oauth_error(exchange(client, registration["client_id"], code, verifier), 400, "invalid_grant")
    with _db(client) as db:
        assert (
            db.scalar(select(OAuthToken).where(OAuthToken.user_id == session["user"]["id"])) is None
        )


def test_a_code_ended_between_the_checks_and_the_claim_isnt_swapped(server, monkeypatch):
    """The claim itself checks the code is still live, so a revoke landing after the exchange
    read the code (and before it wrote) still wins."""
    registration, code, verifier = get_code(server)
    real_pkce = service.pkce_matches

    def revoke_meanwhile(v, challenge):
        with _db(server) as other:
            user_id = other.scalar(select(User.id))
            service.revoke_user_tokens(other, user_id)
            other.commit()
        return real_pkce(v, challenge)

    monkeypatch.setattr(service, "pkce_matches", revoke_meanwhile)
    _oauth_error(exchange(server, registration["client_id"], code, verifier), 400, "invalid_grant")
    with _db(server) as db:
        assert db.scalar(select(OAuthToken)) is None
