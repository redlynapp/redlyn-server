from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from email.utils import format_datetime

import pytest
from fastapi.testclient import TestClient
from helpers import bearer
from tesla_kit import connect, make_tesla, status

from redlyn.core.timestamps import utcnow
from redlyn.main import create_app
from redlyn.models import TeslaAccount


@pytest.mark.parametrize(
    "setting,limit,allowed",
    [("TESLA_DAILY_CALL_LIMIT", "2", 0), ("TESLA_DAILY_BUDGET_CENTS", "1", 4)],
)
def test_budget_stops_before_sending_and_survives_restart(
    make_client, fake_tesla, fake_claude, setting, limit, allowed
):
    client, token, _ = make_tesla(make_client, **{setting: limit})
    connect(client, token)
    for _ in range(allowed):
        assert client.get("/api/tesla/vehicles", headers=bearer(token)).status_code == 200
    before = len(fake_tesla.http.requests)
    with TestClient(
        create_app(client.app.state.settings, http=fake_tesla.http, ai=fake_claude)
    ) as restarted:
        response = restarted.get("/api/tesla/vehicles", headers=bearer(token))
        assert response.status_code == 429, response.text
        assert response.json()["error"] == "tesla_budget_exceeded"
    assert len(fake_tesla.http.requests) == before
    assert status(client, token)["usage"]["calls"] == before


@pytest.mark.parametrize("header", ["3600", "date", "invalid"])
def test_429_backoff_is_persisted_and_applies_before_next_call(make_client, fake_tesla, header):
    client, token, user_id = make_tesla(make_client)
    connect(client, token)
    retry_after = format_datetime(utcnow() + timedelta(hours=1)) if header == "date" else header
    fake_tesla.http.add(
        "GET",
        fake_tesla.FLEET + "/api/1/vehicles",
        status=429,
        json={},
        headers={"Retry-After": retry_after},
    )
    first = client.get("/api/tesla/vehicles", headers=bearer(token))
    assert first.status_code == 429 and int(first.headers["retry-after"]) >= 60
    before = len(fake_tesla.http.requests)
    assert client.get("/api/tesla/vehicles", headers=bearer(token)).status_code == 429
    assert len(fake_tesla.http.requests) == before
    with client.app.state.sessionmaker() as db:
        assert db.get(TeslaAccount, user_id).retry_after > utcnow()
    assert status(client, token)["retryAfter"]


def test_local_rate_limit_stops_burst(make_client, fake_tesla):
    client, token, _ = make_tesla(
        make_client, TESLA_DAILY_CALL_LIMIT="100", TESLA_DAILY_BUDGET_CENTS="100"
    )
    connect(client, token)
    for _ in range(28):
        assert client.get("/api/tesla/vehicles", headers=bearer(token)).status_code == 200
    assert (
        client.get("/api/tesla/vehicles", headers=bearer(token)).json()["error"]
        == "tesla_rate_limited"
    )
    assert len(fake_tesla.http.requests) == 30


def test_concurrent_refresh_only_spends_refresh_token_once(make_client, fake_tesla):
    client, token, user_id = make_tesla(make_client)
    connect(client, token)
    with client.app.state.sessionmaker() as db:
        db.get(TeslaAccount, user_id).expires_at = utcnow() - timedelta(seconds=1)
        db.commit()
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(
            pool.map(lambda _: client.get("/api/tesla/vehicles", headers=bearer(token)), range(2))
        )
    assert [r.status_code for r in responses] == [200, 200]
    assert len(fake_tesla.tokens) == 2  # code exchange and a single refresh
