"""The read booked after a finished drive (tesla/after_drive.py), against FakeTesla only."""

from datetime import timedelta

import pytest
from garage_kit import change, created, push, push_one, uid
from helpers import bearer
from sqlalchemy import select
from tesla_kit import connect, create_car, make_tesla, status

from redlyn.core.timestamps import format_utc, utcnow
from redlyn.jobs import runner
from redlyn.models import JobRun, TeslaReading, Trip, User
from redlyn.tesla import after_drive


def setup(make_client, fake_tesla, **env):
    client, token, user_id = make_tesla(make_client, **env)
    vehicle = connect(client, token)["vehicles"][0]
    car_id = create_car(client, token, vehicle)
    return client, token, user_id, car_id


def drive(car_id, *, ended=None, trip_id=None, miles=12.4):
    ended = ended or utcnow() - timedelta(seconds=20)
    return change(
        "trip",
        trip_id or uid(),
        carId=car_id,
        startedAt=format_utc(ended - timedelta(minutes=25)),
        endedAt=format_utc(ended),
        miles=miles,
    )


def booked(client, user_id):
    with client.app.state.sessionmaker() as db:
        return db.scalars(
            select(JobRun)
            .where(JobRun.job == after_drive.NAME, JobRun.user_id == user_id)
            .order_by(JobRun.id)
        ).all()


def run_later(client, minutes=2):
    return runner.run_booked(client.app, utcnow() + timedelta(minutes=minutes))


def fleet_calls(fake_tesla, since):
    return [r.url.path for r in fake_tesla.http.requests[since:] if "fleet-api" in str(r.url)]


def test_a_finished_drive_books_one_read_that_runs_90_seconds_later(make_client, fake_tesla):
    client, token, user_id, car_id = setup(make_client, fake_tesla)
    fake_tesla.state("online")
    fake_tesla.reading(odometer=20412.8)
    before = len(fake_tesla.http.requests)
    trip = drive(car_id)
    pushed_at = utcnow()
    assert push(client, token, trip)[0]["status"] == "created"
    assert len(fake_tesla.http.requests) == before, "booking never calls Tesla"
    (run,) = booked(client, user_id)
    assert run.status == "scheduled" and run.run_key == trip["id"]
    wait = (run.started_at - pushed_at).total_seconds()
    assert 85 <= wait <= 95
    # Not yet due: nothing runs.
    assert runner.run_booked(client.app, utcnow()) == []
    assert len(fake_tesla.http.requests) == before
    (outcome,) = run_later(client)
    assert outcome.status == "ok" and outcome.detail == "Read Model Y: 20,412.8 mi."
    assert fleet_calls(fake_tesla, before) == [
        f"/api/1/vehicles/{fake_tesla.VIN}",
        f"/api/1/vehicles/{fake_tesla.VIN}/vehicle_data",
    ]
    (run,) = booked(client, user_id)
    assert run.status == "ok" and run.finished_at is not None
    assert status(client, token)["lastReading"]["odometer"] == 20412.8
    # It ran once; a later tick finds nothing.
    assert run_later(client, minutes=5) == []


def test_retried_and_edited_pushes_never_book_twice(make_client, fake_tesla):
    client, token, user_id, car_id = setup(make_client, fake_tesla)
    trip = drive(car_id)
    push(client, token, trip)
    push(client, token, trip)  # the phone didn't get the answer and sends it again
    push_one(client, token, "trip", trip["id"], purpose="Parts run")
    assert len(booked(client, user_id)) == 1
    fake_tesla.state("asleep")
    before = len(fake_tesla.http.requests)
    run_later(client)
    # After the run (the car was asleep, so no reading), the same drive still books nothing.
    push(client, token, trip)
    assert len(booked(client, user_id)) == 1
    assert fleet_calls(fake_tesla, before) == [f"/api/1/vehicles/{fake_tesla.VIN}"]


