"""POST /api/tesla/vehicles/{id}/read: "Read odometer now", against FakeTesla only."""

from datetime import timedelta

import pytest
from garage_kit import account, push_one
from helpers import bearer
from sqlalchemy import select
from tesla_kit import connect, create_car, make_tesla, status

from redlyn.core.ratelimit import RateLimiter
from redlyn.core.timestamps import utcnow
from redlyn.models import TeslaAccount, TeslaCall, TeslaReading
from redlyn.tesla.client import FLEET_URL, TOKEN_URL, Tesla, read_only


def setup(make_client, fake_tesla, **env):
    client, token, user_id = make_tesla(make_client, **env)
    vehicle = connect(client, token)["vehicles"][0]
    car_id = create_car(client, token, vehicle)
    return client, token, user_id, vehicle["id"], car_id


def read(client, token, vehicle_id):
    return client.post(f"/api/tesla/vehicles/{vehicle_id}/read", headers=bearer(token))


def fleet_paths(fake_tesla, since=0):
    requests = fake_tesla.http.requests[since:]
    return [(r.method, r.url.path) for r in requests if "fleet-api" in str(r.url)]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_awake_car_is_read_and_feeds_the_garage(make_client, fake_tesla):
    client, token, user_id, vehicle_id, car_id = setup(make_client, fake_tesla)
    fake_tesla.state("online")
    fake_tesla.reading()
    before = len(fake_tesla.http.requests)
    response = read(client, token, vehicle_id)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["result"] == "read" and body["message"] == "Read 12,345.6 miles."
    assert body["reading"]["odometer"] == 12345.6 and body["reading"]["carId"] == car_id
    assert body["vehicle"]["state"] == "online"
    assert body["vehicle"]["lastReading"]["id"] == body["reading"]["id"]
    # The summary first, then vehicle_data for just the two blocks. Nothing else.
    vin = fake_tesla.VIN
    assert fleet_paths(fake_tesla, before) == [
        ("GET", f"/api/1/vehicles/{vin}"),
        ("GET", f"/api/1/vehicles/{vin}/vehicle_data"),
    ]
    assert dict(fake_tesla.http.requests[-1].url.params) == {
        "endpoints": "vehicle_state;charge_state"
    }
    garage = client.get("/api/garage/status", headers=bearer(token)).json()
    assert garage["cars"][0]["odometerEstimate"] == 12345.6
    pulled = client.get("/api/sync/pull", headers=bearer(token)).json()["changes"]
    assert any(c["type"] == "teslaReading" for c in pulled)
    assert status(client, token)["lastReading"]["odometer"] == 12345.6
    with client.app.state.sessionmaker() as db:
        calls = db.scalars(select(TeslaCall.endpoint).where(TeslaCall.user_id == user_id)).all()
        assert calls[-2:] == ["vehicle", "vehicle_data"]


@pytest.mark.parametrize(
    "state,result,words",
    [
        ("asleep", "asleep", "doesn't wake your car"),
        ("offline", "offline", "offline"),
        ("unknown", "unknown", "left it alone"),
        ("unexpected", "unknown", "left it alone"),
    ],
)
def test_a_car_that_isnt_awake_is_never_asked_for_data(
    make_client, fake_tesla, state, result, words
):
    client, token, _, vehicle_id, _ = setup(make_client, fake_tesla)
    fake_tesla.state(state)
    before = len(fake_tesla.http.requests)
    body = read(client, token, vehicle_id).json()
    assert body["result"] == result and words in body["message"]
    assert body["reading"] is None
    assert fleet_paths(fake_tesla, before) == [("GET", f"/api/1/vehicles/{fake_tesla.VIN}")]
    assert not any(
        "vehicle_data" in r.url.path or "wake_up" in r.url.path or "command" in r.url.path
        for r in fake_tesla.http.requests
    )
    assert status(client, token)["lastReading"] is None


def test_a_car_that_falls_asleep_mid_read_is_left_alone(make_client, fake_tesla):
    client, token, _, vehicle_id, _ = setup(make_client, fake_tesla)
    fake_tesla.state("online")
    fake_tesla.http.add(
        "GET",
        fake_tesla.FLEET + f"/api/1/vehicles/{fake_tesla.VIN}/vehicle_data",
        status=408,
        json={},
    )
    body = read(client, token, vehicle_id).json()
    assert body["result"] == "asleep" and "went to sleep" in body["message"]
    after = status(client, token)
    assert after["errors"] == [] and after["vehicles"][0]["state"] == "asleep"


def test_over_todays_limit_makes_no_call(make_client, fake_tesla):
    # Connecting spends 2 calls (token exchange, vehicle list); a read needs 2 more.
    client, token, _, vehicle_id, _ = setup(make_client, fake_tesla, TESLA_DAILY_CALL_LIMIT="3")
    fake_tesla.state("online")
    fake_tesla.reading()
    before = len(fake_tesla.http.requests)
    response = read(client, token, vehicle_id)
    assert response.status_code == 429
    assert response.json() == {
        "error": "tesla_budget_exceeded",
        "message": "Today's Tesla limit is used up. Redlyn reads your car again tomorrow.",
    }
    assert len(fake_tesla.http.requests) == before


def test_over_todays_budget_in_cents_makes_no_call(make_client, fake_tesla):
    # 1 cent reserves 5 data calls; spend 4 on looking for cars, then a read can't fit.
    client, token, _, vehicle_id, _ = setup(make_client, fake_tesla, TESLA_DAILY_BUDGET_CENTS="1")
    for _ in range(3):
        assert client.get("/api/tesla/vehicles", headers=bearer(token)).status_code == 200
    before = len(fake_tesla.http.requests)
    response = read(client, token, vehicle_id)
    assert response.status_code == 429 and response.json()["error"] == "tesla_budget_exceeded"
    assert len(fake_tesla.http.requests) == before


