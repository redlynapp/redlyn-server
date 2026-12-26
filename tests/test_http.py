"""The shared outbound HTTP factory (redlyn/core/http.py), against the fake in tests/fakes.py."""

from __future__ import annotations

import json
import logging

import httpx2
import pytest
from fakes import FakeHttp

from redlyn import __version__
from redlyn.core.config import Settings
from redlyn.core.http import (
    CONNECT_RETRIES,
    USER_AGENT,
    Http,
    HttpDep,
    UpstreamFailed,
)
from redlyn.main import create_app

VPIC = "https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/7SAYGDEE1PF000000"
RESEND = "https://api.resend.com/emails"


def test_user_agent():
    major_minor = ".".join(__version__.split(".")[:2])
    assert f"Redlyn/{major_minor} (+https://redlyn.app)" == USER_AGENT
    assert USER_AGENT == "Redlyn/1.0 (+https://redlyn.app)"  # while the server is 1.0.x


def test_client_defaults():
    with Http().client() as client:
        assert client.headers["User-Agent"] == USER_AGENT
        assert client.timeout.connect == 5.0
        assert client.timeout.read == 15.0
        assert client.follow_redirects is False


def test_client_options():
    with Http().client(
        base_url="https://api.resend.com", timeout=3.0, headers={"Authorization": "Bearer k"}
    ) as client:
        assert client.base_url == "https://api.resend.com"
        assert client.timeout.read == 3.0
        assert client.headers["Authorization"] == "Bearer k"
        assert client.headers["User-Agent"] == USER_AGENT


def test_real_transport_retries_connection_failures():
    assert CONNECT_RETRIES >= 1
    with Http().client() as client:
        transport = client._transport
    assert isinstance(transport, httpx2.HTTPTransport)


def test_get_json(fake_http: FakeHttp):
    fake_http.add("GET", VPIC, json={"Count": 1, "Results": [{"Make": "TESLA"}]})

    data = fake_http.get_json(VPIC, service="NHTSA", params={"format": "json"})

    assert data["Results"][0]["Make"] == "TESLA"
    (request,) = fake_http.requests
    assert request.headers["User-Agent"] == USER_AGENT
    assert request.url.params["format"] == "json"


def test_post_json_sends_body_and_headers(fake_http: FakeHttp):
    fake_http.add("POST", RESEND, json={"id": "email_1"})

    data = fake_http.post_json(
        RESEND,
        service="Resend",
        json={"to": ["alex@example.com"], "subject": "Redlyn: yesterday"},
        headers={"Authorization": "Bearer re_secret"},
    )

    assert data == {"id": "email_1"}
    (request,) = fake_http.requests
    assert request.method == "POST"
    assert request.headers["Authorization"] == "Bearer re_secret"
    assert request.headers["Content-Type"] == "application/json"
    assert json.loads(request.content)["subject"] == "Redlyn: yesterday"


def upstream_failure(call) -> UpstreamFailed:
    with pytest.raises(UpstreamFailed) as caught:
        call()
    error = caught.value
    assert (error.status, error.code) == (502, "upstream_failed")
    return error


def test_error_status(fake_http: FakeHttp):
    fake_http.add("GET", VPIC, status=503, text="Service Unavailable")

    error = upstream_failure(lambda: fake_http.get_json(VPIC, service="NHTSA"))

    assert error.message == "NHTSA isn't answering right now. Try again later."
    assert error.status_code == 503
    assert error.service == "NHTSA"
    assert "503" in error.detail


def test_client_error_status_is_reported_too(fake_http: FakeHttp):
    fake_http.add("POST", RESEND, status=422, json={"message": "Invalid `to` field."})

    error = upstream_failure(lambda: fake_http.post_json(RESEND, service="Resend", json={}))

    assert error.status_code == 422
    assert "Invalid `to` field." in error.detail


@pytest.mark.parametrize(
    ("error", "words"),
    [
        (httpx2.ConnectTimeout, "timed out"),
        (httpx2.ReadTimeout, "timed out"),
        (httpx2.ConnectError, "couldn't connect"),
        (httpx2.RemoteProtocolError, "couldn't connect"),
    ],
)
def test_network_trouble(fake_http: FakeHttp, error, words):
    fake_http.add("GET", VPIC, error=error)

    failure = upstream_failure(lambda: fake_http.get_json(VPIC, service="NHTSA"))

    assert words in failure.detail
    assert failure.status_code is None


def test_reply_that_isnt_json(fake_http: FakeHttp):
    fake_http.add("GET", VPIC, text="<html>maintenance</html>")

    error = upstream_failure(lambda: fake_http.get_json(VPIC, service="NHTSA"))

    assert error.detail == "the reply wasn't JSON"


def test_logs_leave_out_query_and_headers(fake_http: FakeHttp, caplog):
    fake_http.add("POST", RESEND, status=500, text="oops")

    with caplog.at_level(logging.WARNING, logger="redlyn.http"):
        upstream_failure(
            lambda: fake_http.request_json(
                "POST",
                RESEND + "?key=re_secret",
                service="Resend",
                json={},
                headers={"Authorization": "Bearer re_secret"},
            )
        )

    (entry,) = caplog.records
    message = entry.getMessage()
    assert "POST https://api.resend.com/emails" in message
    assert "re_secret" not in message


# --- The fake itself ------------------------------------------------------------------------


def test_fake_matches_params_and_newest_route(fake_http: FakeHttp):
    fake_http.add("GET", VPIC, json={"which": "any"})
    fake_http.add("GET", VPIC, params={"format": "json"}, json={"which": "json"})
    fake_http.add("GET", VPIC, params={"format": "xml"}, json={"which": "xml"})

    assert fake_http.get_json(VPIC, service="NHTSA", params={"format": "json"}) == {"which": "json"}
    assert fake_http.get_json(VPIC, service="NHTSA") == {"which": "any"}


def test_fake_handler(fake_http: FakeHttp):
    fake_http.add(
        "GET", VPIC, handler=lambda request: httpx2.Response(200, json={"path": request.url.path})
    )

    assert fake_http.get_json(VPIC, service="NHTSA") == {
        "path": "/api/vehicles/DecodeVinValues/7SAYGDEE1PF000000"
    }


def test_fake_rejects_unregistered_requests(fake_http: FakeHttp):
    with pytest.raises(AssertionError, match="Unexpected outbound request"):
        fake_http.get_json("https://example.com/", service="Example")

    assert len(fake_http.unexpected) == 1
    fake_http.unexpected.clear()  # or the fixture fails this test at teardown


# --- In the app -----------------------------------------------------------------------------


def test_app_uses_the_injected_factory(make_client, fake_http: FakeHttp):
    assert make_client().app.state.http is fake_http


def test_app_builds_a_real_factory(tmp_path):
    app = create_app(Settings.from_env({"DATA_DIR": str(tmp_path)}))

    assert type(app.state.http) is Http


def test_upstream_errors_reach_the_phone_in_contract_shape(make_client, fake_http: FakeHttp):
    client = make_client()

    @client.app.get("/api/test-only/vin")
    def _vin(http: HttpDep) -> dict:
        return http.get_json(VPIC, service="NHTSA")

    fake_http.add("GET", VPIC, json={"Count": 1})
    assert client.get("/api/test-only/vin").json() == {"Count": 1}

    fake_http.add("GET", VPIC, error=httpx2.ConnectError)
    response = client.get("/api/test-only/vin")
    assert response.status_code == 502
    assert response.json() == {
        "error": "upstream_failed",
        "message": "NHTSA isn't answering right now. Try again later.",
    }