def test_an_asleep_car_is_never_asked_for_data_or_woken(make_client, fake_tesla):
    client, token, user_id, car_id = setup(make_client, fake_tesla)
    fake_tesla.state("asleep")
    push(client, token, drive(car_id))
    before = len(fake_tesla.http.requests)
    (outcome,) = run_later(client)
    assert outcome.detail == "Model Y is asleep; left it alone."
    assert fleet_calls(fake_tesla, before) == [f"/api/1/vehicles/{fake_tesla.VIN}"]
    assert not any(
        "vehicle_data" in r.url.path or "wake_up" in r.url.path or "command" in r.url.path
        for r in fake_tesla.http.requests
    )


def test_skipped_when_the_car_was_read_in_the_last_two_hours(make_client, fake_tesla):
    client, token, user_id, car_id = setup(make_client, fake_tesla)
    fake_tesla.state("online")
    fake_tesla.reading(timestamp=int((utcnow() - timedelta(minutes=50)).timestamp() * 1000))
    push(client, token, drive(car_id))
    run_later(client)
    before = len(fake_tesla.http.requests)
    # The next drive, 50 minutes after that reading: fresh enough, no booking, no call.
    push(client, token, drive(car_id))
    assert len(booked(client, user_id)) == 1
    assert run_later(client, minutes=4) == []
    assert len(fake_tesla.http.requests) == before


@pytest.mark.parametrize("which", ["impala", "no_car", "old_drive", "deleted_link"])
def test_skipped_when_not_linked_or_not_a_fresh_drive(make_client, fake_tesla, which):
    client, token, user_id, car_id = setup(make_client, fake_tesla)
    trip = drive(car_id)
    if which == "impala":
        impala = created(client, token, "car", name="Impala")
        trip = drive(impala["id"])
    if which == "no_car":
        trip = drive(None)
    if which == "old_drive":
        trip = drive(car_id, ended=utcnow() - timedelta(hours=3))
    if which == "deleted_link":
        client.post("/api/tesla/disconnect", headers=bearer(token))
    before = len(fake_tesla.http.requests)
    push(client, token, trip)
    assert booked(client, user_id) == []
    assert run_later(client) == []
    assert len(fake_tesla.http.requests) == before


def test_skipped_when_todays_limit_cant_fit_a_read(make_client, fake_tesla):
    # Connecting spends 2 of 3 calls; a read needs 2.
    client, token, user_id, car_id = setup(make_client, fake_tesla, TESLA_DAILY_CALL_LIMIT="3")
    push(client, token, drive(car_id))
    assert booked(client, user_id) == []


def test_limit_used_up_between_booking_and_run_makes_no_call(make_client, fake_tesla):
    client, token, user_id, car_id = setup(make_client, fake_tesla, TESLA_DAILY_CALL_LIMIT="5")
    push(client, token, drive(car_id))
    assert len(booked(client, user_id)) == 1
    assert client.get("/api/tesla/vehicles", headers=bearer(token)).status_code == 200
    assert client.get("/api/tesla/vehicles", headers=bearer(token)).status_code == 200
    before = len(fake_tesla.http.requests)
    (outcome,) = run_later(client)
    assert outcome.detail == "Not read: today's Tesla limit is used up."
    assert len(fake_tesla.http.requests) == before


def test_one_waiting_read_per_car(make_client, fake_tesla):
    client, token, user_id, car_id = setup(make_client, fake_tesla)
    push(client, token, drive(car_id, ended=utcnow() - timedelta(minutes=10)))
    push(client, token, drive(car_id))  # a second drive before the first read ran
    assert len(booked(client, user_id)) == 1


