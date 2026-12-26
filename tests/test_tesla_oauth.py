import base64
import hashlib
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from cryptography.fernet import Fernet
from garage_kit import account
from helpers import bearer
from sqlalchemy import select
from tesla_kit import callback, connect, finish, make_tesla, start, status

from redlyn.core.config import ConfigError, Settings
from redlyn.core.timestamps import utcnow
from redlyn.models import Device, TeslaAccount, TeslaCall, User
from redlyn.tesla.security import decrypt


def test_disabled_and_auth(client, fake_http):
    token, _ = account(client)
    assert client.get("/api/tesla/connect").status_code == 401
    assert client.get("/api/tesla/status").status_code == 401
    assert client.post("/api/tesla/disconnect").status_code == 401
    assert (
        client.get("/api/tesla/connect", headers=bearer(token)).json()["error"] == "tesla_disabled"
    )
    assert status(client, token)["enabled"] is False
    assert fake_http.requests == []


@pytest.mark.parametrize("env", [{"TESLA_CLIENT_ID": "x"}, {"TESLA_CLIENT_SECRET": "x"}])
def test_partial_configuration_stays_off(env):
    assert not Settings.from_env(env).tesla_enabled


@pytest.mark.parametrize("key", ["", "invalid", "not-a-key-🔑"])
def test_enabled_requires_valid_encryption_key(key):
    with pytest.raises(ConfigError, match="TESLA_TOKEN_KEY"):
        Settings.from_env(
            {"TESLA_CLIENT_ID": "x", "TESLA_CLIENT_SECRET": "y", "TESLA_TOKEN_KEY": key}
        )


def test_the_callback_defaults_to_this_servers_own_address():
    """A self-hosted server sends Tesla back to itself unless TESLA_REDIRECT_URI says otherwise."""
    key = Fernet.generate_key().decode()
    env = {"TESLA_CLIENT_ID": "x", "TESLA_CLIENT_SECRET": "y", "TESLA_TOKEN_KEY": key}
    settings = Settings.from_env(env | {"PUBLIC_URL": "https://redlyn.example.com/"})
    assert settings.tesla_callback_url == "https://redlyn.example.com/api/tesla/callback"
    custom = "https://tesla.example.com/api/tesla/callback"
    settings = Settings.from_env(env | {"TESLA_REDIRECT_URI": custom})
    assert settings.tesla_callback_url == custom
    with pytest.raises(ConfigError):
        Settings.from_env(env | {"PUBLIC_URL": "http://redlyn.example.com"})  # not HTTPS


@pytest.mark.parametrize("setting", ["TESLA_DAILY_CALL_LIMIT", "TESLA_DAILY_BUDGET_CENTS"])
def test_negative_budgets_rejected(setting):
    with pytest.raises(ConfigError):
        Settings.from_env({setting: "-1"})


