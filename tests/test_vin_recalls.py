"""VIN decode (NHTSA vPIC) and recall checks (NHTSA recalls), from recorded real answers.

tests/fixtures/nhtsa/ holds real responses fetched once on 2026-10-28:
- vpic_decode_1HGCM82633A004352.json: a clean decode (2003 Honda Accord EX-V6), the sample VIN
  many VIN guides use.
- vpic_decode_7SAYGDEE1PF000000.json: a made-up Model Y VIN; the check digit is wrong, vPIC still
  decodes it (ErrorCode 1), and it's a BEV.
- vpic_decode_ZZZZZZZZZZZZZZZZZ.json: nothing decodes.
- recalls_TESLA_MODEL-Y_2023.json: recallsByVehicle for a 2023 Tesla Model Y (17 campaigns).
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import httpx2
import pytest
from garage_kit import account, created, push_one, row
from helpers import bearer

from redlyn.garage import nhtsa, recalls
from redlyn.models import Car, Recall

FIXTURES = Path(__file__).parent / "fixtures" / "nhtsa"
VPIC = "https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/{vin}"
RECALLS = "https://api.nhtsa.gov/recalls/recallsByVehicle"
HONDA = "1HGCM82633A004352"
MODEL_Y = "7SAYGDEE1PF000000"


def fixture(name: str):
    return json.loads((FIXTURES / name).read_text())


def add_vpic(fake_http, vin: str, fixture_vin: str | None = None) -> None:
    fake_http.add(
        "GET", VPIC.format(vin=vin), json=fixture(f"vpic_decode_{fixture_vin or vin}.json")
    )


def add_model_y_recalls(fake_http) -> None:
    fake_http.add(
        "GET",
        RECALLS,
        params={"make": "TESLA", "model": "Model Y", "modelYear": "2023"},
        json=fixture("recalls_TESLA_MODEL-Y_2023.json"),
    )


@pytest.fixture
def alex(client):
    token, user_id = account(client)
    return client, token, user_id


# --- VIN decode ------------------------------------------------------------------------------


def test_decode_a_clean_vin(alex, fake_http):
    client, token, _ = alex
    add_vpic(fake_http, HONDA)

    response = client.get(f"/api/garage/vin/{HONDA.lower()}", headers=bearer(token))

    assert response.status_code == 200
    assert response.json() == {
        "vin": HONDA,
        "year": 2003,
        "make": "HONDA",
        "model": "Accord",
        "trim": "EX-V6",
        "fuelType": "gas",
        "bodyClass": "Coupe",
        "engine": "3.0L V6",
    }
    (request,) = fake_http.requests
    assert request.url.params["format"] == "json"
    assert request.headers["user-agent"].startswith("Redlyn/")


def test_decode_a_tesla_with_a_bad_check_digit_still_works(alex, fake_http):
    client, token, _ = alex
    add_vpic(fake_http, MODEL_Y)
    body = client.get(f"/api/garage/vin/{MODEL_Y}", headers=bearer(token)).json()
    assert (body["year"], body["make"], body["model"]) == (2023, "TESLA", "Model Y")
    assert body["fuelType"] == "electric"
    assert body["trim"] is None
    assert body["engine"] is None  # no engine for an electric car


@pytest.mark.parametrize(
    ("displacement", "cylinders", "layout", "said"),
    [
        ("3.564", "6", "V-Shaped", "3.6L V6"),
        ("2.5", "4", "In-Line", "2.5L I4"),
        ("2.5", "4", "Horizontally opposed (boxer)", "2.5L H4"),
        ("2.0", "4", None, "2.0L 4-cyl"),
        ("1.6", None, None, "1.6L"),
        (None, "6", "V-Shaped", None),
        ("", "", "", None),
        ("n/a", "4", "In-Line", None),
    ],
)
def test_engine_reads_like_a_parts_counter(displacement, cylinders, layout, said):
    assert nhtsa.engine(displacement, cylinders, layout) == said


def test_undecodable_vin_is_vin_not_found(alex, fake_http):
    client, token, _ = alex
    # ZZZ... has no I, O or Q, so it passes the format check and reaches vPIC.
    add_vpic(fake_http, "ZZZZZZZZZZZZZZZZZ")
    response = client.get("/api/garage/vin/ZZZZZZZZZZZZZZZZZ", headers=bearer(token))
    assert response.status_code == 404
    assert response.json()["error"] == "vin_not_found"


@pytest.mark.parametrize("vin", ["SHORT", "1HGCM82633A00435O", "1HGCM82633A0043521"])
def test_malformed_vins_never_reach_nhtsa(alex, fake_http, vin):
    client, token, _ = alex
    response = client.get(f"/api/garage/vin/{vin}", headers=bearer(token))
    assert response.status_code == 422
    assert response.json()["message"].startswith("vin: A VIN is 17")
    assert fake_http.requests == []


@pytest.mark.parametrize(
    "reply",
    [
        {"status": 503, "json": {"message": "down"}},
        {"error": httpx2.ConnectTimeout},
        {"text": "<html>maintenance</html>"},
        {"json": {"Results": []}},
    ],
)
def test_vpic_trouble_is_upstream_failed(alex, fake_http, reply):
    client, token, _ = alex
    fake_http.add("GET", VPIC.format(vin=HONDA), **reply)
    response = client.get(f"/api/garage/vin/{HONDA}", headers=bearer(token))
    assert response.status_code == 502
    assert response.json()["error"] == "upstream_failed"


def test_vin_decode_needs_sign_in(client):
    assert client.get(f"/api/garage/vin/{HONDA}").status_code == 401


@pytest.mark.parametrize(
    ("primary", "secondary", "level", "expected"),
    [
        ("Gasoline", None, None, "gas"),
        ("Diesel", None, None, "diesel"),
        ("Electric", None, "BEV (Battery Electric Vehicle)", "electric"),
        ("Electric", None, None, "electric"),
        ("Gasoline", "Electric", "PHEV (Plug-in Hybrid Electric Vehicle)", "plugin_hybrid"),
        ("Gasoline", "Electric", "HEV (Strong Hybrid)", "hybrid"),
        ("Gasoline", "Electric", None, "hybrid"),
        ("Flexible Fuel Vehicle (FFV)", "Gasoline", None, "gas"),
        ("Hydrogen", None, "FCEV (Fuel Cell Electric Vehicle)", None),
        (None, None, None, None),
    ],
)
def test_fuel_type_mapping(primary, secondary, level, expected):
    assert nhtsa.fuel_type(primary, secondary, level) == expected


# --- Recall check ----------------------------------------------------------------------------


def test_check_by_vin_saves_every_campaign_as_new(alex, fake_http):
    client, token, _ = alex
    car = created(client, token, "car", name="Model Y", vin=MODEL_Y, make="Tesla", model="Y")
    add_vpic(fake_http, MODEL_Y)
    add_model_y_recalls(fake_http)

    response = client.post(f"/api/cars/{car['id']}/recalls/check", headers=bearer(token))

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["checked"], body["found"], body["new"]) == (True, 17, 17)
    campaigns = {r["campaignId"]: r for r in body["recalls"]}
    tail = campaigns["22V844000"]
    assert tail["component"] == "EXTERIOR LIGHTING:TAIL LIGHTS"
    assert tail["reportedOn"] == "2022-11-15"  # NHTSA sends day/month/year
    assert tail["seenAt"] is None and tail["carId"] == car["id"]
    assert tail["remedy"].startswith("Tesla has released an over-the-air")
    # The VIN's decoded model is what NHTSA was asked about, not the typed "Y".
    assert fake_http.requests[-1].url.params["model"] == "Model Y"


def test_a_second_check_finds_nothing_new_and_keeps_seen(alex, fake_http):
    client, token, _ = alex
    car = created(client, token, "car", name="Model Y", vin=MODEL_Y)
    add_vpic(fake_http, MODEL_Y)
    add_model_y_recalls(fake_http)
    first = client.post(f"/api/cars/{car['id']}/recalls/check", headers=bearer(token)).json()
    one = first["recalls"][0]
    push_one(client, token, "recall", one["id"], seenAt="2026-10-28T12:00:00Z")
    gone = first["recalls"][1]
    push_one(client, token, "recall", gone["id"], deleted=True)

    second = client.post(f"/api/cars/{car['id']}/recalls/check", headers=bearer(token)).json()

    assert (second["found"], second["new"]) == (17, 0)
    ids = {r["id"] for r in second["recalls"]}
    assert one["id"] in ids and gone["id"] not in ids  # a deleted recall stays deleted
    assert row(client, Recall, one["id"]).seen_at is not None
    unseen = client.get("/api/recalls?unseen=true", headers=bearer(token)).json()["items"]
    assert len(unseen) == 15
    status = client.get("/api/garage/status", headers=bearer(token)).json()
    assert status["cars"][0]["unseenRecalls"] == 15


def test_nhtsa_updates_reach_kept_recalls(alex, fake_http):
    client, token, user_id = alex
    car = created(client, token, "car", name="Accord", year=2003, make="HONDA", model="ACCORD")
    item = {
        "NHTSACampaignNumber": "19V182000",
        "Component": "AIR BAGS",
        "Summary": "Inflator may explode.",
        "Consequence": "Injury.",
        "Remedy": "Remedy not yet available.",
        "ReportReceivedDate": "06/03/2019",
        "parkIt": True,
        "parkOutSide": True,
    }
    url_params = {"make": "HONDA", "model": "ACCORD", "modelYear": "2003"}
    fake_http.add("GET", RECALLS, params=url_params, json={"Count": 1, "results": [item]})
    first = client.post(f"/api/cars/{car['id']}/recalls/check", headers=bearer(token)).json()
    recall_id = first["recalls"][0]["id"]
    assert first["recalls"][0]["consequence"].startswith("NHTSA says: don't drive this vehicle")
    assert "park it outside" in first["recalls"][0]["consequence"]
    assert first["recalls"][0]["reportedOn"] == "2019-03-06"
    seq = row(client, Recall, recall_id).sync_seq

    fixed = {**item, "Remedy": "Dealers will replace the inflator."}
    fake_http.add("GET", RECALLS, params=url_params, json={"Count": 1, "results": [fixed]})
    second = client.post(f"/api/cars/{car['id']}/recalls/check", headers=bearer(token)).json()

    assert second["new"] == 0
    assert second["recalls"][0]["remedy"] == "Dealers will replace the inflator."
    assert row(client, Recall, recall_id).sync_seq > seq


def test_unknown_vehicle_is_no_recalls_not_an_outage(alex, fake_http):
    client, token, _ = alex
    car = created(client, token, "car", name="Kit car", year=2023, make="NOSUCHMAKE", model="NOPE")
    # NHTSA's real answer for a vehicle it doesn't know: HTTP 400 with an empty result.
    fake_http.add(
        "GET",
        RECALLS,
        status=400,
        json={"Count": 0, "Message": "Results returned successfully", "results": []},
    )
    body = client.post(f"/api/cars/{car['id']}/recalls/check", headers=bearer(token)).json()
    assert body == {"checked": True, "found": 0, "new": 0, "recalls": []}


@pytest.mark.parametrize(
    "reply",
    [
        {"status": 500, "json": {"message": "boom"}},
        {"status": 400, "json": {"message": "bad"}},
        {"status": 200, "json": {"unexpected": True}},
        {"status": 200, "text": "not json"},
        {"error": httpx2.ReadTimeout},
        {"error": httpx2.ConnectError},
    ],
)
def test_recall_service_trouble_is_upstream_failed(alex, fake_http, reply):
    client, token, _ = alex
    car = created(client, token, "car", name="Accord", year=2003, make="HONDA", model="ACCORD")
    fake_http.add("GET", RECALLS, **reply)
    response = client.post(f"/api/cars/{car['id']}/recalls/check", headers=bearer(token))
    assert response.status_code == 502
    assert response.json()["error"] == "upstream_failed"
    assert client.get("/api/recalls", headers=bearer(token)).json()["items"] == []


def test_a_car_needs_a_vin_or_year_make_model(alex, fake_http):
    client, token, _ = alex
    car = created(client, token, "car", name="Mystery", make="Tesla")
    response = client.post(f"/api/cars/{car['id']}/recalls/check", headers=bearer(token))
    assert response.status_code == 409
    assert response.json()["error"] == "conflict"
    assert fake_http.requests == []


def test_an_undecodable_vin_falls_back_to_the_cars_details(alex, fake_http):
    client, token, _ = alex
    car = created(
        client,
        token,
        "car",
        name="Model Y",
        vin="ZZZZZZZZZZZZZZZZZ",
        year=2023,
        make="TESLA",
        model="Model Y",
    )
    add_vpic(fake_http, "ZZZZZZZZZZZZZZZZZ")
    add_model_y_recalls(fake_http)
    body = client.post(f"/api/cars/{car['id']}/recalls/check", headers=bearer(token)).json()
    assert body["found"] == 17

    lone = created(client, token, "car", name="No details", vin="ZZZZZZZZZZZZZZZZZ")
    response = client.post(f"/api/cars/{lone['id']}/recalls/check", headers=bearer(token))
    assert response.status_code == 409
    assert "couldn't decode" in response.json()["message"]


def test_vpic_down_with_no_details_is_upstream_failed(alex, fake_http):
    client, token, _ = alex
    car = created(client, token, "car", name="Model Y", vin=MODEL_Y)
    fake_http.add("GET", VPIC.format(vin=MODEL_Y), status=503, json={})
    response = client.post(f"/api/cars/{car['id']}/recalls/check", headers=bearer(token))
    assert response.status_code == 502


def test_check_all_is_per_car_and_survives_failures(make_client, fake_http):
    client = make_client()
    token, user_id = account(client)
    good = created(client, token, "car", name="Model Y", vin=MODEL_Y)
    created(client, token, "car", name="Bare")
    created(client, token, "car", name="Sold", vin=MODEL_Y, soldOn="2026-01-01")
    broken = created(client, token, "car", name="Accord", year=2003, make="HONDA", model="ACCORD")
    add_vpic(fake_http, MODEL_Y)
    add_model_y_recalls(fake_http)
    fake_http.add(
        "GET",
        RECALLS,
        params={"make": "HONDA", "model": "ACCORD", "modelYear": "2003"},
        status=500,
        json={},
    )

    with client.app.state.sessionmaker() as db:
        result = recalls.check_all(db, client.app.state.http, user_id)

    assert (result.checked, result.new, result.skipped) == (1, 17, 1)
    assert result.failed == [broken["id"]]
    listed = client.get(f"/api/recalls?carId={good['id']}", headers=bearer(token)).json()
    assert len(listed["items"]) == 17


def test_recalls_list_newest_reported_first(alex, fake_http):
    client, token, _ = alex
    car = created(client, token, "car", name="Model Y", vin=MODEL_Y)
    add_vpic(fake_http, MODEL_Y)
    add_model_y_recalls(fake_http)
    client.post(f"/api/cars/{car['id']}/recalls/check", headers=bearer(token))
    items = client.get("/api/recalls?limit=200", headers=bearer(token)).json()["items"]
    reported = [date.fromisoformat(r["reportedOn"]) for r in items if r["reportedOn"]]
    assert reported == sorted(reported, reverse=True)


def test_parse_campaign_edge_cases():
    assert nhtsa.parse_campaign("nope") is None
    assert nhtsa.parse_campaign({"Summary": "no number"}) is None
    bare = nhtsa.parse_campaign({"NHTSACampaignNumber": " 24V1 ", "ReportReceivedDate": "bad"})
    assert bare is not None
    assert (bare.campaign_id, bare.reported_on, bare.component) == ("24V1", None, None)
    assert bare.summary.startswith("NHTSA hasn't published")
    iso = nhtsa.parse_campaign({"NHTSACampaignNumber": "1", "ReportReceivedDate": "2024-02-03"})
    assert iso.reported_on == date(2024, 2, 3)


def test_recall_check_other_users_car_is_404(make_client, fake_http):
    client = make_client(SIGNUPS_ALLOWED="true")
    alex_token, _ = account(client)
    sam_token, _ = account(client, "sam@example.com")
    car = created(client, alex_token, "car", name="Model Y", vin=MODEL_Y)
    response = client.post(f"/api/cars/{car['id']}/recalls/check", headers=bearer(sam_token))
    assert response.status_code == 404
    assert fake_http.requests == []
    assert row(client, Car, car["id"]).name == "Model Y"
