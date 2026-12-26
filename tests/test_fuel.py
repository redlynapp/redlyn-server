"""Fuel fill-ups by push, and MPG / cost per mile by the full-tank method."""

from __future__ import annotations

from datetime import timedelta

import pytest
from garage_kit import account, add_trip, created, days_ago, iso, push_one, row, set_timezone
from helpers import bearer

from redlyn.fuel.stats import mpg_left_out
from redlyn.models import FuelFillup


@pytest.fixture
def alex(client):
    token, user_id = account(client)
    car = created(client, token, "car", name="Civic", fuelType="gas")
    return client, token, user_id, car


def fill(client, token, car_id, when, **fields):
    return created(client, token, "fuelFillup", carId=car_id, filledAt=iso(when), **fields)


# --- Pushing fill-ups ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("given", "derived"),
    [
        ({"gallons": 12.418, "pricePerGallon": 4.599}, {"total": 57.11}),
        ({"gallons": 12.418, "total": 57.11}, {"pricePerGallon": 4.599}),
        ({"pricePerGallon": 4.599, "total": 57.11}, {"gallons": 12.418}),
    ],
)
def test_two_of_three_fills_in_the_third(alex, given, derived):
    client, token, _, car = alex
    record = fill(client, token, car["id"], days_ago(1), **given)
    for key, value in {**given, **derived}.items():
        assert record[key] == value, key
    assert record["source"] == "manual"
    assert record["isFullTank"] is True


def test_all_three_are_kept_as_sent(alex):
    client, token, _, car = alex
    record = fill(client, token, car["id"], days_ago(1), gallons=10, pricePerGallon=4.5, total=40)
    assert (record["gallons"], record["pricePerGallon"], record["total"]) == (10, 4.5, 40)


def test_fewer_than_two_is_rejected(alex):
    client, token, _, car = alex
    result = push_one(
        client, token, "fuelFillup", carId=car["id"], filledAt=iso(days_ago(1)), total=40
    )
    assert result["status"] == "rejected"
    assert result["error"]["message"].startswith("gallons: Give at least two")

    record = fill(client, token, car["id"], days_ago(1), gallons=10, total=40)
    cleared = push_one(client, token, "fuelFillup", record["id"], gallons=None, pricePerGallon=None)
    assert cleared["status"] == "rejected"
    assert row(client, FuelFillup, record["id"]).gallons == 10


def test_edits_keep_the_third_in_step(alex):
    client, token, _, car = alex
    record = fill(client, token, car["id"], days_ago(1), gallons=10, pricePerGallon=4.0)
    assert record["total"] == 40.0

    gallons_fixed = push_one(client, token, "fuelFillup", record["id"], gallons=12)["record"]
    assert (gallons_fixed["pricePerGallon"], gallons_fixed["total"]) == (4.0, 48.0)

    total_fixed = push_one(client, token, "fuelFillup", record["id"], total=54)["record"]
    assert (total_fixed["gallons"], total_fixed["pricePerGallon"]) == (12, 4.5)

    two = push_one(client, token, "fuelFillup", record["id"], pricePerGallon=5, total=50)["record"]
    assert two["gallons"] == 10


def test_read_only_fields_are_ignored(alex):
    client, token, _, car = alex
    record = fill(
        client,
        token,
        car["id"],
        days_ago(1),
        gallons=10,
        total=40,
        source="atob",
        externalId="fake",
        fuelGrade=" Premium ",
        station=" ",
    )
    assert (record["source"], record["externalId"]) == ("manual", None)
    assert (record["fuelGrade"], record["station"]) == ("premium", None)


@pytest.mark.parametrize(
    ("fields", "field"),
    [
        ({"gallons": 0, "total": 1}, "gallons"),
        ({"gallons": 10, "pricePerGallon": 101}, "pricePerGallon"),
        ({"gallons": 10, "total": -1}, "total"),
        ({"gallons": 10, "total": 1, "lat": 91}, "lat"),
        ({"gallons": 10, "total": 1, "filledAt": "2026-10-28T10:00:00"}, "filledAt"),
    ],
)
def test_bad_values_are_rejected(alex, fields, field):
    client, token, _, car = alex
    body = {"carId": car["id"], "filledAt": iso(days_ago(1)), **fields}
    result = push_one(client, token, "fuelFillup", **body)
    assert result["status"] == "rejected"
    assert result["error"]["message"].startswith(f"{field}:")