def test_oauth_pkce_encryption_and_replay(make_client, fake_tesla, tmp_path):
    client, token, user_id = make_tesla(make_client, PUBLIC_URL="https://redlyn.example.com")
    query = start(client, token)
    assert query["scope"] == "openid offline_access vehicle_device_data"
    assert query["redirect_uri"] == "https://redlyn.example.com/api/tesla/callback"
    assert query["code_challenge_method"] == "S256"
    with client.app.state.sessionmaker() as db:
        pending = db.get(TeslaAccount, user_id)
        verifier = decrypt(client.app.state.settings, user_id, "pkce", pending.verifier)
        assert pending.verifier != verifier
    assert query["code_challenge"] == base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).decode().rstrip("=")
    code = "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"  # opaque code must keep its case
    redirect = client.get(
        "/api/tesla/callback",
        params={"state": query["state"], "code": code},
        follow_redirects=False,
    )
    assert redirect.status_code == 302
    assert redirect.headers["cache-control"] == "no-store"
    location = redirect.headers["location"]
    assert location.startswith("redlyn://tesla/done?handoff=")
    # Nothing secret in the address the sheet sees: no code, no state.
    assert code not in location and query["state"] not in location
    assert fake_tesla.tokens == []  # nothing exchanged until the starting device confirms
    handoff = parse_qs(urlsplit(location).query)["handoff"][0]
    with client.app.state.sessionmaker() as db:
        parked = db.get(TeslaAccount, user_id)
        assert parked.auth_code and code not in parked.auth_code
        assert parked.handoff_hash and handoff not in parked.handoff_hash
    response = finish(client, token, handoff)
    assert response.status_code == 200, response.text
    assert response.json()["connected"]
    assert response.headers["cache-control"] == "no-store"
    assert fake_tesla.tokens == [
        {
            "grant_type": "authorization_code",
            "client_id": "fake-client-id",
            "client_secret": "fake-client-secret",
            "code": code,
            "code_verifier": verifier,
            "audience": fake_tesla.FLEET,
            "redirect_uri": "https://redlyn.example.com/api/tesla/callback",
        }
    ]
    with client.app.state.sessionmaker() as db:
        row = db.get(TeslaAccount, user_id)
        assert row.state_hash is None and row.verifier is None
        assert row.handoff_hash is None and row.auth_code is None
        assert (
            decrypt(client.app.state.settings, user_id, "refresh", row.refresh_token)
            == "fake-tesla-refresh-1"
        )
        assert (
            decrypt(client.app.state.settings, user_id, "access", row.access_token)
            == "fake-tesla-access-1"
        )
        assert len(db.scalars(select(TeslaCall)).all()) == 2
    for path in (tmp_path / "data").glob("redlyn.sqlite*"):
        assert b"fake-tesla-refresh-1" not in path.read_bytes()
        assert b"fake-tesla-access-1" not in path.read_bytes()
        assert verifier.encode() not in path.read_bytes()
    assert callback(client, state=query["state"], code=code) == {"error": "tesla_invalid_state"}
    assert finish(client, token, handoff).json()["error"] == "tesla_invalid_state"
    assert len(fake_tesla.tokens) == 1


@pytest.mark.parametrize(
    "problem",
    ["tamper", "unicode", "expired", "replaced", "disabled", "signed_out", "different_user"],
)
def test_invalid_state_never_calls_tesla(make_client, fake_tesla, problem):
    client, token, user_id = make_tesla(make_client, SIGNUPS_ALLOWED="true")
    state = start(client, token)["state"]
    if problem == "tamper":
        state += "x"
    if problem == "unicode":
        state += "é"
    if problem == "different_user":
        _, other = account(client, "other@example.com")
        state = state.replace(user_id, other)
    if problem == "replaced":
        start(client, token)
    with client.app.state.sessionmaker() as db:
        if problem == "expired":
            db.get(TeslaAccount, user_id).state_expires_at = utcnow() - timedelta(seconds=1)
        if problem == "disabled":
            db.get(User, user_id).disabled_at = utcnow()
        if problem == "signed_out":
            db.scalar(select(Device).where(Device.user_id == user_id)).revoked_at = utcnow()
        db.commit()
    assert callback(client, state=state, code="unused") == {"error": "tesla_invalid_state"}
    assert not fake_tesla.http.requests


def test_decline_consumes_state_without_network(make_client, fake_tesla):
    client, token, _ = make_tesla(make_client)
    state = start(client, token)["state"]
    assert callback(client, state=state, error="access_denied") == {"error": "tesla_access_denied"}
    assert not fake_tesla.http.requests
    assert callback(client, state=state, code="x") == {"error": "tesla_invalid_state"}
    assert status(client, token)["errors"] == ["Tesla sign-in was cancelled."]


def test_the_callback_always_sends_the_sheet_back_to_the_app(make_client, fake_tesla, client):
    """Claude review, finding 5: the callback answered JSON at an https address, which
    ASWebAuthenticationSession never closes on. Every outcome is now a redirect to redlyn://."""
    assert callback(client, state="anything", code="x") == {"error": "tesla_disabled"}
    tesla_client, _, _ = make_tesla(make_client)
    assert callback(tesla_client) == {"error": "tesla_invalid_state"}
    assert callback(tesla_client, state="not.signed.right", code="x") == {
        "error": "tesla_invalid_state"
    }


