"""Drive the Claude connector the way Claude does: register, sign in, swap the code, call /mcp."""

from __future__ import annotations

import base64
import hashlib
import secrets
from typing import Any
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

PASSWORD = "correct horse battery"
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
    "MCP-Protocol-Version": "2025-06-18",
}


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def register(client: TestClient, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "client_name": "Claude",
        "redirect_uris": [CLAUDE_CALLBACK],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    body.update(overrides)
    response = client.post("/oauth/register", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def authorize_params(client_id: str, challenge: str, /, **overrides: str | None) -> dict[str, str]:
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": CLAUDE_CALLBACK,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "state-123",
        "scope": "read",
        "resource": "http://localhost:8080/mcp",
    }
    params.update(overrides)
    return {name: value for name, value in params.items() if value is not None}


def submit(
    client: TestClient,
    params: dict[str, str],
    *,
    email: str = "alex@example.com",
    password: str = PASSWORD,
    decision: str = "allow",
):
    return client.post(
        "/oauth/authorize",
        data={**params, "email": email, "password": password, "decision": decision},
        follow_redirects=False,
    )


def redirect_query(response) -> dict[str, str]:
    assert response.status_code == 303, response.text
    location = response.headers["location"]
    return {name: values[0] for name, values in parse_qs(urlsplit(location).query).items()}


def exchange(
    client: TestClient, client_id: str, code: str, verifier: str | None, /, **overrides: str | None
):
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": CLAUDE_CALLBACK,
        "code_verifier": verifier,
        "client_id": client_id,
        "resource": "http://localhost:8080/mcp",
    }
    form.update(overrides)
    return client.post(
        "/oauth/token", data={name: value for name, value in form.items() if value is not None}
    )


def refresh(client: TestClient, client_id: str, refresh_token: str, /, **overrides: str | None):
    form = {"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id}
    form.update(overrides)
    return client.post(
        "/oauth/token", data={name: value for name, value in form.items() if value is not None}
    )


def get_code(
    client: TestClient,
    *,
    email: str = "alex@example.com",
    password: str = PASSWORD,
    registration: dict[str, Any] | None = None,
    **param_overrides: str | None,
) -> tuple[dict[str, Any], str, str]:
    """Register (unless given a registration), sign in and allow. Returns (client, code,
    verifier)."""
    registration = registration or register(client)
    verifier, challenge = pkce()
    params = authorize_params(registration["client_id"], challenge, **param_overrides)
    query = redirect_query(submit(client, params, email=email, password=password))
    return registration, query["code"], verifier


def connect(client: TestClient, **kwargs: Any) -> dict[str, Any]:
    """The whole Claude connection. Returns the token response plus "client_id"."""
    registration, code, verifier = get_code(client, **kwargs)
    extra = {"resource": kwargs["resource"]} if "resource" in kwargs else {}
    response = exchange(client, registration["client_id"], code, verifier, **extra)
    assert response.status_code == 200, response.text
    return {**response.json(), "client_id": registration["client_id"]}


def mcp(
    client: TestClient,
    token: str | None,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
):
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    all_headers = dict(MCP_HEADERS)
    if token is not None:
        all_headers["Authorization"] = f"Bearer {token}"
    all_headers.update(headers or {})
    return client.post("/mcp", json=body, headers=all_headers)


def call_tool(client: TestClient, token: str, name: str, **arguments: Any) -> dict[str, Any]:
    """A tool's result: {"isError": bool, "data": structuredContent, "text": first text}."""
    response = mcp(client, token, "tools/call", {"name": name, "arguments": arguments})
    assert response.status_code == 200, response.text
    body = response.json()
    assert "error" not in body, body
    result = body["result"]
    return {
        "isError": result.get("isError", False),
        "data": result.get("structuredContent"),
        "text": result["content"][0]["text"] if result.get("content") else "",
    }


def tool_data(client: TestClient, token: str, name: str, **arguments: Any) -> dict[str, Any]:
    result = call_tool(client, token, name, **arguments)
    assert not result["isError"], result["text"]
    return result["data"]
