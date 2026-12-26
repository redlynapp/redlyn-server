"""Request bodies are capped before any route reads them (core/bodylimit.py)."""

from __future__ import annotations

from helpers import signup

from redlyn.core.bodylimit import DEFAULT_LIMIT, BodyLimitMiddleware
from redlyn.main import BODY_LIMITS

BIG = b'{"email": "a@b.co", "password": "' + b"x" * (DEFAULT_LIMIT + 10) + b'"}'


def _too_large(response):
    assert response.status_code == 413, response.text
    assert response.json() == {"error": "too_large", "message": "That request is too large."}


def test_a_big_sign_in_body_is_refused_before_it_is_read(client):
    _too_large(
        client.post("/api/auth/login", content=BIG, headers={"Content-Type": "application/json"})
    )


def test_a_big_body_without_a_token_is_413_not_read_then_401(client):
    _too_large(
        client.post(
            "/api/account/password", content=BIG, headers={"Content-Type": "application/json"}
        )
    )


def test_a_chunked_body_is_counted_and_stopped(client):
    def chunks():  # no Content-Length: the limit is counted as the body arrives
        for _ in range(20):
            yield b" " * 8192

    _too_large(
        client.post(
            "/api/auth/login", content=chunks(), headers={"Content-Type": "application/json"}
        )
    )
    # Apple's notifications get more room than a sign-in, but not without end.
    _too_large(
        client.post(
            "/api/entitlements/app-store-notifications",
            content=b'{"signedPayload": "' + b"x" * (300 * 1024) + b'"}',
            headers={"Content-Type": "application/json"},
        )
    )


def test_small_bodies_still_work(client):
    assert signup(client).status_code == 201


def test_each_route_gets_its_own_limit():
    limits = BodyLimitMiddleware(None, limits=BODY_LIMITS)
    assert limits.limit_for("/api/auth/login") == DEFAULT_LIMIT
    assert limits.limit_for("/api/sync/push") > 5 * 1024 * 1024
    assert limits.limit_for("/api/documents") > 25 * 1024 * 1024
    assert limits.limit_for("/api/documents/") == limits.limit_for("/api/documents")
    assert limits.limit_for("/api/documents/abc/file") == DEFAULT_LIMIT
    assert limits.limit_for("/api/ingest/fuel") > 33 * 1024 * 1024
    assert limits.limit_for("/mcp") == limits.limit_for("/mcp/") == 1024 * 1024
    assert limits.limit_for("/mcpx") == DEFAULT_LIMIT
    assert limits.limit_for("/oauth/register") == 128 * 1024
