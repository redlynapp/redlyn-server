"""Entitlements: what a user has, StoreKit purchases, App Store notifications, admin tools."""

from __future__ import annotations

import base64
import hashlib
from datetime import UTC, datetime, timedelta

import pytest
from appstoreserverlibrary import signed_data_verifier
from connector_helpers import PASSWORD, connect, mcp
from cryptography import x509
from helpers import bearer, say_yes_to_ai, signup
from sqlalchemy import select
from storekit_fakes import FakeApple

from redlyn.core.config import ConfigError, Settings
from redlyn.core.timestamps import utcnow
from redlyn.entitlements.apple_roots import (
    APPLE_ROOT_CA_G3_SHA256,
    apple_root_certificates,
)
from redlyn.entitlements.storekit import StoreKit
from redlyn.models import Entitlement


@pytest.fixture(autouse=True)
def _no_ocsp(monkeypatch):
    """Online certificate checks are Apple's network; tests must never reach it."""

    def refuse(*_args, **_kwargs):
        raise AssertionError("tried to reach Apple's OCSP server")

    monkeypatch.setattr(signed_data_verifier.requests, "post", refuse)


@pytest.fixture
def apple():
    return FakeApple()


def _login(client, email="alex@example.com"):
    response = client.post(
        "/api/auth/login", json={"email": email, "password": PASSWORD, "deviceName": "iPad"}
    )
    return response


def _setup(make_client, apple, **env):
    """A server trusting the fake Apple, with Alex (admin) and Sam signed up. The fake
    Apple signs sandbox purchases, so they count for everyone here unless a test says not."""
    env.setdefault("STOREKIT_SANDBOX_ACCOUNTS", "*")
    client = make_client(SIGNUPS_ALLOWED="true", **env)
    client.app.state.storekit = apple.storekit()
    alex = signup(client).json()
    sam = signup(client, email="sam@example.com").json()
    return client, alex, sam


def _later(days: int) -> datetime:
    return (utcnow() + timedelta(days=days)).replace(microsecond=0)


