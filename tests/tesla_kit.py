"""Helpers that authorize through the real Tesla routes, using FakeHttp only."""

from urllib.parse import parse_qs, urlsplit

from cryptography.fernet import Fernet
from garage_kit import account
from helpers import bearer


def make_tesla(make_client, **env):
    client = make_client(
        TESLA_CLIENT_ID="fake-client-id",
        TESLA_CLIENT_SECRET="fake-client-secret",
        TESLA_TOKEN_KEY=Fernet.generate_key().decode(),
        **env,
    )
    token, user_id = account(client)
    return client, token, user_id


def start(client, token):
    response = client.get("/api/tesla/connect", headers=bearer(token))
    assert response.status_code == 200, response.text
    return {k: v[0] for k, v in parse_qs(urlsplit(response.json()["authorizeUrl"]).query).items()}


def callback(client, **params):
    """Tesla's redirect, as the sign-in sheet's browser makes it: no sign-in. Returns the
    query the server redirects the sheet to (redlyn://tesla/done?...)."""
    response = client.get("/api/tesla/callback", params=params, follow_redirects=False)
    assert response.status_code == 302, response.text
    target = urlsplit(response.headers["location"])
    assert (target.scheme, target.netloc, target.path) == ("redlyn", "tesla", "/done")
    return {k: v[0] for k, v in parse_qs(target.query).items()}


def finish(client, token, handoff):
    return client.post("/api/tesla/finish", json={"handoff": handoff}, headers=bearer(token))


def connect(client, token):
    query = start(client, token)
    back = callback(client, state=query["state"], code="fake-code")
    response = finish(client, token, back["handoff"])
    assert response.status_code == 200, response.text
    return response.json()


def status(client, token):
    response = client.get("/api/tesla/status", headers=bearer(token))
    assert response.status_code == 200, response.text
    return response.json()


def create_car(client, token, vehicle):
    response = client.post(
        f"/api/tesla/vehicles/{vehicle['id']}/link", json={"createCar": True}, headers=bearer(token)
    )
    assert response.status_code == 200, response.text
    return response.json()["carId"]
