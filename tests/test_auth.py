import hashlib
import uuid

import pytest
from helpers import bearer, signup
from sqlalchemy import create_engine, text

from redlyn.core.config import Settings

PASSWORD = "correct horse battery"


def _login(client, email="alex@example.com", password=PASSWORD, device="iPad"):
    return client.post(
        "/api/auth/login", json={"email": email, "password": password, "deviceName": device}
    )


def _assert_error(response, status, code):
    assert response.status_code == status
    body = response.json()
    assert set(body) == {"error", "message"}
    assert body["error"] == code
    assert body["message"]


# Signup


def test_first_signup_becomes_admin(client):
    response = signup(client, email="  Alex@Example.com ")

    assert response.status_code == 201
    body = response.json()
    assert set(body) == {"user", "token"}
    assert set(body["user"]) == {"id", "email", "isAdmin"}
    assert uuid.UUID(body["user"]["id"])
    assert body["user"]["email"] == "alex@example.com"
    assert body["user"]["isAdmin"] is True
    assert len(body["token"]) >= 43  # 32 random bytes, base64url


# The first account (the admin) needs the owner's say-so


def test_the_first_account_needs_the_setup_token(make_client):
    client = make_client(SIGNUPS_ALLOWED="true")
    health = client.get("/api/health").json()
    # The app can't send a setup code yet, so it isn't told to offer "Create account".
    assert (health["signupsAllowed"], health["setupRequired"]) == (False, True)

    _assert_error(signup(client, setupToken=None), 403, "setup_required")
    _assert_error(signup(client, setupToken="wrong"), 403, "setup_required")
    assert signup(client).json()["user"]["isAdmin"] is True
    # Later accounts don't need it (and aren't admins).
    later = signup(client, email="sam@example.com", setupToken=None)
    assert later.json()["user"]["isAdmin"] is False
    assert client.get("/api/health").json()["setupRequired"] is False


def test_without_any_setting_the_server_makes_a_setup_code(make_client, caplog):
    client = make_client(SETUP_TOKEN="")
    code = client.app.state.setup_code
    assert code and len(code.replace("-", "")) == 16
    assert client.get("/api/health").json()["setupRequired"] is True

    import logging

    auth_log = logging.getLogger("redlyn.auth")
    auth_log.addHandler(caplog.handler)  # alembic's logging setup stops propagation to root
    try:
        _assert_error(signup(client, setupToken=None), 403, "setup_required")
    finally:
        auth_log.removeHandler(caplog.handler)
    assert code in caplog.text  # the owner finds it in the log
    assert signup(client, setupToken=code.lower()).json()["user"]["isAdmin"] is True


def test_admin_email_is_an_extra_condition_not_a_way_around_the_code(make_client):
    """Knowing the owner's email isn't enough to take the admin account."""
    client = make_client(SETUP_TOKEN="", ADMIN_EMAIL=" Alex@Example.com ")
    health = client.get("/api/health").json()
    assert (health["signupsAllowed"], health["setupRequired"]) == (False, True)
    code = client.app.state.setup_code
    assert code

    # The owner's email without the code: refused.
    _assert_error(signup(client, setupToken=None), 403, "setup_required")
    # The code with someone else's email: refused too.
    _assert_error(
        signup(client, email="scanner@example.com", setupToken=code), 403, "signups_closed"
    )
    created = signup(client, setupToken=code)
    assert created.status_code == 201
    assert created.json()["user"]["isAdmin"] is True