def _iso(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _post_transaction(client, token, jws):
    return client.post(
        "/api/entitlements/storekit", json={"signedTransaction": jws}, headers=bearer(token)
    )


def _notify(client, payload):
    return client.post("/api/entitlements/app-store-notifications", json={"signedPayload": payload})


def _entitlements(client, token):
    return client.get("/api/entitlements", headers=bearer(token)).json()


def _assert_error(response, status, code):
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error", "message"}
    assert body["error"] == code
    return body


# --- GET /api/entitlements --------------------------------------------------------------------


def test_needs_a_device_token(client):
    _assert_error(client.get("/api/entitlements"), 401, "unauthorized")


def test_selfhost_ai_follows_the_key(make_client):
    without = make_client()
    body = signup(without).json()
    token = body["token"]
    assert _entitlements(without, token) == {"cloud": False, "ai": False, "grants": []}

    with_key = make_client(ANTHROPIC_API_KEY="test-key")
    say_yes_to_ai(with_key, body["user"]["id"])
    assert _entitlements(with_key, token) == {"cloud": False, "ai": True, "grants": []}


def test_cloud_ai_needs_a_grant(make_client, apple):
    client, alex, sam = _setup(
        make_client, apple, REDLYN_MODE="cloud", ANTHROPIC_API_KEY="test-key"
    )
    assert _entitlements(client, sam["token"]) == {"cloud": False, "ai": False, "grants": []}

    granted = client.post(
        f"/api/admin/users/{sam['user']['id']}/grants",
        json={"cloud": True, "ai": True, "note": "Beta tester"},
        headers=bearer(alex["token"]),
    )
    assert granted.status_code == 201
    body = _entitlements(client, sam["token"])
    assert body["cloud"] is True and body["ai"] is True
    [grant] = body["grants"]
    assert grant["source"] == "admin"
    assert grant["note"] == "Beta tester"
    assert grant["expiresAt"] is None and grant["revokedAt"] is None
    me = client.get("/api/me", headers=bearer(sam["token"])).json()
    assert me["entitlements"] == {"cloud": True, "ai": True}


def test_cloud_without_the_servers_key_has_no_ai(make_client, apple):
    client, alex, sam = _setup(make_client, apple, REDLYN_MODE="cloud")
    client.post(
        f"/api/admin/users/{sam['user']['id']}/grants",
        json={"cloud": True},
        headers=bearer(alex["token"]),
    )
    assert _entitlements(client, sam["token"])["ai"] is False
    assert _entitlements(client, sam["token"])["cloud"] is True


# --- StoreKit ---------------------------------------------------------------------------------


def test_storekit_purchase_grants_cloud(make_client, apple):
    client, _, sam = _setup(make_client, apple, REDLYN_MODE="cloud", ANTHROPIC_API_KEY="test-key")
    expires = _later(30)
    jws = apple.transaction(expires=expires, account=sam["user"]["id"].upper())

    response = _post_transaction(client, sam["token"], jws)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["cloud"] is True and body["ai"] is True
    [grant] = body["grants"]
    assert grant["source"] == "storekit"
    assert grant["productId"] == "app.redlyn.cloud.monthly"
    assert grant["environment"] == "sandbox"
    assert grant["expiresAt"] == _iso(expires)
    assert grant["revokedAt"] is None

    # Sending it again (the app does on every launch) changes nothing.
    again = _post_transaction(client, sam["token"], jws).json()
    assert again["grants"] == body["grants"]


def test_renewal_extends_and_an_old_transaction_does_not_shorten(make_client, apple):
    client, _, sam = _setup(make_client, apple)
    token = sam["token"]
    first = apple.transaction(transaction="t1", expires=_later(30))
    second = apple.transaction(transaction="t2", expires=(sixty := _later(60)))

    _post_transaction(client, token, first)
    _post_transaction(client, token, second)
    _post_transaction(client, token, first)

    [grant] = _entitlements(client, token)["grants"]
    assert grant["expiresAt"] == _iso(sixty)


def test_an_expired_subscription_grants_nothing(make_client, apple):
    client, _, sam = _setup(make_client, apple)
    jws = apple.transaction(expires=utcnow() - timedelta(days=1))
    body = _post_transaction(client, sam["token"], jws).json()
    assert body["cloud"] is False
    assert len(body["grants"]) == 1  # kept, for the record


def test_a_refunded_transaction_from_the_app_stays_refunded(make_client, apple):
    client, _, sam = _setup(make_client, apple)
    token = sam["token"]
    paid = apple.transaction(transaction="t1", expires=_later(30))
    refunded = apple.transaction(transaction="t1", expires=_later(30), revoked=utcnow())

    _post_transaction(client, token, paid)
    assert _post_transaction(client, token, refunded).json()["cloud"] is False
    # Replaying the copy from before the refund doesn't undo it.
    assert _post_transaction(client, token, paid).json()["cloud"] is False
    # A new paid period does.
    renewed = apple.transaction(transaction="t2", expires=_later(60))
    assert _post_transaction(client, token, renewed).json()["cloud"] is True


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"bundle": "com.someone.else"}, "different app"),
        ({"product": "com.someone.else.product"}, "isn't a Redlyn product"),
        ({"environment": "Xcode"}, "not Xcode"),
        ({"environment": "LocalTesting"}, "not Xcode"),
    ],
)
def test_storekit_rejects_the_wrong_purchase(make_client, apple, kwargs, message):
    client, _, sam = _setup(make_client, apple)
    jws = apple.transaction(expires=_later(30), **kwargs)
    body = _assert_error(_post_transaction(client, sam["token"], jws), 422, "invalid_transaction")
    assert message in body["message"]


def test_a_redlyn_product_that_isnt_cloud_changes_nothing(make_client, apple):
    client, _, sam = _setup(make_client, apple)
    jws = apple.transaction(product="app.redlyn.lifetime")
    response = _post_transaction(client, sam["token"], jws)
    assert response.status_code == 200
    body = response.json()
    assert body["cloud"] is False
    assert body["grants"] == []


def test_a_redlyn_product_that_isnt_cloud_doesnt_touch_an_existing_grant(make_client, apple):
    client, _, sam = _setup(make_client, apple)
    _post_transaction(client, sam["token"], apple.transaction(expires=_later(30)))
    jws = apple.transaction(original="3000000000", product="app.redlyn.lifetime")
    body = _post_transaction(client, sam["token"], jws).json()
    assert body["cloud"] is True
    assert [grant["productId"] for grant in body["grants"]] == ["app.redlyn.cloud.monthly"]