def test_a_deleted_drive_or_a_switched_off_account_reads_nothing(make_client, fake_tesla):
    client, token, user_id, car_id = setup(make_client, fake_tesla)
    trip = drive(car_id)
    push(client, token, trip)
    push_one(client, token, "trip", trip["id"], deleted=True)
    before = len(fake_tesla.http.requests)
    (outcome,) = run_later(client)
    assert outcome.detail == "Not read: the drive was deleted or has no car."
    second = drive(car_id)
    push(client, token, second)  # the first drive's read has run, so this one books
    with client.app.state.sessionmaker() as db:
        db.get(User, user_id).disabled_at = utcnow()
        db.commit()
    assert run_later(client) == []
    runs = booked(client, user_id)
    assert runs[-1].run_key == second["id"] and runs[-1].detail == "Not run: account is off."
    assert len(fake_tesla.http.requests) == before


def test_a_late_booked_read_is_dropped_not_run(make_client, fake_tesla):
    client, token, user_id, car_id = setup(make_client, fake_tesla)
    push(client, token, drive(car_id))
    before = len(fake_tesla.http.requests)
    (outcome,) = run_later(client, minutes=60)  # the server was down for an hour
    assert outcome.detail.startswith("Not read: too long after the drive")
    assert len(fake_tesla.http.requests) == before


def test_the_scheduler_tick_runs_booked_reads(make_client, fake_tesla, monkeypatch):
    client, token, user_id, car_id = setup(make_client, fake_tesla)
    fake_tesla.state("online")
    fake_tesla.reading()
    push(client, token, drive(car_id))
    monkeypatch.setattr(runner, "JOBS", {})
    assert runner.run_due(client.app, utcnow()) == []
    outcomes = runner.run_due(client.app, utcnow() + timedelta(minutes=2))
    assert [(o.job, o.status) for o in outcomes] == [("tesla_after_drive", "ok")]
    with client.app.state.sessionmaker() as db:
        assert db.scalar(select(TeslaReading.odometer).where(TeslaReading.car_id == car_id))
    jobs = client.get("/api/admin/jobs?job=tesla_after_drive", headers=bearer(token)).json()
    assert jobs["items"][0]["status"] == "ok"
    # It's booked, not a clock job: "run now" doesn't know it.
    assert (
        client.post("/api/admin/jobs/tesla_after_drive/run", headers=bearer(token)).status_code
        == 404
    )


def test_tesla_errors_are_kept_in_plain_words_and_not_retried(make_client, fake_tesla):
    client, token, user_id, car_id = setup(make_client, fake_tesla)
    fake_tesla.http.add(
        "GET", fake_tesla.FLEET + f"/api/1/vehicles/{fake_tesla.VIN}", status=500, json={}
    )
    push(client, token, drive(car_id))
    (outcome,) = run_later(client)
    assert outcome.status == "ok"
    assert (
        outcome.detail == "Couldn't read Model Y: Tesla isn't answering right now. Try again later."
    )
    assert status(client, token)["vehicles"][0]["lastError"]
    before = len(fake_tesla.http.requests)
    assert run_later(client, minutes=3) == []
    assert len(fake_tesla.http.requests) == before


def test_a_drive_split_at_a_known_stop_books_its_read_from_the_part_that_just_ended(
    make_client, fake_tesla
):
    """Pushed right after arriving; its first part ended at the stop, over 30 minutes ago."""
    client, token, user_id, car_id = setup(make_client, fake_tesla)
    trip_id = uid()
    now = utcnow()
    part = uid()
    with client.app.state.sessionmaker() as db:
        common = dict(user_id=user_id, car_id=car_id, miles_source="route", status="sorted")
        common.update(field_clock={}, miles=9.0)
        db.add(
            Trip(
                id=trip_id,
                started_at=now - timedelta(minutes=70),
                ended_at=now - timedelta(minutes=50),
                **common,
            )
        )
        db.add(
            Trip(
                id=part,
                parent_trip_id=trip_id,
                started_at=now - timedelta(minutes=45),
                ended_at=now - timedelta(seconds=20),
                **common,
            )
        )
        db.commit()
        assert after_drive.book_reads(db, client.app.state.settings, user_id, [trip_id], now) == [
            part
        ]
