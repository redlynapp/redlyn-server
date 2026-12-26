import io
import json
import zipfile
from datetime import timedelta
from zoneinfo import ZoneInfo

import httpx2
import pytest
from garage_kit import account, add_trip, created, push_one, set_timezone
from helpers import bearer
from sqlalchemy import select
from tesla_kit import connect, create_car, make_tesla, status

from redlyn.core.timestamps import utcnow
from redlyn.jobs import runner
from redlyn.models import TeslaCall, TeslaReading, TeslaVehicle, User
from redlyn.reports.odometer import readings_for_cars
from redlyn.tesla.jobs import due


def run(client, now=None):
    outcomes = runner.run_now(client.app, "tesla_odometer", now or utcnow())
    assert all(o.status == "ok" for o in outcomes), outcomes
    return outcomes


def setup(make_client, fake_tesla, **env):
    client, token, user_id = make_tesla(make_client, **env)
    vehicle = connect(client, token)["vehicles"][0]
    car_id = create_car(client, token, vehicle)
    return client, token, user_id, car_id


@pytest.mark.parametrize("state", ["asleep", "offline", "unknown", "unexpected"])
def test_sleeping_and_offline_cars_never_read_or_wake(make_client, fake_tesla, state):
    client, token, _, _ = setup(make_client, fake_tesla)
    fake_tesla.state(state)
    assert "skipped 1" in run(client)[0].detail
    assert not any(
        "vehicle_data" in r.url.path or "wake_up" in r.url.path for r in fake_tesla.http.requests
    )
    assert status(client, token)["lastReading"] is None


def test_online_reading_feeds_garage_reports_sync_and_export(make_client, fake_tesla):
    client, token, user_id, car_id = setup(make_client, fake_tesla)
    now = utcnow()
    at = now - timedelta(hours=1)
    fake_tesla.state("online")
    fake_tesla.reading(timestamp=int(at.timestamp() * 1000))
    add_trip(client, user_id, car_id, now - timedelta(minutes=30), 12.0)
    assert "Saved 1" in run(client, now)[0].detail
    data_call = fake_tesla.http.requests[-1]
    assert dict(data_call.url.params) == {"endpoints": "vehicle_state;charge_state"}
    assert data_call.method == "GET"
    reading = status(client, token)["lastReading"]
    assert reading["odometer"] == 12345.6 and reading["batteryLevel"] == 72
    assert reading["chargingState"] == "Disconnected"
    assert reading["readAt"].endswith("Z") and "." not in reading["readAt"]
    garage = client.get("/api/garage/status", headers=bearer(token)).json()
    assert garage["cars"][0]["odometerEstimate"] == 12357.6
    with client.app.state.sessionmaker() as db:
        rows = readings_for_cars(db, user_id, [car_id], ZoneInfo("UTC"))[car_id]
        # Reports carry a timed reading to the end of its day, so the
        # 12-mile drive after it counts when it's on the same day.
        same_day = at.date() == (now - timedelta(minutes=30)).date()
        assert rows[-1].source == "tesla"
        assert rows[-1].odometer == pytest.approx(12357.6 if same_day else 12345.6)
        saved = db.scalar(select(TeslaReading).where(TeslaReading.user_id == user_id))
        assert saved.sync_seq > 0 and saved.field_clock["odometer"]
    pull = client.get("/api/sync/pull", headers=bearer(token)).json()["changes"]
    assert any(c["type"] == "teslaReading" and c["record"]["id"] == reading["id"] for c in pull)
    assert (
        push_one(client, token, "teslaReading", reading["id"], odometer=1)["status"] == "rejected"
    )
    response = client.get("/api/export", headers=bearer(token))
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        exported = archive.read("redlyn-export.json")
    assert json.loads(exported)["records"]["teslaReading"][0]["odometer"] == 12345.6
    assert b"latitude" not in exported
    assert status(client, token)["usage"]["calls"] == 4


def test_repeated_manual_runs_do_not_poll_twice_and_history_survives_disconnect(
    make_client, fake_tesla
):
    client, token, user_id, car_id = setup(make_client, fake_tesla)
    fake_tesla.state("online")
    fake_tesla.reading()
    now = utcnow()
    run(client, now)
    count = len(fake_tesla.http.requests)
    run(client, now + timedelta(seconds=1))
    assert len(fake_tesla.http.requests) == count
    client.post("/api/tesla/disconnect", headers=bearer(token))
    assert run(client, now + timedelta(days=1)) == []
    with client.app.state.sessionmaker() as db:
        assert (
            len(db.scalars(select(TeslaReading).where(TeslaReading.user_id == user_id)).all()) == 1
        )
        assert readings_for_cars(db, user_id, [car_id], ZoneInfo("UTC"))[car_id]


def test_daily_schedule_uses_local_time_and_scheduler_deduplicates(
    make_client, fake_tesla, monkeypatch
):
    from redlyn.jobs import tasks
    from redlyn.tesla.jobs import JOB

    client, _, user_id, _ = setup(make_client, fake_tesla)
    set_timezone(client, user_id, "America/Los_Angeles")
    acc = runner.load_accounts(client.app.state.sessionmaker)[0]
    evening = utcnow().astimezone(acc.zone).replace(hour=18, minute=0, second=0)
    assert due(evening - timedelta(seconds=1), acc) is None
    assert due(evening, acc) == evening.date().isoformat()
    fake_tesla.state("asleep")
    monkeypatch.setattr(runner, "JOBS", {JOB.name: tasks.JOBS[JOB.name]})
    first = runner.run_due(client.app, evening)
    assert len(first) == 1 and first[0].status == "ok"
    assert runner.run_due(client.app, evening + timedelta(minutes=1)) == []
    assert len(runner.run_due(client.app, evening + timedelta(days=1))) == 1