def test_apple_telling_us_about_lifetime_gets_a_200_and_no_grant(make_client, apple):
    client, _, sam = _setup(make_client, apple)
    tx = apple.transaction(
        original="3000000000", product="app.redlyn.lifetime", account=sam["user"]["id"]
    )
    response = _notify(client, apple.notification("REFUND", transaction=tx))
    assert response.status_code == 200, "or Apple keeps retrying"
    assert client.get("/api/entitlements", headers=bearer(sam["token"])).json()["grants"] == []


def test_storekit_rejects_forgeries(make_client, apple):
    client, _, sam = _setup(make_client, apple)
    token = sam["token"]
    genuine = apple.transaction(expires=_later(30))

    # Signed by someone who isn't (our test) Apple.
    impostor = FakeApple().transaction(expires=_later(30))
    _assert_error(_post_transaction(client, token, impostor), 422, "invalid_transaction")

    # A genuine transaction with its payload edited (a longer subscription).
    header, payload, signature = genuine.split(".")
    decoded = base64.urlsafe_b64decode(payload + "==").replace(b'"Sandbox"', b'"Sandbox" ')
    tampered = ".".join([header, base64.urlsafe_b64encode(decoded).decode().rstrip("="), signature])
    _assert_error(_post_transaction(client, token, tampered), 422, "invalid_transaction")

    # alg=none, junk, and the wrong shape.
    unsigned = header + "." + payload + "."
    for junk in (unsigned, "not.a.jws", "abc", "a.b.c.d", "e30.e30.e30"):
        _assert_error(_post_transaction(client, token, junk), 422, "invalid_transaction")
    _assert_error(
        client.post("/api/entitlements/storekit", json={}, headers=bearer(token)),
        422,
        "invalid_request",
    )
    assert _entitlements(client, token)["grants"] == []


def test_real_apple_root_rejects_test_signatures(make_client, apple):
    client, _, sam = _setup(make_client, apple)
    client.app.state.storekit = None  # back to the bundled Apple root
    jws = apple.transaction(expires=_later(30))
    _assert_error(_post_transaction(client, sam["token"], jws), 422, "invalid_transaction")
    assert isinstance(client.app.state.storekit, StoreKit)


def test_purchase_from_another_account_is_refused(make_client, apple):
    client, alex, sam = _setup(make_client, apple)
    # The app sets appAccountToken to the Redlyn user id; Sam's purchase isn't Alex's.
    jws = apple.transaction(expires=_later(30), account=sam["user"]["id"])
    body = _assert_error(_post_transaction(client, alex["token"], jws), 409, "conflict")
    assert "different Redlyn account" in body["message"]

    # Without a token, the first account to send it owns it; nobody else can take it over.
    shared = apple.transaction(original="3000", expires=_later(30))
    assert _post_transaction(client, sam["token"], shared).status_code == 200
    _assert_error(_post_transaction(client, alex["token"], shared), 409, "conflict")
    assert _entitlements(client, alex["token"])["grants"] == []

    # A token that isn't anyone's id (an app build that set its own) doesn't block the purchase.
    other_token = apple.transaction(
        original="3001", expires=_later(30), account="11111111-2222-4333-8444-555555555555"
    )
    assert _post_transaction(client, alex["token"], other_token).json()["cloud"] is True


def test_production_needs_the_app_id(make_client, apple):
    client, _, sam = _setup(make_client, apple)
    client.app.state.storekit = apple.storekit(app_apple_id=None)
    jws = apple.transaction(expires=_later(30), environment="Production")
    _assert_error(_post_transaction(client, sam["token"], jws), 503, "unavailable")

    client.app.state.storekit = apple.storekit()
    body = _post_transaction(client, sam["token"], jws).json()
    assert body["grants"][0]["environment"] == "production"


def test_apple_unreachable_is_a_retryable_error(make_client, apple, monkeypatch):
    client, _, sam = _setup(make_client, apple)
    client.app.state.storekit = StoreKit(
        root_certificates=[apple.root_der], app_apple_id=None, online_checks=True
    )
    calls = []

    def offline(url, **_kwargs):
        calls.append(url)
        raise signed_data_verifier.requests.exceptions.ConnectionError("offline")

    monkeypatch.setattr(signed_data_verifier.requests, "post", offline)
    jws = apple.transaction(expires=_later(30))
    _assert_error(_post_transaction(client, sam["token"], jws), 502, "upstream_failed")
    assert calls == ["http://ocsp.redlyn.invalid/"]


