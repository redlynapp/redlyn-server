import io
import json
import zipfile

from garage_kit import account, created, push_one
from helpers import bearer
from sqlalchemy import select
from tesla_kit import connect, create_car, make_tesla, status

from redlyn.models import TeslaAccount, TeslaVehicle


def test_matches_vin_within_user_and_offers_car_creation(make_client, fake_tesla):
    client, token, _ = make_tesla(make_client, SIGNUPS_ALLOWED="true")
    other, _ = account(client, "other@example.com")
    other_car = created(client, other, "car", name="Other Tesla", vin=fake_tesla.VIN)
    result = connect(client, token)
    vehicle = result["vehicles"][0]
    assert vehicle["needsCar"] and vehicle["carId"] is None
    response = client.post(
        f"/api/tesla/vehicles/{vehicle['id']}/link",
        json={"carId": other_car["id"]},
        headers=bearer(token),
    )
    assert response.status_code == 404
    car_id = create_car(client, token, vehicle)
    assert create_car(client, token, vehicle) == car_id  # retry never duplicates the car
    cars = client.get("/api/cars", headers=bearer(token)).json()["items"]
    assert len(cars) == 1
    assert cars[0]["fuelType"] == "electric" and cars[0]["vin"] == fake_tesla.VIN
    assert status(client, token)["vehicles"][0]["carId"] == car_id
    assert status(client, other)["vehicles"] == []
    assert (
        client.post(
            f"/api/tesla/vehicles/{vehicle['id']}/link",
            json={"createCar": True},
            headers=bearer(other),
        ).status_code
        == 409
    )


def test_existing_vin_match_and_deleted_car_detaches(make_client, fake_tesla):
    client, token, _ = make_tesla(make_client)
    car = created(client, token, "car", name="My Tesla", vin=fake_tesla.VIN)
    vehicle = connect(client, token)["vehicles"][0]
    assert vehicle["carId"] == car["id"]
    push_one(client, token, "car", car["id"], deleted=True)
    assert status(client, token)["vehicles"][0]["needsCar"] is True


def test_vin_edits_detach_link_and_ambiguous_vins_require_choice(make_client, fake_tesla):
    client, token, _ = make_tesla(make_client)
    first = created(client, token, "car", name="First", vin=fake_tesla.VIN)
    second = created(client, token, "car", name="Second", vin=fake_tesla.VIN)
    vehicle = connect(client, token)["vehicles"][0]
    assert vehicle["needsCar"]
    response = client.post(
        f"/api/tesla/vehicles/{vehicle['id']}/link", json={"createCar": True}, headers=bearer(token)
    )
    assert response.status_code == 409
    response = client.post(
        f"/api/tesla/vehicles/{vehicle['id'].upper()}/link",
        json={"carId": first["id"].upper()},
        headers=bearer(token),
    )
    assert response.json()["carId"] == first["id"]
    push_one(client, token, "car", first["id"], vin="1HGCM82633A004352")
    assert status(client, token)["vehicles"][0]["carId"] == second["id"]


def test_status_never_polls_and_removed_vehicles_disappear(make_client, fake_tesla):
    client, token, _ = make_tesla(make_client)
    connect(client, token)
    count = len(fake_tesla.http.requests)
    for _ in range(3):
        assert status(client, token)["vehicles"]
    assert len(fake_tesla.http.requests) == count
    fake_tesla.inventory = []
    assert client.get("/api/tesla/vehicles", headers=bearer(token)).json()["items"] == []
    assert status(client, token)["vehicles"] == []


def test_discovery_paginates_before_removing_old_links(make_client, fake_tesla):
    client, token, _ = make_tesla(make_client)
    connect(client, token)
    batch = [
        {"vin": f"7SAYGDEE1PF{i:06d}", "display_name": "Tesla", "state": "offline"}
        for i in range(100)
    ]
    fake_tesla.http.add(
        "GET",
        fake_tesla.FLEET + "/api/1/vehicles",
        params={"page": "1", "per_page": "100"},
        json={"response": batch},
    )
    fake_tesla.http.add(
        "GET",
        fake_tesla.FLEET + "/api/1/vehicles",
        params={"page": "2", "per_page": "100"},
        json={"response": [{"vin": "7SAYGDEE1PF000100"}]},
    )
    result = client.get("/api/tesla/vehicles", headers=bearer(token))
    assert result.status_code == 200, result.text
    assert len(result.json()["items"]) == 101
    fake_tesla.http.add("GET", fake_tesla.FLEET + "/api/1/vehicles", status=500, json={})
    assert client.get("/api/tesla/vehicles", headers=bearer(token)).status_code == 502
    assert len(status(client, token)["vehicles"]) == 101


def test_upstream_error_does_not_expose_body_or_credentials(make_client, fake_tesla, caplog):
    client, token, _ = make_tesla(make_client)
    connect(client, token)
    secret = "sensitive-upstream-body"
    fake_tesla.http.add(
        "GET", fake_tesla.FLEET + "/api/1/vehicles", status=500, json={"error": secret}
    )
    result = client.get("/api/tesla/vehicles", headers=bearer(token))
    assert result.status_code == 502
    assert secret not in result.text and secret not in caplog.text
    assert status(client, token)["errors"]
    assert status(client, token)["usage"]["calls"] == 3


def test_other_user_cannot_link_vehicle_or_disconnect_owner(make_client, fake_tesla):
    client, token, user_id = make_tesla(make_client, SIGNUPS_ALLOWED="true")
    other, _ = account(client, "other@example.com")
    vehicle = connect(client, token)["vehicles"][0]
    connect(client, other)
    result = client.post(
        f"/api/tesla/vehicles/{vehicle['id']}/link", json={"createCar": True}, headers=bearer(other)
    )
    assert result.status_code == 404
    client.post("/api/tesla/disconnect", headers=bearer(other))
    assert status(client, token)["connected"]
    with client.app.state.sessionmaker() as db:
        assert db.get(TeslaAccount, user_id).refresh_token
        assert (
            len(db.scalars(select(TeslaVehicle).where(TeslaVehicle.user_id == user_id)).all()) == 1
        )


def test_export_excludes_credentials(make_client, fake_tesla):
    client, token, _ = make_tesla(make_client)
    connect(client, token)
    response = client.get("/api/export", headers=bearer(token))
    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        payload = archive.read("redlyn-export.json")
        records = json.loads(payload)["records"]
        assert "teslaReading" in records
        assert b"fake-tesla-access" not in payload and b"fake-tesla-refresh" not in payload
