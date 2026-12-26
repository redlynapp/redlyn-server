import json
import logging

import httpx2
import jwt
import pytest

from redlyn.core.config import ConfigError, Settings
from redlyn.core.http import Http
from redlyn.push.apns import JWT_SECONDS, Apns
from redlyn.push.payloads import encode, payload

STATE = {
    "status": "driving",
    "miles": 0.0,
    "startedAt": 1793232000,
    "endedAt": None,
    "tag": None,
    "tagGuess": None,
    "tripId": "11111111-1111-4111-8111-111111111111",
}
STATE_BYTES = (
    b'"content-state":{"status":"driving","miles":0.0,"startedAt":1793232000,'
    b'"endedAt":null,"tag":null,"tagGuess":null,'
    b'"tripId":"11111111-1111-4111-8111-111111111111"}'
)


@pytest.mark.parametrize("event", ["start", "update", "end"])
def test_payload_bytes(event):
    expected = b'{"aps":{"timestamp":1793232000,"event":"' + event.encode() + b'",'
    expected += STATE_BYTES + b',"stale-date":1793232090'
    if event == "start":
        expected += (
            b',"attributes-type":"RedlynDriveAttributes","attributes":{"carName":"Impala"},'
            b'"alert":{"title":"Drive started","body":"Redlyn is tracking your miles."}'
        )
    elif event == "end":
        expected += b',"dismissal-date":1793232120'
    expected += b"}}"
    assert encode(payload(event, STATE, 1793232000, car_name="Impala")) == expected


def test_needs_answer_stale_date_and_optional_fields():
    state = {**STATE, "status": "needs_answer", "endedAt": 1793232120, "miles": 2.75}
    aps = payload("update", state, 1793232120)["aps"]
    assert aps["stale-date"] == 1793232720  # an ask's buttons last ten minutes
    assert "dismissal-date" not in aps and "attributes" not in aps
    assert aps["content-state"]["tag"] is None


def test_jwt_verified_claims_and_refresh(fake_apns, fake_http):
    clock = [1793232000]
    apns = Apns(Settings.from_env(fake_apns.env), fake_http, clock=lambda: clock[0])
    try:
        first = apns.provider_token()
        assert jwt.get_unverified_header(first) == {
            "alg": "ES256",
            "kid": "TESTKEY123",
            "typ": "JWT",
        }
        claims = jwt.decode(first, fake_apns.key.public_key(), algorithms=["ES256"])
        assert claims == {"iss": "TESTTEAM12", "iat": clock[0]}
        clock[0] += JWT_SECONDS - 1
        assert apns.provider_token() == first
        clock[0] += 1
        second = apns.provider_token()
        assert second != first
        assert (
            jwt.decode(second, fake_apns.key.public_key(), algorithms=["ES256"])["iat"] == clock[0]
        )
    finally:
        apns.close()


@pytest.mark.parametrize("environment", ["sandbox", "production"])
def test_headers_hosts_bytes_and_secret_safe_logs(fake_apns, fake_http, environment, caplog):
    token = "ab" * 32
    fake_apns.add(token, environment)
    apns = Apns(Settings.from_env(fake_apns.env), fake_http)
    body = encode(payload("start", STATE, 1793232000))
    try:
        with caplog.at_level(logging.INFO):
            assert (
                apns.send(token, environment, body, message_id=STATE["tripId"], expires=123)
                == "sent"
            )
        req = fake_apns.requests[0]
        assert req.content == body
        assert req.headers["apns-topic"] == "app.redlyn.push-type.liveactivity"
        assert req.headers["apns-push-type"] == "liveactivity"
        assert req.headers["apns-priority"] == "10"
        assert req.headers["apns-expiration"] == "123"
        assert req.headers["apns-id"] == STATE["tripId"]
        assert req.headers["authorization"].startswith("bearer ")
        assert token not in caplog.text
    finally:
        apns.close()


def test_http2_is_enabled_on_client_and_real_transport(monkeypatch):
    calls = []
    monkeypatch.setattr(httpx2, "HTTPTransport", lambda **kwargs: calls.append(kwargs) or object())
    monkeypatch.setattr(httpx2, "Client", lambda **kwargs: calls.append(kwargs))
    Http().client(http2=True)
    assert all(call["http2"] is True and call["http1"] is False for call in calls)


@pytest.mark.parametrize(
    "statuses,expected,waits",
    [
        ([500, 503, 200], "sent", [1, 2]),
        ([503, 503, 503], "failed", [1, 2]),
        ([400], "failed", []),
        ([403], "failed", []),
    ],
)
def test_retries_are_bounded_and_send_identical_bytes(
    fake_apns, fake_http, statuses, expected, waits
):
    replies = iter(statuses)
    slept = []
    fake_apns.add("aa", handler=lambda req: httpx2.Response(next(replies), json={}))
    apns = Apns(Settings.from_env(fake_apns.env), fake_http, sleep=slept.append)
    try:
        assert (
            apns.send("aa", "sandbox", b"{}", message_id=STATE["tripId"], expires=123) == expected
        )
        assert slept == waits
        assert len(fake_apns.requests) == len(statuses)
        assert len({r.content for r in fake_apns.requests}) == 1
        assert len({r.headers["apns-id"] for r in fake_apns.requests}) == 1
    finally:
        apns.close()


@pytest.mark.parametrize(
    "status,reason,expected",
    [
        (410, "Unregistered", "invalid_token"),
        (400, "BadDeviceToken", "invalid_token"),
        (400, "BadTopic", "failed"),
    ],
)
def test_only_invalid_device_tokens_are_dropped(fake_apns, fake_http, status, reason, expected):
    fake_apns.add("aa", status=status, json={"reason": reason})
    apns = Apns(Settings.from_env(fake_apns.env), fake_http)
    try:
        assert (
            apns.send("aa", "sandbox", b"{}", message_id=STATE["tripId"], expires=123) == expected
        )
    finally:
        apns.close()


def test_timeout_is_ambiguous_and_not_retried(fake_apns, fake_http):
    fake_apns.add("aa", error=httpx2.ReadTimeout)
    apns = Apns(Settings.from_env(fake_apns.env), fake_http)
    try:
        assert (
            apns.send("aa", "sandbox", b"{}", message_id=STATE["tripId"], expires=123) == "unknown"
        )
        assert len(fake_apns.requests) == 1
    finally:
        apns.close()


@pytest.mark.parametrize("missing", ["APNS_KEY_P8", "APNS_KEY_ID", "APNS_TEAM_ID"])
def test_missing_settings_disable_cleanly(fake_apns, fake_http, missing):
    env = {**fake_apns.env, missing: ""}
    apns = Apns(Settings.from_env(env), fake_http)
    assert not apns.enabled
    assert (
        apns.send("aa", "sandbox", b"{}", message_id=STATE["tripId"], expires=123) == "unavailable"
    )
    assert not fake_http.requests


def test_invalid_pem_fails_without_echoing_the_key(fake_apns, fake_http):
    env = {**fake_apns.env, "APNS_KEY_P8": "not-a-private-key"}
    with pytest.raises(ConfigError) as error:
        Apns(Settings.from_env(env), fake_http)
    assert "not-a-private-key" not in str(error.value)


def test_payload_unicode_is_utf8():
    encoded = encode(payload("start", STATE, 1793232000, car_name="Alex’s Impala"))
    assert "Alex’s Impala".encode() in encoded
    assert json.loads(encoded)["aps"]["attributes"]["carName"] == "Alex’s Impala"