def test_bundled_apple_root_is_apple_root_ca_g3():
    [der] = apple_root_certificates()
    assert hashlib.sha256(der).hexdigest().upper() == APPLE_ROOT_CA_G3_SHA256
    cert = x509.load_der_x509_certificate(der)
    assert cert.subject.rfc4514_string() == (
        "C=US,O=Apple Inc.,OU=Apple Certification Authority,CN=Apple Root CA - G3"
    )
    assert cert.not_valid_after_utc.year == 2039


# --- App Store Server Notifications -----------------------------------------------------------


def _sam_subscribed(client, apple, sam, *, days=30, transaction="t1"):
    jws = apple.transaction(transaction=transaction, expires=_later(days))
    assert _post_transaction(client, sam["token"], jws).json()["cloud"] is True


def test_notification_needs_no_token_but_must_be_signed(make_client, apple):
    client, _, _ = _setup(make_client, apple)
    response = _notify(client, apple.notification("TEST"))
    assert response.status_code == 200
    _assert_error(_notify(client, FakeApple().notification("TEST")), 422, "invalid_transaction")
    _assert_error(_notify(client, "garbage"), 422, "invalid_transaction")
    other_app = apple.notification("TEST", bundle="com.other.app")
    _assert_error(_notify(client, other_app), 422, "invalid_transaction")


def test_renewal_notification_extends(make_client, apple):
    client, _, sam = _setup(make_client, apple)
    _sam_subscribed(client, apple, sam)
    renewal = apple.transaction(transaction="t2", expires=(sixty := _later(60)))

    assert _notify(client, apple.notification("DID_RENEW", transaction=renewal)).status_code == 200
    [grant] = _entitlements(client, sam["token"])["grants"]
    assert grant["expiresAt"] == _iso(sixty)


def test_refund_and_reversal(make_client, apple):
    client, _, sam = _setup(make_client, apple)
    _sam_subscribed(client, apple, sam)
    refunded = apple.transaction(transaction="t1", expires=_later(30), revoked=utcnow())

    _notify(client, apple.notification("REFUND", transaction=refunded))
    body = _entitlements(client, sam["token"])
    assert body["cloud"] is False
    assert body["grants"][0]["revokedAt"] is not None

    reversed_tx = apple.transaction(transaction="t1", expires=_later(30))
    _notify(client, apple.notification("REFUND_REVERSED", transaction=reversed_tx))
    assert _entitlements(client, sam["token"])["cloud"] is True


def test_refund_of_an_older_period_keeps_the_current_one(make_client, apple):
    client, _, sam = _setup(make_client, apple)
    _sam_subscribed(client, apple, sam, days=30, transaction="t2")
    old = apple.transaction(
        transaction="t1", expires=utcnow() - timedelta(days=1), revoked=utcnow()
    )
    _notify(client, apple.notification("REFUND", transaction=old))
    assert _entitlements(client, sam["token"])["cloud"] is True


def test_family_sharing_revoke(make_client, apple):
    client, _, sam = _setup(make_client, apple)
    _sam_subscribed(client, apple, sam)
    revoked = apple.transaction(transaction="t1", expires=_later(30), revoked=utcnow())
    _notify(client, apple.notification("REVOKE", transaction=revoked))
    assert _entitlements(client, sam["token"])["cloud"] is False


def test_expired_notification_ends_access(make_client, apple):
    client, _, sam = _setup(make_client, apple)
    _sam_subscribed(client, apple, sam)
    tx = apple.transaction(transaction="t1", expires=_later(30))
    _notify(client, apple.notification("EXPIRED", subtype="VOLUNTARY", transaction=tx))
    assert _entitlements(client, sam["token"])["cloud"] is False