def test_a_sign_in_link_sent_to_someone_else_links_nothing(make_client, fake_tesla):
    """Claude review, finding 6: account A starts Connect and sends the Tesla link to B. B signs
    in and approves; B's Tesla must not end up on A's account. A never sees the handoff the
    redirect gave B's browser, so A can't finish; B's own app can't either."""
    client, a_token, a_user = make_tesla(make_client, SIGNUPS_ALLOWED="true")
    b_token, _ = account(client, "other@example.com")
    query = start(client, a_token)
    back = callback(client, state=query["state"], code="b-code")  # B's browser
    assert set(back) == {"handoff"}
    assert finish(client, a_token, "a-guess").json()["error"] == "tesla_invalid_state"
    assert finish(client, b_token, back["handoff"]).json()["error"] == "tesla_invalid_state"
    assert fake_tesla.tokens == []
    assert status(client, a_token)["connected"] is False


def test_only_the_device_that_started_can_finish(make_client, fake_tesla):
    client, token, user_id = make_tesla(make_client)
    second = client.post(
        "/api/auth/login",
        json={
            "email": "alex@example.com",
            "password": "correct horse battery",
            "deviceName": "iPad",
        },
    )
    assert second.status_code == 200, second.text
    query = start(client, token)
    back = callback(client, state=query["state"], code="fake-code")
    wrong = finish(client, second.json()["token"], back["handoff"])
    assert wrong.json()["error"] == "tesla_invalid_state"
    assert fake_tesla.tokens == []
    assert finish(client, token, back["handoff"]).status_code == 200


def test_a_parked_code_expires(make_client, fake_tesla):
    client, token, user_id = make_tesla(make_client)
    query = start(client, token)
    back = callback(client, state=query["state"], code="fake-code")
    with client.app.state.sessionmaker() as db:
        db.get(TeslaAccount, user_id).state_expires_at = utcnow() - timedelta(seconds=1)
        db.commit()
    assert finish(client, token, back["handoff"]).json()["error"] == "tesla_invalid_state"
    assert fake_tesla.tokens == []


def test_starting_again_drops_an_unfinished_handoff(make_client, fake_tesla):
    client, token, _ = make_tesla(make_client)
    back = callback(client, state=start(client, token)["state"], code="fake-code")
    start(client, token)
    assert finish(client, token, back["handoff"]).json()["error"] == "tesla_invalid_state"


def test_refresh_rotates_and_commits_before_next_request(make_client, fake_tesla):
    client, token, user_id = make_tesla(make_client)
    connect(client, token)
    with client.app.state.sessionmaker() as db:
        db.get(TeslaAccount, user_id).expires_at = utcnow()
        db.commit()
    fake_tesla.http.add("GET", fake_tesla.FLEET + "/api/1/vehicles", status=503, json={})
    assert client.get("/api/tesla/vehicles", headers=bearer(token)).status_code == 502
    assert fake_tesla.tokens[-1] == {
        "grant_type": "refresh_token",
        "client_id": "fake-client-id",
        "refresh_token": "fake-tesla-refresh-1",
    }
    with client.app.state.sessionmaker() as db:
        row = db.get(TeslaAccount, user_id)
        assert (
            decrypt(client.app.state.settings, user_id, "refresh", row.refresh_token)
            == "fake-tesla-refresh-2"
        )
    assert fake_tesla.http.requests[-1].headers["authorization"] == "Bearer fake-tesla-access-2"


def test_401_retries_once_with_rotated_token(make_client, fake_tesla):
    client, token, _ = make_tesla(make_client)
    connect(client, token)
    fake_tesla.http.add(
        "GET",
        fake_tesla.FLEET + "/api/1/vehicles",
        handler=lambda request: (
            httpx2.Response(401, json={})
            if request.headers["authorization"].endswith("1")
            else httpx2.Response(200, json={"response": []})
        ),
    )
    assert client.get("/api/tesla/vehicles", headers=bearer(token)).status_code == 200
    assert len(fake_tesla.tokens) == 2


def test_revoked_refresh_requires_reconnect(make_client, fake_tesla):
    client, token, user_id = make_tesla(make_client)
    connect(client, token)
    with client.app.state.sessionmaker() as db:
        db.get(TeslaAccount, user_id).expires_at = utcnow()
        db.commit()
    fake_tesla.http.add("POST", fake_tesla.TOKEN, status=401, json={"error": "login_required"})
    response = client.get("/api/tesla/vehicles", headers=bearer(token))
    assert response.json()["error"] == "tesla_reconnect_required"
    assert status(client, token)["connected"] is False
    with client.app.state.sessionmaker() as db:
        row = db.get(TeslaAccount, user_id)
        assert row.access_token is None and row.refresh_token is None