@pytest.mark.parametrize("problem", ["unlinked", "deleted", "sold", "disabled"])
def test_ineligible_vehicles_and_users_make_no_calls(make_client, fake_tesla, problem):
    client, token, user_id, car_id = setup(make_client, fake_tesla)
    if problem == "deleted":
        push_one(client, token, "car", car_id, deleted=True)
    if problem == "sold":
        push_one(client, token, "car", car_id, soldOn=utcnow().date().isoformat())
    if problem == "unlinked":
        push_one(client, token, "car", car_id, vin="1HGCM82633A004352")
    if problem == "disabled":
        with client.app.state.sessionmaker() as db:
            db.get(User, user_id).disabled_at = utcnow()
            db.commit()
    count = len(fake_tesla.http.requests)
    run(client)
    assert len(fake_tesla.http.requests) == count


def test_vehicle_falling_asleep_between_calls_is_not_retried(make_client, fake_tesla):
    client, token, _, _ = setup(make_client, fake_tesla)
    fake_tesla.state("online")
    fake_tesla.http.add(
        "GET",
        fake_tesla.FLEET + f"/api/1/vehicles/{fake_tesla.VIN}/vehicle_data",
        status=408,
        json={},
    )
    now = utcnow()
    # Tesla's 408: the car went to sleep after the summary. Not an error; it's left alone.
    assert "skipped 1" in run(client, now)[0].detail
    count = len(fake_tesla.http.requests)
    run(client, now + timedelta(seconds=1))
    assert len(fake_tesla.http.requests) == count
    after = status(client, token)
    assert after["errors"] == [] and after["lastReading"] is None
    assert after["vehicles"][0]["state"] == "asleep"


@pytest.mark.parametrize("value", [-1, "not-a-number", None, True])
def test_bad_odometer_does_not_corrupt_garage(make_client, fake_tesla, value):
    client, token, _, _ = setup(make_client, fake_tesla)
    fake_tesla.state("online")
    fake_tesla.reading(odometer=value)
    assert "failed 1" in run(client)[0].detail
    assert status(client, token)["lastReading"] is None


def test_failure_for_one_vehicle_does_not_lose_other_readings(make_client, fake_tesla):
    fake_tesla.inventory.append({"vin": "7SAYGDEE1PF000001", "display_name": "Second"})
    client, token, user_id, _ = setup(make_client, fake_tesla)
    for vehicle in status(client, token)["vehicles"]:
        create_car(client, token, vehicle)
    fake_tesla.state("online")
    fake_tesla.reading()
    fake_tesla.http.add(
        "GET", fake_tesla.FLEET + "/api/1/vehicles/7SAYGDEE1PF000001", error=httpx2.ReadTimeout
    )
    assert "Saved 1" in run(client)[0].detail
    with client.app.state.sessionmaker() as db:
        assert (
            len(db.scalars(select(TeslaReading).where(TeslaReading.user_id == user_id)).all()) == 1
        )
        assert len(db.scalars(select(TeslaCall).where(TeslaCall.user_id == user_id)).all()) == 5


def test_reading_isolation_and_account_delete_cascades(make_client, fake_tesla):
    client, token, user_id, car_id = setup(make_client, fake_tesla, SIGNUPS_ALLOWED="true")
    other, other_id = account(client, "other@example.com")
    created(client, other, "car", name="Other", vin=fake_tesla.VIN)
    fake_tesla.state("online")
    fake_tesla.reading()
    run(client)
    with client.app.state.sessionmaker() as db:
        assert not readings_for_cars(db, other_id, [car_id], ZoneInfo("UTC"))
    assert status(client, other)["lastReading"] is None
    # Remove the nonadmin first, so deleting the sole admin remains allowed.
    for auth in (other, token):
        assert (
            client.request(
                "DELETE",
                "/api/account",
                json={"password": "correct horse battery"},
                headers=bearer(auth),
            ).status_code
            == 204
        )
    with client.app.state.sessionmaker() as db:
        for model in (TeslaCall, TeslaVehicle, TeslaReading):
            assert not db.scalars(select(model).where(model.user_id == user_id)).all()


def test_car_deleted_during_data_request_does_not_get_a_reading(make_client, fake_tesla):
    client, token, user_id, car_id = setup(make_client, fake_tesla)
    fake_tesla.state("online")

    def answer(request):
        from redlyn.models import Car

        with client.app.state.sessionmaker() as db:
            db.get(Car, car_id).deleted_at = utcnow()
            db.commit()
        return httpx2.Response(
            200,
            json={
                "response": {
                    "vehicle_state": {"odometer": 20000},
                    "charge_state": {},
                }
            },
        )

    fake_tesla.http.add(
        "GET", fake_tesla.FLEET + f"/api/1/vehicles/{fake_tesla.VIN}/vehicle_data", handler=answer
    )
    assert "skipped 1" in run(client)[0].detail
    assert status(client, token)["lastReading"] is None
    with client.app.state.sessionmaker() as db:
        assert not db.scalars(select(TeslaReading).where(TeslaReading.user_id == user_id)).all()