def test_billing_grace_period_keeps_access(make_client, apple):
    client, _, sam = _setup(make_client, apple)
    jws = apple.transaction(transaction="t1", expires=utcnow() - timedelta(hours=1))
    _post_transaction(client, sam["token"], jws)
    assert _entitlements(client, sam["token"])["cloud"] is False

    renewal = apple.renewal_info(grace_until=(grace := _later(16)))
    notification = apple.notification(
        "DID_FAIL_TO_RENEW", subtype="GRACE_PERIOD", transaction=jws, renewal=renewal
    )
    _notify(client, notification)
    body = _entitlements(client, sam["token"])
    assert body["cloud"] is True
    assert body["grants"][0]["expiresAt"] == _iso(grace)

    _notify(client, apple.notification("GRACE_PERIOD_EXPIRED", transaction=jws))
    assert _entitlements(client, sam["token"])["cloud"] is False


def test_notification_before_the_app_finds_the_owner_by_account_token(make_client, apple):
    client, _, sam = _setup(make_client, apple)
    tx = apple.transaction(original="9000", expires=_later(30), account=sam["user"]["id"])
    _notify(client, apple.notification("SUBSCRIBED", subtype="INITIAL_BUY", transaction=tx))
    assert _entitlements(client, sam["token"])["cloud"] is True

    stranger = apple.transaction(
        original="9001", expires=_later(30), account="00000000-0000-4000-8000-000000000000"
    )
    response = _notify(client, apple.notification("SUBSCRIBED", transaction=stranger))
    assert response.status_code == 200  # Apple gets its 200 either way
    with client.app.state.sessionmaker() as db:
        assert (
            db.scalar(select(Entitlement).where(Entitlement.original_transaction_id == "9001"))
            is None
        )


def test_production_notification_checks_the_app_id(make_client, apple):
    client, _, sam = _setup(make_client, apple)
    tx = apple.transaction(
        original="7000", expires=_later(30), environment="Production", account=sam["user"]["id"]
    )
    wrong_app = apple.notification(
        "SUBSCRIBED", transaction=tx, environment="Production", app_apple_id=1
    )
    _assert_error(_notify(client, wrong_app), 422, "invalid_transaction")
    right = apple.notification("SUBSCRIBED", transaction=tx, environment="Production")
    assert _notify(client, right).status_code == 200
    assert _entitlements(client, sam["token"])["cloud"] is True


# --- Admin ------------------------------------------------------------------------------------


def test_admin_routes_are_admin_only(make_client, apple):
    client, alex, sam = _setup(make_client, apple)
    headers = bearer(sam["token"])
    _assert_error(client.get("/api/admin/users", headers=headers), 403, "admin_only")
    _assert_error(
        client.patch(
            f"/api/admin/users/{alex['user']['id']}", json={"disabled": True}, headers=headers
        ),
        403,
        "admin_only",
    )
    _assert_error(
        client.post(
            f"/api/admin/users/{sam['user']['id']}/grants", json={"cloud": True}, headers=headers
        ),
        403,
        "admin_only",
    )
    _assert_error(client.delete("/api/admin/grants/x", headers=headers), 403, "admin_only")
    _assert_error(client.get("/api/admin/users"), 401, "unauthorized")


def test_admin_lists_users(make_client, apple):
    client, alex, sam = _setup(make_client, apple)
    body = client.get("/api/admin/users", headers=bearer(alex["token"])).json()

    assert body["nextCursor"] is None
    # Oldest first; two accounts made in the same second fall back to id order.
    users = {u["email"]: u for u in body["items"]}
    assert set(users) == {"alex@example.com", "sam@example.com"}
    first = users["alex@example.com"]
    assert set(first) == {
        "id",
        "email",
        "isAdmin",
        "disabled",
        "createdAt",
        "devices",
        "entitlements",
    }
    assert first["isAdmin"] is True and first["devices"] == 1
    assert first["entitlements"] == {"cloud": False, "ai": False}
    assert users["sam@example.com"]["isAdmin"] is False

    page = client.get("/api/admin/users?limit=1", headers=bearer(alex["token"])).json()
    assert len(page["items"]) == 1 and page["nextCursor"]
    rest = client.get(
        f"/api/admin/users?limit=1&cursor={page['nextCursor']}", headers=bearer(alex["token"])
    ).json()
    assert rest["nextCursor"] is None
    assert [u["email"] for u in page["items"] + rest["items"]] == [
        u["email"] for u in body["items"]
    ]
    bad = client.get("/api/admin/users?cursor=@@@", headers=bearer(alex["token"]))
    _assert_error(bad, 400, "bad_request")