def test_disconnect_deletes_credentials_pending_state_and_returns_real_revocation_link(
    make_client, fake_tesla
):
    client, token, user_id = make_tesla(make_client)
    state = start(client, token)["state"]
    response = client.post("/api/tesla/disconnect", headers=bearer(token))
    assert response.json()["revocationRequired"] is True
    link = urlsplit(response.json()["revokeUrl"])
    assert link.hostname == "auth.tesla.com" and link.path == "/user/revoke/consent"
    assert parse_qs(link.query) == {"revoke_client_id": ["fake-client-id"]}
    assert callback(client, state=state, code="x") == {"error": "tesla_invalid_state"}
    # A code already parked when the person disconnects can't be finished afterwards.
    back = callback(client, state=start(client, token)["state"], code="x")
    client.post("/api/tesla/disconnect", headers=bearer(token))
    assert finish(client, token, back["handoff"]).json()["error"] == "tesla_invalid_state"
    connect(client, token)
    count = len(fake_tesla.http.requests)
    assert client.post("/api/tesla/disconnect", headers=bearer(token)).status_code == 200
    assert client.post("/api/tesla/disconnect", headers=bearer(token)).status_code == 200
    assert len(fake_tesla.http.requests) == count
    assert not status(client, token)["vehicles"]
    with client.app.state.sessionmaker() as db:
        assert db.get(TeslaAccount, user_id) is None
        assert len(db.scalars(select(TeslaCall)).all()) == 2


def test_encrypted_tokens_are_user_and_purpose_bound(make_client, fake_tesla):
    client, token, user_id = make_tesla(make_client)
    connect(client, token)
    from redlyn.core.errors import ApiError

    with client.app.state.sessionmaker() as db:
        encrypted = db.get(TeslaAccount, user_id).refresh_token
    for owner, kind in [("someone-else", "refresh"), (user_id, "access")]:
        with pytest.raises(ApiError, match="couldn't be read"):
            decrypt(client.app.state.settings, owner, kind, encrypted)


def test_bad_key_does_not_log_tokens(make_client, fake_tesla, caplog):
    from dataclasses import replace

    client, token, _ = make_tesla(make_client)
    connect(client, token)
    client.app.state.settings = replace(
        client.app.state.settings, tesla_token_key=Fernet.generate_key().decode()
    )
    assert (
        client.get("/api/tesla/vehicles", headers=bearer(token)).json()["error"]
        == "tesla_key_error"
    )
    assert "fake-tesla-refresh-1" not in caplog.text
    assert "fake-tesla-access-1" not in caplog.text
    assert "fake-client-secret" not in caplog.text
    assert client.post("/api/tesla/disconnect", headers=bearer(token)).status_code == 200


def test_scope_revoked_during_refresh_stops_using_old_credentials(make_client, fake_tesla):
    client, token, user_id = make_tesla(make_client)
    connect(client, token)
    with client.app.state.sessionmaker() as db:
        db.get(TeslaAccount, user_id).expires_at = utcnow()
        db.commit()
    fake_tesla.http.add(
        "POST",
        fake_tesla.TOKEN,
        json={
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_in": 3600,
            "scope": "openid offline_access",
        },
    )
    assert (
        client.get("/api/tesla/vehicles", headers=bearer(token)).json()["error"]
        == "tesla_scopes_required"
    )
    assert status(client, token)["connected"] is False
    before = len(fake_tesla.http.requests)
    assert client.get("/api/tesla/vehicles", headers=bearer(token)).status_code == 409
    assert len(fake_tesla.http.requests) == before


@pytest.mark.parametrize(
    "reply",
    [
        None,
        [],
        {"access_token": "a"},
        {"access_token": "a", "refresh_token": "b", "expires_in": -1},
    ],
)
def test_invalid_token_reply_never_creates_connection(make_client, fake_tesla, reply):
    client, token, _ = make_tesla(make_client)
    state = start(client, token)["state"]
    fake_tesla.http.add("POST", fake_tesla.TOKEN, json=reply)
    back = callback(client, state=state, code="x")
    response = finish(client, token, back["handoff"])
    assert response.status_code == 502, response.text
    assert not status(client, token)["connected"]