def test_two_signups_racing_on_a_fresh_server_make_one_admin(make_client):
    """Who's first and the insert are one write: the second waits, then isn't first."""
    import threading

    client = make_client(SIGNUPS_ALLOWED="true")
    start = threading.Barrier(2)
    results: dict[str, object] = {}

    def go(email: str) -> None:
        start.wait()
        results[email] = signup(client, email=email).json()

    threads = [threading.Thread(target=go, args=(e,)) for e in ("a@example.com", "b@example.com")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    admins = [body["user"]["isAdmin"] for body in results.values()]  # type: ignore[index]
    assert sorted(admins) == [False, True]


def test_the_first_account_check_runs_under_the_write_lock(make_client, monkeypatch):
    """The count is read after the lock is taken, so a racer's commit can't be missed."""
    from redlyn.auth import service

    client = make_client(SIGNUPS_ALLOWED="true")
    order: list[str] = []
    real_lock, real_count = service.lock_for_write, service.user_count
    monkeypatch.setattr(service, "lock_for_write", lambda db: (order.append("lock"), real_lock(db)))
    monkeypatch.setattr(
        service, "user_count", lambda db: (order.append("count"), real_count(db))[1]
    )
    signup(client)
    assert order[-2:] == ["lock", "count"]


def test_signups_closed_after_first_account(client):
    signup(client)

    _assert_error(signup(client, email="sam@example.com"), 403, "signups_closed")


def test_signups_allowed_makes_regular_users(make_client):
    client = make_client(SIGNUPS_ALLOWED="true")
    signup(client)

    response = signup(client, email="sam@example.com")

    assert response.status_code == 201
    assert response.json()["user"]["isAdmin"] is False


def test_signup_email_taken(make_client):
    client = make_client(SIGNUPS_ALLOWED="true")
    signup(client)

    _assert_error(signup(client, email="ALEX@example.com"), 409, "email_taken")


def test_signup_rejects_short_password_and_bad_email(client):
    short = signup(client, password="short")
    _assert_error(short, 422, "weak_password")
    assert short.json()["message"] == "Use at least 8 characters for your password."
    _assert_error(signup(client, email="not-an-email"), 422, "invalid_email")
    _assert_error(client.post("/api/auth/signup", json={"email": "a@b.co"}), 422, "invalid_request")


@pytest.mark.parametrize(
    ("password", "message"),
    [
        ("seven77", "Use at least 8 characters for your password."),
        ("aaaaaaaaaaaa", "Use more than one kind of character in your password."),
        ("Password123", "That password is too common. Choose another."),
        ("12345678", "That password is too common. Choose another."),
        ("alex@example.com", "Don't use your email address as your password."),
        ("ALEX@example.com", "Don't use your email address as your password."),
    ],
)
def test_signup_turns_down_weak_passwords(client, password, message):
    response = signup(client, password=password)

    _assert_error(response, 422, "weak_password")
    assert response.json()["message"] == message


@pytest.mark.parametrize(
    "email", ["no-at-sign", "two@@example.com", "spaces in@example.com", "alex@localhost", "@x.co"]
)
def test_signup_turns_down_bad_emails(client, email):
    response = signup(client, email=email)

    _assert_error(response, 422, "invalid_email")
    assert response.json()["message"] == "Enter a valid email address."


def test_a_bad_email_on_login_is_invalid_email(client):
    signup(client)

    _assert_error(_login(client, email="alex-at-example.com"), 422, "invalid_email")


def test_passwords_are_kept_exactly_as_typed(client):
    signup(client, password="  spaces count  ")

    assert _login(client, password="  spaces count  ").status_code == 200
    _assert_error(_login(client, password="spaces count"), 401, "bad_credentials")


def test_passwords_and_tokens_are_stored_hashed(client, tmp_path):
    token = signup(client).json()["token"]

    engine = create_engine(Settings.from_env({"DATA_DIR": str(tmp_path / "data")}).database_url)
    with engine.connect() as conn:
        password_hash = conn.execute(text("select password_hash from users")).scalar_one()
        token_hash = conn.execute(text("select token_hash from devices")).scalar_one()
    engine.dispose()
    assert password_hash.startswith("$argon2id$")
    assert PASSWORD not in password_hash
    assert token_hash == hashlib.sha256(token.encode()).hexdigest()


# Login


def test_login_returns_a_new_device_token(client):
    signup_token = signup(client).json()["token"]

    response = _login(client, email="ALEX@example.com")

    assert response.status_code == 200
    body = response.json()
    assert body["user"]["email"] == "alex@example.com"
    assert body["user"]["isAdmin"] is True
    assert body["token"] != signup_token
    assert client.get("/api/me", headers=bearer(body["token"])).status_code == 200


def test_login_bad_password(client):
    signup(client)

    _assert_error(_login(client, password="wrong password"), 401, "bad_credentials")


def test_login_unknown_email_looks_the_same(client):
    signup(client)

    _assert_error(_login(client, email="nobody@example.com"), 401, "bad_credentials")


def test_login_locks_an_email_after_repeated_failures(client):
    signup(client)
    for _ in range(5):
        _assert_error(_login(client, password="wrong password"), 401, "bad_credentials")

    response = _login(client)  # even the right password waits out the window

    _assert_error(response, 429, "rate_limited")
    assert int(response.headers["Retry-After"]) > 0


# Logout and /api/me


def test_logout_revokes_only_that_device(client):
    phone = signup(client).json()["token"]
    ipad = _login(client).json()["token"]

    assert client.post("/api/auth/logout", headers=bearer(phone)).status_code == 204

    revoked = client.get("/api/me", headers=bearer(phone))
    _assert_error(revoked, 401, "token_revoked")
    assert revoked.headers["WWW-Authenticate"] == 'Bearer error="invalid_token"'
    assert client.get("/api/me", headers=bearer(ipad)).status_code == 200


def test_logout_needs_a_token(client):
    _assert_error(client.post("/api/auth/logout"), 401, "unauthorized")


def test_me(client):
    session = signup(client).json()

    response = client.get("/api/me", headers=bearer(session["token"]))

    assert response.status_code == 200
    assert response.json() == {
        "user": session["user"],
        "entitlements": {"cloud": False, "ai": False},
    }


def test_me_ai_is_on_when_selfhost_has_a_key(make_client):
    client = make_client(ANTHROPIC_API_KEY="sk-ant-test-placeholder")
    token = signup(client).json()["token"]

    entitlements = client.get("/api/me", headers=bearer(token)).json()["entitlements"]

    assert entitlements == {"cloud": False, "ai": True}


def test_me_ai_needs_a_grant_in_cloud_mode(make_client):
    client = make_client(REDLYN_MODE="cloud", ANTHROPIC_API_KEY="sk-ant-test-placeholder")
    token = signup(client).json()["token"]

    entitlements = client.get("/api/me", headers=bearer(token)).json()["entitlements"]

    assert entitlements == {"cloud": False, "ai": False}


def test_me_rejects_missing_and_bad_tokens(client):
    response = client.get("/api/me")
    _assert_error(response, 401, "unauthorized")
    assert response.headers["WWW-Authenticate"] == "Bearer"

    _assert_error(client.get("/api/me", headers=bearer("not-a-real-token")), 401, "unauthorized")


def test_disabled_account_is_refused(client, tmp_path):
    token = signup(client).json()["token"]
    engine = create_engine(Settings.from_env({"DATA_DIR": str(tmp_path / "data")}).database_url)
    with engine.begin() as conn:
        conn.execute(text("update users set disabled_at = '2026-10-28 00:00:00'"))
    engine.dispose()

    _assert_error(client.get("/api/me", headers=bearer(token)), 403, "account_disabled")
    _assert_error(_login(client), 403, "account_disabled")


# Devices


def test_devices_list_and_revoke(client):
    phone = signup(client).json()["token"]
    ipad = _login(client).json()["token"]

    listing = client.get("/api/devices", headers=bearer(phone)).json()
    assert listing["nextCursor"] is None
    devices = listing["items"]
    assert sorted(d["name"] for d in devices) == ["iPad", "iPhone"]
    assert [d["current"] for d in devices if d["name"] == "iPhone"] == [True]
    assert all(d["createdAt"].endswith("Z") for d in devices)

    ipad_id = next(d["id"] for d in devices if d["name"] == "iPad")
    assert client.delete(f"/api/devices/{ipad_id}", headers=bearer(phone)).status_code == 204
    _assert_error(client.get("/api/me", headers=bearer(ipad)), 401, "token_revoked")
    _assert_error(client.delete(f"/api/devices/{ipad_id}", headers=bearer(phone)), 404, "not_found")


# Error shape


def test_unknown_routes_use_the_error_shape(client):
    _assert_error(client.get("/api/nope"), 404, "not_found")


def test_invalid_json_uses_the_error_shape(client):
    response = client.post(
        "/api/auth/login", content=b"{not json", headers={"Content-Type": "application/json"}
    )
    _assert_error(response, 422, "invalid_request")


def test_a_sign_in_racing_a_password_change_doesnt_survive_it(client, monkeypatch):
    """The old password is checked (slowly) while the change commits; the sign-in
    must not then hand out a device token for the old password."""
    from redlyn.auth import service as auth_service
    from redlyn.core.security import hash_password
    from redlyn.models import Device, User

    signup(client)
    real_verify = auth_service.verify_password

    def verify_while_the_password_changes(stored, password):
        ok = real_verify(stored, password)
        with client.app.state.sessionmaker() as other:
            user = other.query(User).one()
            user.password_hash = hash_password("a brand new passphrase")
            other.commit()
        return ok

    monkeypatch.setattr(auth_service, "verify_password", verify_while_the_password_changes)
    _assert_error(_login(client), 401, "bad_credentials")
    monkeypatch.undo()
    with client.app.state.sessionmaker() as db:
        assert db.query(Device).count() == 1  # only signup's