def test_tesla_asking_to_wait_makes_no_call(make_client, fake_tesla):
    client, token, user_id, vehicle_id, _ = setup(make_client, fake_tesla)
    with client.app.state.sessionmaker() as db:
        db.get(TeslaAccount, user_id).retry_after = utcnow() + timedelta(minutes=10)
        db.commit()
    before = len(fake_tesla.http.requests)
    response = read(client, token, vehicle_id)
    assert response.status_code == 429 and response.json()["error"] == "tesla_rate_limited"
    assert int(response.headers["retry-after"]) > 500
    assert len(fake_tesla.http.requests) == before


def test_once_a_minute_per_user(make_client, fake_tesla):
    client, token, _, vehicle_id, _ = setup(make_client, fake_tesla)
    clock = Clock()
    client.app.state.limiter = RateLimiter(clock=clock)
    fake_tesla.state("asleep")
    assert read(client, token, vehicle_id).status_code == 200
    before = len(fake_tesla.http.requests)
    second = read(client, token, vehicle_id)
    assert second.status_code == 429
    assert second.json()["error"] == "rate_limited"
    assert "Try again in a minute" in second.json()["message"]
    assert int(second.headers["retry-after"]) <= 60
    assert len(fake_tesla.http.requests) == before
    clock.now += 61
    assert read(client, token, vehicle_id).status_code == 200


def test_a_later_read_the_same_day_updates_that_days_reading(make_client, fake_tesla):
    client, token, user_id, vehicle_id, car_id = setup(make_client, fake_tesla)
    clock = Clock()
    client.app.state.limiter = RateLimiter(clock=clock)
    fake_tesla.state("online")
    earlier = utcnow() - timedelta(seconds=30)
    fake_tesla.reading(odometer=12345.6, timestamp=int(earlier.timestamp() * 1000))
    first = read(client, token, vehicle_id).json()["reading"]
    clock.now += 61
    fake_tesla.reading(odometer=12371.2, timestamp=int(utcnow().timestamp() * 1000))
    second = read(client, token, vehicle_id).json()["reading"]
    assert second["id"] == first["id"] and second["odometer"] == 12371.2
    assert second["readAt"] > first["readAt"]
    with client.app.state.sessionmaker() as db:
        rows = db.scalars(select(TeslaReading).where(TeslaReading.user_id == user_id)).all()
        assert len(rows) == 1 and rows[0].car_id == car_id
    garage = client.get("/api/garage/status", headers=bearer(token)).json()
    assert garage["cars"][0]["odometerEstimate"] == 12371.2


def test_refusals_before_any_tesla_call(make_client, fake_tesla):
    client, token, user_id, vehicle_id, car_id = setup(make_client, fake_tesla)
    before = len(fake_tesla.http.requests)
    assert read(client, token, "not-a-vehicle").status_code == 404
    # The car's VIN changes: the link is stale, so there's nothing to read into.
    push_one(client, token, "car", car_id, vin="1HGCM82633A004352")
    response = read(client, token, vehicle_id)
    assert response.status_code == 409 and response.json()["error"] == "tesla_car_missing"
    client.post("/api/tesla/disconnect", headers=bearer(token))
    response = read(client, token, vehicle_id)
    assert response.status_code == 409 and response.json()["error"] == "tesla_not_connected"
    assert len(fake_tesla.http.requests) == before


def test_disabled_server_refuses(make_client, fake_tesla):
    client = make_client()
    token, _ = account(client)
    response = read(client, token, "any")
    assert response.status_code == 503 and response.json()["error"] == "tesla_disabled"
    assert fake_tesla.http.requests == []


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", "/api/1/vehicles/7SAYGDEE1PF000000/wake_up"),
        ("POST", "/api/1/vehicles/7SAYGDEE1PF000000/command/honk_horn"),
        ("GET", "/api/1/vehicles/7SAYGDEE1PF000000/wake_up"),
        ("GET", "/api/1/vehicles/7SAYGDEE1PF000000/vehicle_data/../wake_up"),
        ("GET", "/api/1/vehicles/7SAYGDEE1PF000000/fleet_telemetry_config"),
        ("GET", "/api/1/vehicles/7SAYGDEE1PF000000/nearby_charging_sites"),
        ("POST", "/api/1/vehicles"),
        ("GET", "/api/1/partner_accounts"),
    ],
)
def test_the_client_can_only_read(method, path):
    assert not read_only(method, FLEET_URL + path)


def test_the_client_allows_exactly_its_reads():
    vin = "7SAYGDEE1PF000000"
    assert read_only("POST", TOKEN_URL)
    for path in ("", f"/{vin}", f"/{vin}/vehicle_data"):
        assert read_only("GET", FLEET_URL + "/api/1/vehicles" + path)
    assert not read_only("GET", "https://example.com/api/1/vehicles")


def test_a_wake_path_is_refused_before_any_request_or_reservation(make_client, fake_tesla):
    client, token, user_id, _, _ = setup(make_client, fake_tesla)
    before = len(fake_tesla.http.requests)
    with client.app.state.sessionmaker() as db:
        calls = db.query(TeslaCall).count()
        account = db.get(TeslaAccount, user_id)
        tesla = Tesla(db, fake_tesla.http, client.app.state.settings, account, utcnow())
        with pytest.raises(ValueError, match="only reads"):
            tesla.get(f"/api/1/vehicles/{fake_tesla.VIN}/wake_up", "vehicle")
        assert db.query(TeslaCall).count() == calls
    assert len(fake_tesla.http.requests) == before