def test_a_fill_up_can_wait_for_its_car(alex):
    client, token, _, _car = alex
    record = created(client, token, "fuelFillup", filledAt=iso(days_ago(1)), gallons=10, total=40)
    assert record["carId"] is None


# --- MPG -------------------------------------------------------------------------------------


def _stats(client, token, car_id, query=""):
    response = client.get(f"/api/fuel/stats?carId={car_id}{query}", headers=bearer(token))
    assert response.status_code == 200, response.text
    return response.json()


def test_full_tank_method_counts_partial_fills_in_the_stretch(alex):
    client, token, _, car = alex
    fill(client, token, car["id"], days_ago(30), gallons=11, total=44, odometer=10000)
    fill(
        client,
        token,
        car["id"],
        days_ago(20),
        gallons=5,
        total=22.5,
        odometer=10150,
        isFullTank=False,
    )
    fill(client, token, car["id"], days_ago(10), gallons=7, total=31.5, odometer=10360)
    fill(client, token, car["id"], days_ago(1), gallons=10, total=50, odometer=10660)

    stats = _stats(client, token, car["id"])

    # Stretches: 10000 -> 10360 on 12 gal (30.0 mpg), 10360 -> 10660 on 10 gal (30.0 mpg).
    assert stats["fillups"] == 4
    assert stats["gallons"] == 33
    assert stats["spend"] == 148.0
    assert stats["miles"] == 660
    assert stats["mpg"] == 30.0
    assert stats["costPerMile"] == round((22.5 + 31.5 + 50) / 660, 3)

    status = client.get("/api/garage/status", headers=bearer(token)).json()["cars"][0]
    assert status["mpg"] == {"last": 30.0, "average": 30.0}
    assert status["costPerMile"] == stats["costPerMile"]


def test_stretches_without_gallons_or_with_bad_odometers_are_left_out(alex):
    client, token, _, car = alex
    fill(client, token, car["id"], days_ago(40), gallons=10, total=40, odometer=1000)
    fill(
        client,
        token,
        car["id"],
        days_ago(30),
        pricePerGallon=4,
        total=20,
        odometer=1100,
        isFullTank=False,
    )
    # The partial above has gallons worked out (5), so this stretch counts: 300 mi / 15 gal.
    fill(client, token, car["id"], days_ago(20), gallons=10, total=40, odometer=1300)
    # Odometer typo: goes backwards. Left out.
    fill(client, token, car["id"], days_ago(10), gallons=10, total=40, odometer=1200)
    # From the typo to here: 400 mi / 10 gal. Measured from the (bad) previous full tank.
    fill(client, token, car["id"], days_ago(1), gallons=10, total=40, odometer=1600)

    stats = _stats(client, token, car["id"])
    assert stats["miles"] == 700
    assert stats["mpg"] == round(700 / 25, 1)


def test_before_the_first_full_tank_only_sets_the_line(alex):
    client, token, _, car = alex
    fill(
        client, token, car["id"], days_ago(20), gallons=3, total=12, odometer=500, isFullTank=False
    )
    fill(client, token, car["id"], days_ago(10), gallons=10, total=40, odometer=600)
    stats = _stats(client, token, car["id"])
    assert (stats["fillups"], stats["mpg"], stats["miles"], stats["costPerMile"]) == (
        2,
        None,
        None,
        None,
    )


def test_without_odometers_trip_miles_measure_the_stretch(alex):
    client, token, user_id, car = alex
    fill(client, token, car["id"], days_ago(20), gallons=10, total=40)
    add_trip(client, user_id, car["id"], days_ago(15), 150.5)
    add_trip(client, user_id, car["id"], days_ago(12), 100)
    add_trip(client, user_id, car["id"], days_ago(2), 999)  # after the closing fill-up
    fill(client, token, car["id"], days_ago(10), gallons=10, total=40)

    stats = _stats(client, token, car["id"])
    assert stats["miles"] == 250.5
    assert stats["mpg"] == 25.1

    # No tracked miles at all: no MPG rather than a guess.
    other = created(client, token, "car", name="Model 3")
    fill(client, token, other["id"], days_ago(20), gallons=10, total=40)
    fill(client, token, other["id"], days_ago(10), gallons=10, total=40)
    assert _stats(client, token, other["id"])["mpg"] is None