def test_disabling_signs_out_everywhere_including_claude(make_client, apple):
    client, alex, sam = _setup(make_client, apple)
    connector = connect(client, email="sam@example.com")
    assert mcp(client, connector["access_token"], "tools/list").status_code == 200

    response = client.patch(
        f"/api/admin/users/{sam['user']['id']}",
        json={"disabled": True},
        headers=bearer(alex["token"]),
    )
    assert response.status_code == 200
    assert response.json()["disabled"] is True
    assert response.json()["devices"] == 0

    _assert_error(client.get("/api/me", headers=bearer(sam["token"])), 403, "account_disabled")
    _assert_error(_login(client, "sam@example.com"), 403, "account_disabled")
    assert mcp(client, connector["access_token"], "tools/list").status_code == 401

    enabled = client.patch(
        f"/api/admin/users/{sam['user']['id']}",
        json={"disabled": False},
        headers=bearer(alex["token"]),
    )
    assert enabled.json()["disabled"] is False
    # Her old device was signed out when she was turned off: the app signs out cleanly.
    _assert_error(client.get("/api/me", headers=bearer(sam["token"])), 401, "token_revoked")
    assert _login(client, "sam@example.com").status_code == 200
    # Old sessions stay signed out; she signs in again.
    assert mcp(client, connector["access_token"], "tools/list").status_code == 401


def test_admin_flag_changes_and_the_last_admin_rule(make_client, apple):
    client, alex, sam = _setup(make_client, apple)
    admin = bearer(alex["token"])
    alex_id, sam_id = alex["user"]["id"], sam["user"]["id"]

    body = _assert_error(
        client.patch(f"/api/admin/users/{alex_id}", json={"isAdmin": False}, headers=admin),
        409,
        "conflict",
    )
    assert "last admin" in body["message"]
    _assert_error(
        client.patch(f"/api/admin/users/{alex_id}", json={"disabled": True}, headers=admin),
        409,
        "conflict",
    )

    promoted = client.patch(f"/api/admin/users/{sam_id}", json={"isAdmin": True}, headers=admin)
    assert promoted.json()["isAdmin"] is True
    _assert_error(
        client.patch(f"/api/admin/users/{alex_id}", json={"disabled": True}, headers=admin),
        409,
        "conflict",
    )  # not yourself
    stepped_down = client.patch(
        f"/api/admin/users/{alex_id}", json={"isAdmin": False}, headers=admin
    )
    assert stepped_down.status_code == 200 and stepped_down.json()["isAdmin"] is False
    _assert_error(client.get("/api/admin/users", headers=admin), 403, "admin_only")


def test_admin_patch_errors(make_client, apple):
    client, alex, _ = _setup(make_client, apple)
    admin = bearer(alex["token"])
    _assert_error(
        client.patch("/api/admin/users/nobody", json={"disabled": True}, headers=admin),
        404,
        "not_found",
    )
    _assert_error(
        client.patch(f"/api/admin/users/{alex['user']['id']}", json={}, headers=admin),
        422,
        "invalid_request",
    )
    _assert_error(
        client.patch(
            f"/api/admin/users/{alex['user']['id']}", json={"disabled": "soon"}, headers=admin
        ),
        422,
        "invalid_request",
    )


def test_admin_grants(make_client, apple):
    client, alex, sam = _setup(make_client, apple, ANTHROPIC_API_KEY="test-key")
    admin = bearer(alex["token"])
    url = f"/api/admin/users/{sam['user']['id']}/grants"
    until = _later(10)

    created = client.post(
        url,
        json={"cloud": True, "ai": True, "expiresAt": _iso(until), "note": " Beta tester "},
        headers=admin,
    )
    assert created.status_code == 201
    grant = created.json()
    assert grant["source"] == "admin" and grant["expiresAt"] == _iso(until)
    assert grant["note"] == "Beta tester"
    assert _entitlements(client, sam["token"])["cloud"] is True

    assert client.delete(f"/api/admin/grants/{grant['id']}", headers=admin).status_code == 204
    assert client.delete(f"/api/admin/grants/{grant['id']}", headers=admin).status_code == 204
    body = _entitlements(client, sam["token"])
    assert body["cloud"] is False
    assert body["grants"][0]["revokedAt"] is not None

    _assert_error(client.delete("/api/admin/grants/nope", headers=admin), 404, "not_found")
    _assert_error(
        client.post("/api/admin/users/nobody/grants", json={"cloud": True}, headers=admin),
        404,
        "not_found",
    )
    _assert_error(client.post(url, json={}, headers=admin), 422, "invalid_request")
    past = _iso(utcnow() - timedelta(days=1))
    _assert_error(
        client.post(url, json={"cloud": True, "expiresAt": past}, headers=admin),
        422,
        "invalid_request",
    )
    _assert_error(
        client.post(url, json={"cloud": True, "expiresAt": "2027-01-01T00:00:00"}, headers=admin),
        422,
        "invalid_request",
    )


