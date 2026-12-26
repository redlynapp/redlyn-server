"""Claude review, finding 4: Tesla answers every vehicle call with 412 until the app's domain
is registered, and nothing did that or said why it failed."""

import json
import stat
from urllib.parse import parse_qs

import httpx2
from cryptography.hazmat.primitives import serialization
from helpers import bearer
from tesla_kit import connect, make_tesla, status

from redlyn.tesla import registration
from redlyn.tesla.registration import WELL_KNOWN, main

FLEET = "https://fleet-api.prd.na.vn.cloud.tesla.com"
TOKEN = "https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3/token"


def run(settings, http, *argv):
    lines = []
    code = main(list(argv), settings=settings, http=http, out=lines.append)
    return code, "\n".join(lines)


def tesla_server(make_client):
    client, token, _ = make_tesla(make_client, PUBLIC_URL="https://redlyn.example.com")
    return client, token, client.app.state.settings


def test_keygen_makes_one_private_pair_and_the_server_serves_the_public_key(make_client, fake_http):
    client, _, settings = tesla_server(make_client)
    assert client.get(WELL_KNOWN).status_code == 404
    code, said = run(settings, fake_http, "keygen")
    assert code == 0 and "https://redlyn.example.com" + WELL_KNOWN in said
    private = registration.key_dir(settings) / "private-key.pem"
    assert stat.S_IMODE(private.stat().st_mode) == 0o600
    assert stat.S_IMODE(registration.key_dir(settings).stat().st_mode) == 0o700
    key = serialization.load_pem_private_key(private.read_bytes(), None)
    assert key.curve.name == "secp256r1"
    served = client.get(WELL_KNOWN)
    assert served.status_code == 200
    assert served.text.encode() == registration.public_key_pem(settings)
    assert b"PRIVATE" not in served.content
    before = private.read_bytes()
    assert run(settings, fake_http, "keygen") == (
        0,
        f"Keys already exist in {registration.key_dir(settings)}; nothing changed.",
    )
    assert private.read_bytes() == before
    assert fake_http.requests == []


def test_register_checks_the_key_is_reachable_then_registers_the_domain(make_client, fake_http):
    _, _, settings = tesla_server(make_client)
    run(settings, fake_http, "keygen")
    pem = registration.public_key_pem(settings)
    fake_http.add("GET", "https://redlyn.example.com" + WELL_KNOWN, text=pem.decode())
    fake_http.add("POST", TOKEN, json={"access_token": "partner-token", "expires_in": 3600})
    registered = []
    fake_http.add(
        "POST",
        FLEET + "/api/1/partner_accounts",
        handler=lambda r: registered.append(r) or httpx2.Response(200, json={"response": {}}),
    )
    code, said = run(settings, fake_http, "register")
    assert code == 0, said
    assert "Registered redlyn.example.com" in said
    form = {k: v[0] for k, v in parse_qs(fake_http.requests[1].content.decode()).items()}
    assert form["grant_type"] == "client_credentials"
    assert form["audience"] == FLEET
    assert form["client_id"] == "fake-client-id"
    assert json.loads(registered[0].content) == {"domain": "redlyn.example.com"}
    assert registered[0].headers["authorization"] == "Bearer partner-token"


def test_register_stops_in_plain_words_when_the_key_isnt_served(make_client, fake_http):
    _, _, settings = tesla_server(make_client)
    assert run(settings, fake_http, "register")[1].startswith("Make the key pair first")
    run(settings, fake_http, "keygen")
    fake_http.add("GET", "https://redlyn.example.com" + WELL_KNOWN, status=404, text="no")
    code, said = run(settings, fake_http, "register")
    assert code == 1 and "/.well-known/" in said
    assert not any("partner_accounts" in str(r.url) for r in fake_http.requests)


def test_register_reports_a_refusal(make_client, fake_http):
    _, _, settings = tesla_server(make_client)
    run(settings, fake_http, "keygen")
    pem = registration.public_key_pem(settings).decode()
    fake_http.add("GET", "https://redlyn.example.com" + WELL_KNOWN, text=pem)
    fake_http.add("POST", TOKEN, json={"access_token": "partner-token"})
    fake_http.add("POST", FLEET + "/api/1/partner_accounts", status=400, json={"error": "x"})
    code, said = run(settings, fake_http, "register")
    assert code == 1 and "allowed origin" in said


def test_check_compares_teslas_key_with_this_servers(make_client, fake_http):
    _, _, settings = tesla_server(make_client)
    run(settings, fake_http, "keygen")
    point = (
        serialization.load_pem_public_key(registration.public_key_pem(settings))
        .public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        .hex()
    )
    fake_http.add("POST", TOKEN, json={"access_token": "partner-token"})
    url = FLEET + "/api/1/partner_accounts/public_key"
    fake_http.add("GET", url, json={"response": {"public_key": point}})
    assert "with this server's public key" in run(settings, fake_http, "check")[1]
    fake_http.add("GET", url, json={"response": {"public_key": "04" + "00" * 64}})
    assert "different key" in run(settings, fake_http, "check")[1]
    fake_http.add("GET", url, status=404, json={})
    assert "run register" in run(settings, fake_http, "check")[1]


def test_an_unregistered_app_says_so_instead_of_tesla_isnt_answering(make_client, fake_tesla):
    client, token, _ = make_tesla(make_client)
    fake_tesla.http.add(
        "GET",
        fake_tesla.FLEET + "/api/1/vehicles",
        status=412,
        json={"error": "Account must be registered in the current region"},
    )
    connect(client, token)
    response = client.get("/api/tesla/vehicles", headers=bearer(token))
    assert response.status_code == 503
    assert response.json()["error"] == "tesla_not_registered"
    assert "registration" in response.json()["message"]
    assert any("registered" in e for e in status(client, token)["errors"])


def test_an_account_outside_north_america_is_named(make_client, fake_tesla):
    client, token, _ = make_tesla(make_client)
    connect(client, token)
    fake_tesla.http.add("GET", fake_tesla.FLEET + "/api/1/vehicles", status=421, json={})
    response = client.get("/api/tesla/vehicles", headers=bearer(token))
    assert response.json()["error"] == "tesla_wrong_region"