def test_range_counts_stretches_that_end_in_it(alex):
    client, token, user_id, car = alex
    set_timezone(client, user_id, "America/Los_Angeles")
    fill(client, token, car["id"], days_ago(40), gallons=10, total=40, odometer=0)
    fill(client, token, car["id"], days_ago(25), gallons=10, total=40, odometer=300)
    fill(client, token, car["id"], days_ago(5), gallons=10, total=40, odometer=500)

    start = (days_ago(30)).date().isoformat()
    end = (days_ago(10)).date().isoformat()
    stats = _stats(client, token, car["id"], f"&from={start}&to={end}")

    assert stats["fillups"] == 1
    assert stats["gallons"] == 10
    assert stats["miles"] == 300
    assert stats["mpg"] == 30.0

    bad = client.get(
        f"/api/fuel/stats?carId={car['id']}&from={end}&to={start}", headers=bearer(token)
    )
    assert bad.status_code == 422


def test_electric_cars_have_no_mpg(client):
    token, _ = account(client)
    car = created(client, token, "car", name="Model Y", fuelType="electric")
    fill(client, token, car["id"], days_ago(20), gallons=1, total=4, odometer=0)
    fill(client, token, car["id"], days_ago(10), gallons=1, total=4, odometer=100)
    stats = _stats(client, token, car["id"])
    assert stats["mpg"] is None
    status = client.get("/api/garage/status", headers=bearer(token)).json()["cars"][0]
    assert status["mpg"] is None


def test_stats_need_one_of_your_cars(make_client):
    client = make_client(SIGNUPS_ALLOWED="true")
    alex_token, _ = account(client)
    sam_token, _ = account(client, "sam@example.com")
    car = created(client, alex_token, "car", name="Civic")

    assert client.get("/api/fuel/stats", headers=bearer(alex_token)).status_code == 422
    other = client.get(f"/api/fuel/stats?carId={car['id']}", headers=bearer(sam_token))
    assert other.status_code == 404


def test_deleted_fill_ups_dont_count(alex):
    client, token, _, car = alex
    fill(client, token, car["id"], days_ago(20), gallons=10, total=40, odometer=0)
    wrong = fill(client, token, car["id"], days_ago(15), gallons=10, total=40, odometer=100)
    fill(client, token, car["id"], days_ago(10), gallons=10, total=40, odometer=300)
    push_one(client, token, "fuelFillup", wrong["id"], deleted=True)
    assert _stats(client, token, car["id"])["mpg"] == 30.0


# --- Listing ---------------------------------------------------------------------------------


def test_fillups_list_newest_first_with_filters(alex):
    client, token, user_id, car = alex
    other = created(client, token, "car", name="Model Y")
    old = fill(client, token, car["id"], days_ago(30), gallons=10, total=40)
    new = fill(client, token, car["id"], days_ago(1), gallons=10, total=40)
    elsewhere = fill(client, token, other["id"], days_ago(5), gallons=10, total=40)

    def ids(query=""):
        body = client.get(f"/api/fuel/fillups{query}", headers=bearer(token)).json()
        return [f["id"] for f in body["items"]]

    assert ids() == [new["id"], elsewhere["id"], old["id"]]
    assert ids(f"?carId={car['id']}") == [new["id"], old["id"]]
    since = (days_ago(10)).date().isoformat()
    assert ids(f"?from={since}") == [new["id"], elsewhere["id"]]
    assert ids(f"?to={(days_ago(20)).date().isoformat()}") == [old["id"]]
    page = client.get("/api/fuel/fillups?limit=1", headers=bearer(token)).json()
    assert len(page["items"]) == 1 and page["nextCursor"]


