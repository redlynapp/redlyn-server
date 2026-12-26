"""Reminder due math against the odometer, and the odometer estimate itself."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from garage_kit import account, add_trip, created, days_ago, iso, push_one, row, set_timezone
from helpers import bearer

from redlyn.garage import odometer, reminders
from redlyn.garage.common import add_months, local_today, zone_or_utc
from redlyn.models import Car, MonthClose, MonthCloseOdometer, Reminder, User

TZ = zone_or_utc("America/Los_Angeles")


@pytest.mark.parametrize(
    ("start", "months", "expected"),
    [
        (date(2026, 1, 31), 1, date(2026, 2, 28)),
        (date(2028, 1, 31), 1, date(2028, 2, 29)),
        (date(2026, 10, 28), 6, date(2027, 4, 28)),
        (date(2026, 12, 15), 1, date(2027, 1, 15)),
        (date(2026, 8, 31), 18, date(2028, 2, 29)),
    ],
)
def test_add_months_clamps_to_the_month(start, months, expected):
    assert add_months(start, months) == expected


@pytest.fixture
def garage(client):
    token, user_id = account(client)
    set_timezone(client, user_id, "America/Los_Angeles")
    car = created(
        client,
        token,
        "car",
        name="Model Y",
        odometerBaseline=30000,
        odometerBaselineOn=(local_today(TZ) - timedelta(days=60)).isoformat(),
    )
    return client, token, user_id, car


# --- The odometer ----------------------------------------------------------------------------


def test_estimate_is_latest_reading_plus_trips_since(garage):
    client, token, user_id, car = garage
    add_trip(client, user_id, car["id"], days_ago(90), 999)  # before the baseline: ignored
    add_trip(client, user_id, car["id"], days_ago(30), 120.5)
    add_trip(client, user_id, car["id"], days_ago(10), 30.25)
    add_trip(client, user_id, None, days_ago(5), 500)  # unknown car: ignored

    with client.app.state.sessionmaker() as db:
        model = db.get(Car, car["id"])
        assert odometer.estimate(db, model, TZ) == pytest.approx(30150.75)

    # A newer reading (a fill-up) resets the base.
    created(
        client,
        token,
        "fuelFillup",
        carId=car["id"],
        filledAt=iso(days_ago(20)),
        odometer=30200,
        gallons=10,
        total=45,
    )
    with client.app.state.sessionmaker() as db:
        model = db.get(Car, car["id"])
        assert odometer.estimate(db, model, TZ) == pytest.approx(30230.25)


def test_estimate_works_backwards_before_the_first_reading(garage):
    client, _, user_id, car = garage
    add_trip(client, user_id, car["id"], days_ago(80), 40)  # after `at`, before the baseline
    with client.app.state.sessionmaker() as db:
        model = db.get(Car, car["id"])
        assert odometer.estimate(db, model, TZ, at=days_ago(90)) == pytest.approx(29960)


def test_no_readings_means_no_estimate(client):
    token, _ = account(client)
    car = created(client, token, "car", name="Civic")
    with client.app.state.sessionmaker() as db:
        assert odometer.estimate(db, db.get(Car, car["id"]), TZ) is None


def test_month_close_photos_are_readings(garage):
    client, _, user_id, car = garage
    with client.app.state.sessionmaker() as db:
        close = MonthClose(user_id=user_id, month="2026-08")
        db.add(close)
        db.flush()
        reading = MonthCloseOdometer(
            user_id=user_id, month_close_id=close.id, car_id=car["id"], odometer=31000
        )
        db.add(reading)
        db.commit()
        model = db.get(Car, car["id"])
        known = odometer.readings(db, model, TZ)
    month_close = [r for r in known if r.source == "month_close"]
    assert month_close and month_close[0].odometer == 31000
    assert month_close[0].at == datetime(2026, 9, 1, 7, 0, tzinfo=UTC)  # midnight in LA


def test_daily_rate_prefers_odometer_readings(garage):
    client, token, user_id, car = garage
    created(
        client,
        token,
        "fuelFillup",
        carId=car["id"],
        filledAt=iso(days_ago(1)),
        odometer=30000 + 59 * 40,
        gallons=10,
        total=45,
    )
    with client.app.state.sessionmaker() as db:
        rate = odometer.daily_miles(db, db.get(Car, car["id"]), TZ)
    assert rate == pytest.approx(40, rel=0.05)


# --- Next due --------------------------------------------------------------------------------


def test_miles_and_months_whichever_first(garage):
    client, token, _, car = garage
    reminder = created(
        client,
        token,
        "reminder",
        carId=car["id"],
        title="Oil",
        everyMiles=5000,
        everyMonths=6,
        lastDoneOn="2026-09-01",
        lastDoneOdometer=29500,
    )
    assert reminder["nextDueOn"] == "2027-03-01"
    assert reminder["nextDueOdometer"] == 34500


def test_never_done_counts_from_when_the_reminder_was_made(garage):
    client, token, user_id, car = garage
    add_trip(client, user_id, car["id"], days_ago(20), 250)
    reminder = created(
        client, token, "reminder", carId=car["id"], title="Rotate", everyMiles=6000, everyMonths=6
    )
    today = local_today(TZ)
    assert reminder["nextDueOn"] == add_months(today, 6).isoformat()
    assert reminder["nextDueOdometer"] == pytest.approx(30250 + 6000)


def test_only_the_day_known_anchors_at_that_days_odometer(garage):
    client, token, user_id, car = garage
    done_day = local_today(TZ) - timedelta(days=30)
    add_trip(client, user_id, car["id"], days_ago(45), 100)  # before it was done
    add_trip(client, user_id, car["id"], days_ago(10), 77)  # after
    reminder = created(
        client,
        token,
        "reminder",
        carId=car["id"],
        title="Oil",
        everyMiles=5000,
        lastDoneOn=done_day.isoformat(),
    )
    assert reminder["nextDueOdometer"] == pytest.approx(30100 + 5000)


def test_one_off_due_points_stop_counting_once_done(garage):
    client, token, _, car = garage
    made = datetime.now(UTC) - timedelta(hours=1)
    reminder = created(
        client,
        token,
        "reminder",
        carId=car["id"],
        title="Timing belt",
        at=made,
        dueOn="2027-06-01",
        dueOdometer=60000,
        lastDoneOn="2020-01-01",
        lastDoneOdometer=1000,
    )
    # The "last done" sent with it is history: both one-offs are still ahead.
    assert (reminder["nextDueOn"], reminder["nextDueOdometer"]) == ("2027-06-01", 60000)

    # Done a little early, after the reminder was set: met.
    done = push_one(
        client,
        token,
        "reminder",
        reminder["id"],
        lastDoneOn="2027-05-20",
        lastDoneOdometer=59000,
    )["record"]
    assert (done["nextDueOn"], done["nextDueOdometer"]) == (None, None)

    # Setting a new target makes it due again.
    again = push_one(client, token, "reminder", reminder["id"], dueOn="2031-06-01")["record"]
    assert again["nextDueOn"] == "2031-06-01"


def test_one_off_done_at_or_past_the_point_is_met_even_as_history(garage):
    client, token, _, car = garage
    reminder = created(
        client,
        token,
        "reminder",
        carId=car["id"],
        title="Belt",
        dueOdometer=60000,
        lastDoneOdometer=60100,
    )
    assert reminder["nextDueOdometer"] is None


def test_a_carless_reminder_has_no_miles(client):
    token, _ = account(client)
    reminder = created(client, token, "reminder", title="Wash", everyMiles=500, everyMonths=1)
    assert reminder["nextDueOdometer"] is None
    assert reminder["nextDueOn"] is not None


def test_recompute_only_touches_what_changed(garage):
    client, token, user_id, car = garage
    reminder = created(client, token, "reminder", carId=car["id"], title="Oil", everyMonths=6)
    with client.app.state.sessionmaker() as db:
        before = db.get(Reminder, reminder["id"]).sync_seq
        assert reminders.recompute_all(db, user_id) == 0
        db.commit()
        assert db.get(Reminder, reminder["id"]).sync_seq == before
        assert db.get(User, user_id).sync_seq >= before


def test_new_odometer_data_moves_miles_anchors(client):
    token, user_id = account(client)
    car = created(client, token, "car", name="Civic")
    reminder = created(client, token, "reminder", carId=car["id"], title="Oil", everyMiles=5000)
    assert reminder["nextDueOdometer"] is None  # nothing to anchor to yet

    push_one(
        client,
        token,
        "car",
        car["id"],
        odometerBaseline=40000,
        odometerBaselineOn=(date.today() - timedelta(days=3)).isoformat(),
    )
    assert row(client, Reminder, reminder["id"]).next_due_odometer == 45000


# --- How close, sorting and filtering --------------------------------------------------------


def _due(client, user_id, **kwargs):
    with client.app.state.sessionmaker() as db:
        return reminders.list_due(db, user_id, **kwargs)


def test_days_and_miles_left_and_overdue(garage):
    client, token, user_id, car = garage
    today = local_today(TZ)
    add_trip(client, user_id, car["id"], days_ago(5), 600)  # odometer now 30,600
    late = created(
        client,
        token,
        "reminder",
        carId=car["id"],
        title="Late",
        dueOn=(today - timedelta(days=3)).isoformat(),
    )
    by_miles = created(client, token, "reminder", carId=car["id"], title="Miles", dueOdometer=30500)
    fine = created(
        client,
        token,
        "reminder",
        carId=car["id"],
        title="Fine",
        dueOn=(today + timedelta(days=40)).isoformat(),
        dueOdometer=40000,
    )

    items = {i.reminder.id: i for i in _due(client, user_id)}
    assert (items[late["id"]].days_left, items[late["id"]].overdue) == (-3, True)
    assert items[by_miles["id"]].miles_left == pytest.approx(-100)
    assert items[by_miles["id"]].overdue is True
    assert items[by_miles["id"]].due_by == today
    assert (items[fine["id"]].days_left, items[fine["id"]].overdue) == (40, False)
    assert items[fine["id"]].miles_left == pytest.approx(9400)


def test_soonest_first_and_due_within(garage):
    client, token, user_id, car = garage
    today = local_today(TZ)

    def make(title, **fields):
        return created(client, token, "reminder", carId=car["id"], title=title, **fields)["id"]

    soon = make("Soon", dueOn=(today + timedelta(days=5)).isoformat())
    later = make("Later", dueOn=(today + timedelta(days=50)).isoformat())
    overdue = make("Overdue", dueOn=(today - timedelta(days=1)).isoformat())
    off = make("Off", dueOn=(today + timedelta(days=1)).isoformat(), enabled=False)
    snoozed = make(
        "Snoozed",
        dueOn=(today + timedelta(days=2)).isoformat(),
        snoozedUntil=(today + timedelta(days=3)).isoformat(),
    )
    miles_only = make("Miles only", dueOdometer=99999)

    order = [i.reminder.id for i in _due(client, user_id)]
    assert order == [overdue, snoozed, soon, later, miles_only, off]

    within = [i.reminder.id for i in _due(client, user_id, within_days=30)]
    assert within == [overdue, soon]


def test_miles_reminders_get_a_guessed_day_from_the_daily_rate(garage):
    client, token, user_id, car = garage
    # 40 mi/day from readings: 59 days apart.
    created(
        client,
        token,
        "fuelFillup",
        carId=car["id"],
        filledAt=iso(days_ago(1)),
        odometer=30000 + 59 * 40,
        gallons=10,
        total=45,
    )
    reminder = created(client, token, "reminder", carId=car["id"], title="Oil", dueOdometer=33000)
    (item,) = _due(client, user_id)
    assert item.reminder.id == reminder["id"]
    expected_days = round((33000 - (30000 + 59 * 40)) / 40)
    assert abs((item.due_by - local_today(TZ)).days - expected_days) <= 2


def test_a_tiny_driving_history_gives_no_day_instead_of_crashing(client):
    """100,000 miles on the clock, oil due at 105,000, and one 0.1-mile drive: that pace puts the
    due day about 4.5 million days out, past any real date. Reads must not fail; the reminder
    keeps its miles and just has no guessed day."""
    token, user_id = account(client)
    set_timezone(client, user_id, "America/Los_Angeles")
    car = created(
        client,
        token,
        "car",
        name="Impala",
        odometerBaseline=100000,
        odometerBaselineOn=local_today(TZ).isoformat(),
    )
    add_trip(client, user_id, car["id"], days_ago(1), 0.1)
    created(client, token, "reminder", carId=car["id"], title="Oil", dueOdometer=105000)

    (item,) = _due(client, user_id)
    assert item.due_by is None
    assert item.miles_left == pytest.approx(4999.9, abs=0.2)
    assert client.get("/api/garage/status", headers=bearer(token)).status_code == 200
    listed = client.get("/api/reminders", headers=bearer(token))
    assert listed.status_code == 200, listed.text


def test_reminders_route_lists_soonest_first_with_filters(garage):
    client, token, _, car = garage
    today = local_today(TZ)
    other = created(client, token, "car", name="Civic")
    a = created(
        client, token, "reminder", carId=car["id"], title="A", dueOn=str(today + timedelta(days=9))
    )
    b = created(
        client, token, "reminder", carId=car["id"], title="B", dueOn=str(today + timedelta(days=2))
    )
    c = created(
        client,
        token,
        "reminder",
        carId=other["id"],
        title="C",
        dueOn=str(today + timedelta(days=90)),
    )

    everything = client.get("/api/reminders", headers=bearer(token)).json()
    just_car = client.get(f"/api/reminders?carId={car['id']}", headers=bearer(token)).json()
    soon = client.get("/api/reminders?dueWithinDays=30", headers=bearer(token)).json()
    paged = client.get("/api/reminders?limit=2", headers=bearer(token)).json()
    rest = client.get(f"/api/reminders?limit=2&cursor={paged['nextCursor']}", headers=bearer(token))

    assert [r["id"] for r in everything["items"]] == [b["id"], a["id"], c["id"]]
    assert [r["id"] for r in just_car["items"]] == [b["id"], a["id"]]
    assert [r["id"] for r in soon["items"]] == [b["id"], a["id"]]
    assert [r["id"] for r in paged["items"]] == [b["id"], a["id"]]
    assert [r["id"] for r in rest.json()["items"]] == [c["id"]]
    assert rest.json()["nextCursor"] is None


def test_tombstoned_reminders_are_not_listed_or_recomputed(garage):
    client, token, user_id, car = garage
    reminder = created(client, token, "reminder", carId=car["id"], title="Oil", everyMonths=6)
    push_one(client, token, "reminder", reminder["id"], deleted=True)
    assert _due(client, user_id) == []
    with client.app.state.sessionmaker() as db:
        stored = db.get(Reminder, reminder["id"])
        stored.every_months = 1  # a stale row must not be woken up
        db.commit()
        assert reminders.recompute_all(db, user_id) == 0


def test_follow_document_ignores_other_kinds(garage):
    client, token, user_id, car = garage
    from garage_kit import jpeg_bytes, upload

    doc = upload(client, token, jpeg_bytes(), kind="insurance", expiresOn="2027-01-01").json()
    service_kind = created(
        client,
        token,
        "reminder",
        carId=car["id"],
        title="Linked but service",
        documentId=doc["id"],
        everyMonths=12,
    )
    assert service_kind["dueOn"] is None
    push_one(client, token, "document", doc["id"], expiresOn="2027-06-01")
    assert row(client, Reminder, service_kind["id"]).due_on is None


def test_touch_from_server_writes_sync(garage):
    """Server-side changes (here: a service moving a reminder) bump the change number."""
    client, token, user_id, car = garage
    reminder = created(client, token, "reminder", carId=car["id"], title="Oil", everyMonths=6)
    before = row(client, Reminder, reminder["id"]).sync_seq
    created(
        client,
        token,
        "serviceRecord",
        carId=car["id"],
        performedOn=str(date.today()),
        title="Oil",
        reminderId=reminder["id"],
    )
    assert row(client, Reminder, reminder["id"]).sync_seq > before