def test_a_users_grants_are_private(make_client, apple):
    client, alex, sam = _setup(make_client, apple)
    client.post(
        f"/api/admin/users/{sam['user']['id']}/grants",
        json={"cloud": True},
        headers=bearer(alex["token"]),
    )
    _post_transaction(client, sam["token"], apple.transaction(expires=_later(30)))
    assert _entitlements(client, alex["token"])["grants"] == []
    assert len(_entitlements(client, sam["token"])["grants"]) == 2


def test_storekit_grant_expiry_is_respected(make_client, apple):
    client, _, sam = _setup(make_client, apple)
    _sam_subscribed(client, apple, sam)
    with client.app.state.sessionmaker() as db:
        grant = db.scalar(select(Entitlement))
        grant.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        db.commit()
    assert _entitlements(client, sam["token"])["cloud"] is False


@pytest.mark.parametrize(("raw", "expected"), [("6700000000", 6_700_000_000), (" ", None)])
def test_apple_app_id_setting(raw, expected):
    assert Settings.from_env({"APPLE_APP_ID": raw}).apple_app_id == expected
    assert Settings.from_env({}).apple_app_id is None


@pytest.mark.parametrize("raw", ["app.redlyn", "-1", "1.5", "²"])
def test_apple_app_id_must_be_a_number(raw):
    with pytest.raises(ConfigError):
        Settings.from_env({"APPLE_APP_ID": raw})


def test_free_sandbox_purchases_dont_unlock_cloud_or_ai_on_cloud(make_client, apple):
    """TestFlight purchases cost nothing: on Redlyn Cloud they only count for the accounts
    allowed to test with them (STOREKIT_SANDBOX_ACCOUNTS), never for any tester."""
    client, alex, sam = _setup(
        make_client,
        apple,
        REDLYN_MODE="cloud",
        ANTHROPIC_API_KEY="test-key",
        STOREKIT_SANDBOX_ACCOUNTS="App-Review@Example.com",
    )
    jws = apple.transaction(account=sam["user"]["id"])

    body = _post_transaction(client, sam["token"], jws).json()

    assert (body["cloud"], body["ai"]) == (False, False)
    assert [g["environment"] for g in body["grants"]] == ["sandbox"]  # kept, just not counted
    me = client.get("/api/me", headers=bearer(sam["token"])).json()
    assert me["entitlements"] == {"cloud": False, "ai": False}

    # The App Review account it's meant for does get in.
    review = signup(client, email="app-review@example.com").json()
    own = apple.transaction(original="2000000009", account=review["user"]["id"])
    assert _post_transaction(client, review["token"], own).json()["cloud"] is True


def test_replaying_a_refunded_renewal_doesnt_restore_access(make_client, apple):
    """The refunded renewal (t2, paid to day 60) arrives refunded before the server
    saw it paid; the app then replays its pre-refund copy, whose expiry is later than the grant's.
    It must stay refunded; only a genuinely later paid period restores access."""
    client, _, sam = _setup(make_client, apple)
    _sam_subscribed(client, apple, sam, days=30, transaction="t1")
    refunded = apple.transaction(transaction="t2", expires=_later(60), revoked=utcnow())
    _notify(client, apple.notification("REFUND", transaction=refunded))
    assert _entitlements(client, sam["token"])["cloud"] is False

    replay = apple.transaction(transaction="t2", expires=_later(60))
    assert _post_transaction(client, sam["token"], replay).json()["cloud"] is False
    assert _notify(client, apple.notification("DID_RENEW", transaction=replay)).status_code == 200
    assert _entitlements(client, sam["token"])["cloud"] is False

    renewed = apple.transaction(transaction="t3", expires=_later(90))
    assert _post_transaction(client, sam["token"], renewed).json()["cloud"] is True