def test_fill_up_odometer_counts_for_the_garage(alex):
    client, token, _, car = alex
    fill(
        client,
        token,
        car["id"],
        days_ago(1) - timedelta(hours=1),
        gallons=10,
        total=40,
        odometer=42000,
    )
    status = client.get("/api/garage/status", headers=bearer(token)).json()["cars"][0]
    assert status["odometerEstimate"] == 42000


# --- A tank far above the car's usual ---------------------------------------------------------

MPG_CHECK_CASES = [
    # (tank MPGs, confirmed, fuel type, left out)
    ([30, 31, 32, 60], [], "gas", [None, None, None, "above_usual"]),
    ([30, 31, 32, 49], [], "gas", [None, None, None, None]),  # under 1.6 times the usual
    ([30, 31, 32, 50], [], "gas", [None, None, None, "above_usual"]),
    ([30, 60, 31, 32, 29], [], "gas", [None, "above_usual", None, None, None]),
    ([31, 296.8, 32, 31.4], [], "gas", [None, "above_usual", None, None]),
    ([30, 31, 32, 60], [False, False, False, True], "gas", [None, None, None, None]),
    ([60, 31], [], "gas", [None, None]),  # too few: only the ceiling
    ([71, 31], [], "gas", ["above_ceiling", None]),
    ([71, 31], [], "diesel", ["above_ceiling", None]),
    ([71, 31], [], "hybrid", [None, None]),
    ([91, 50], [], "hybrid", ["above_ceiling", None]),
    ([91, 50], [], None, ["above_ceiling", None]),
    ([300, 40, 45, 42], [], "plugin_hybrid", [None, None, None, None]),
    ([90], [], "gas", ["above_ceiling"]),
    ([], [], "gas", []),
]


@pytest.mark.parametrize(("mpgs", "confirmed", "fuel", "left_out"), MPG_CHECK_CASES)
def test_which_tanks_are_left_out(mpgs, confirmed, fuel, left_out):
    assert mpg_left_out(mpgs, confirmed or [False] * len(mpgs), fuel) == left_out


def lost_receipt_car(client, token):
    """Four good tanks of 10 gallons, then one whose fill-up before it was lost."""
    car = created(client, token, "car", name="Civic", fuelType="gas")
    for days, odometer in [(50, 0), (40, 300), (30, 600), (20, 900), (10, 1800)]:
        fill(client, token, car["id"], days_ago(days), gallons=10, total=40, odometer=odometer)
    return car


def test_a_lost_receipt_stays_out_of_the_average_but_its_miles_count(alex):
    client, token, _, _ = alex
    car = lost_receipt_car(client, token)
    stats = _stats(client, token, car["id"])
    assert stats["miles"] == 1800  # the miles are real
    assert stats["mpg"] == 30.0  # not 45
    assert stats["costPerMile"] == round(120 / 900, 3)  # nor the spend on three tanks over 1,800 mi
    status = next(
        c
        for c in client.get("/api/garage/status", headers=bearer(token)).json()["cars"]
        if c["carId"] == car["id"]
    )
    assert status["mpg"] == {"last": 30.0, "average": 30.0}, "last skips the tank left out"


def test_saying_the_tank_is_right_counts_it(alex):
    client, token, _, _ = alex
    car = lost_receipt_car(client, token)
    newest = max(
        client.get("/api/fuel/fillups", params={"carId": car["id"]}, headers=bearer(token)).json()[
            "items"
        ],
        key=lambda f: f["filledAt"],
    )
    assert newest["mpgConfirmed"] is False
    done = push_one(client, token, "fuelFillup", newest["id"], mpgConfirmed=True)
    assert done["status"] == "applied" and done["record"]["mpgConfirmed"] is True
    assert _stats(client, token, car["id"])["mpg"] == 45.0
    # An unrelated edit from an app that doesn't know the field leaves it alone.
    done = push_one(client, token, "fuelFillup", newest["id"], station="Sample Fuel")
    assert done["record"]["mpgConfirmed"] is True


def test_a_date_range_uses_the_cars_whole_history_for_its_usual(alex):
    client, token, _, _ = alex
    car = lost_receipt_car(client, token)
    day = days_ago(11).date().isoformat()
    stats = _stats(client, token, car["id"], f"&from={day}")
    assert stats["miles"] == 900 and stats["mpg"] is None
