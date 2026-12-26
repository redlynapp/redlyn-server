"""Garage reads (cars, status, lists), sign-in on every route, and users kept apart."""

from __future__ import annotations

from datetime import timedelta

import pytest
from garage_kit import account, created, jpeg_bytes, push_one, upload
from helpers import bearer

from redlyn.core import syncing
from redlyn.garage.common import local_today, zone_or_utc
from redlyn.models import Recall


def test_cars_default_first_and_sold_ones_hidden(client):
    token, _ = account(client)
    civic = created(client, token, "car", name="Civic")
    tesla = created(client, token, "car", name="Model Y", isDefault=True)
    sold = created(client, token, "car", name="Old truck", soldOn="2025-06-01")
    gone = created(client, token, "car", name="Mistake")
    push_one(client, token, "car", gone["id"], deleted=True)

    listed = client.get("/api/cars", headers=bearer(token)).json()
    everything = client.get("/api/cars?includeSold=true", headers=bearer(token)).json()

    assert [c["id"] for c in listed["items"]] == [tesla["id"], civic["id"]]
    assert listed["nextCursor"] is None
    assert [c["id"] for c in everything["items"]] == [tesla["id"], civic["id"], sold["id"]]
    assert client.get(f"/api/cars/{sold['id']}", headers=bearer(token)).json()["soldOn"] == (
        "2025-06-01"
    )
    assert client.get(f"/api/cars/{gone['id']}", headers=bearer(token)).status_code == 404
    assert client.get("/api/cars/not-a-uuid", headers=bearer(token)).status_code == 404


def test_garage_status_shape(client):
    token, user_id = account(client)
    today = local_today(zone_or_utc("UTC"))
    car = created(
        client,
        token,
        "car",
        name="Model Y",
        odometerBaseline=31000,
        odometerBaselineOn=str(today - timedelta(days=1)),
    )
    created(client, token, "car", name="Sold", soldOn="2025-01-01")
    reminder = created(
        client,
        token,
        "reminder",
        carId=car["id"],
        title="Tire rotation",
        dueOn=str(today + timedelta(days=34)),
        dueOdometer=32500,
    )
    for n in range(7):
        created(client, token, "reminder", carId=car["id"], title=f"R{n}", everyMonths=12 + n)
    created(client, token, "reminder", carId=car["id"], title="Off", everyMonths=1, enabled=False)
    upload(
        client,
        token,
        jpeg_bytes(),
        kind="registration",
        carId=car["id"],
        expiresOn=str(today + timedelta(days=33)),
    )
    upload(
        client,
        token,
        jpeg_bytes(),
        kind="insurance",
        carId=car["id"],
        expiresOn=str(today + timedelta(days=10)),
    )
    created(client, token, "todo", carId=car["id"], title="Mats")
    created(client, token, "todo", carId=car["id"], title="Done", done=True)
    with client.app.state.sessionmaker() as db:
        recall = Recall(user_id=user_id, car_id=car["id"], campaign_id="24V1", summary="x")
        db.add(recall)
        syncing.touch(db, recall, ["summary"])
        db.commit()

    body = client.get("/api/garage/status", headers=bearer(token)).json()

    (status,) = body["cars"]
    assert set(status) == {
        "carId",
        "name",
        "odometerEstimate",
        "nextReminders",
        "expiringDocuments",
        "unseenRecalls",
        "openTodos",
        "mpg",
        "costPerMile",
    }
    assert (status["carId"], status["name"], status["odometerEstimate"]) == (
        car["id"],
        "Model Y",
        31000,
    )
    assert len(status["nextReminders"]) == 5
    first = status["nextReminders"][0]
    assert first == {
        "reminderId": reminder["id"],
        "title": "Tire rotation",
        "nextDueOn": str(today + timedelta(days=34)),
        "nextDueOdometer": 32500,
        "daysLeft": 34,
        "milesLeft": 1500,
        "overdue": False,
    }
    assert "Off" not in {r["title"] for r in status["nextReminders"]}
    assert [d["kind"] for d in status["expiringDocuments"]] == ["insurance"]
    assert status["expiringDocuments"][0]["daysLeft"] == 10
    assert (status["unseenRecalls"], status["openTodos"]) == (1, 1)
    assert (status["mpg"], status["costPerMile"]) == (None, None)


def test_lists_filter_and_page(client):
    token, _ = account(client)
    a = created(client, token, "car", name="A")
    b = created(client, token, "car", name="B")
    created(client, token, "serviceRecord", carId=a["id"], performedOn="2026-01-01", title="Old")
    created(client, token, "serviceRecord", carId=a["id"], performedOn="2026-09-01", title="New")
    created(client, token, "serviceRecord", carId=b["id"], performedOn="2026-05-01", title="B")
    created(client, token, "todo", carId=a["id"], title="Second", position=2)
    created(client, token, "todo", carId=a["id"], title="First", position=1)
    created(client, token, "todo", carId=a["id"], title="Ticked", position=0, done=True)

    def titles(path):
        response = client.get(path, headers=bearer(token))
        assert response.status_code == 200, response.text
        return [item["title"] for item in response.json()["items"]]

    assert titles("/api/service-records") == ["New", "B", "Old"]
    assert titles(f"/api/service-records?carId={a['id']}") == ["New", "Old"]
    assert titles(f"/api/todos?carId={a['id']}") == ["Ticked", "First", "Second"]
    assert titles("/api/todos?done=false") == ["First", "Second"]
    assert titles("/api/todos?done=true") == ["Ticked"]

    page = client.get("/api/service-records?limit=2", headers=bearer(token)).json()
    rest = client.get(
        f"/api/service-records?limit=2&cursor={page['nextCursor']}", headers=bearer(token)
    ).json()
    assert [i["title"] for i in page["items"] + rest["items"]] == ["New", "B", "Old"]
    assert rest["nextCursor"] is None


@pytest.mark.parametrize("query", ["limit=0", "limit=201", "cursor=bad!", "cursor=eyJvIjotMX0"])
def test_bad_paging_is_invalid(client, query):
    token, _ = account(client)
    response = client.get(f"/api/service-records?{query}", headers=bearer(token))
    assert response.status_code == 422
    assert response.json()["error"] == "invalid_request"


GARAGE_ROUTES = [
    ("GET", "/api/cars"),
    ("GET", "/api/cars/{id}"),
    ("GET", "/api/garage/status"),
    ("GET", "/api/garage/vin/1HGCM82633A004352"),
    ("GET", "/api/service-records"),
    ("GET", "/api/reminders"),
    ("GET", "/api/todos"),
    ("GET", "/api/recalls"),
    ("POST", "/api/cars/{id}/recalls/check"),
    ("GET", "/api/cars/{id}/maintenance-report.pdf"),
    ("GET", "/api/cars/{id}/manual/questions"),
    ("POST", "/api/cars/{id}/manual/questions"),
    ("GET", "/api/documents"),
    ("POST", "/api/documents"),
    ("GET", "/api/documents/{id}"),
    ("GET", "/api/documents/{id}/file"),
    ("GET", "/api/fuel/fillups"),
    ("GET", "/api/fuel/stats?carId={id}"),
    ("POST", "/api/fuel/receipts"),
]


@pytest.mark.parametrize(("method", "path"), GARAGE_ROUTES)
def test_every_route_needs_sign_in(client, fake_http, method, path):
    token, _ = account(client)
    car = created(client, token, "car", name="Civic")
    url = path.format(id=car["id"])
    for headers in ({}, bearer("not-a-real-token")):
        response = client.request(method, url, headers=headers)
        assert response.status_code == 401, (url, response.text)
        assert response.json()["error"] == "unauthorized"
    assert fake_http.requests == []


def test_one_user_never_sees_anothers_garage(make_client, fake_claude):
    client = make_client(SIGNUPS_ALLOWED="true", ANTHROPIC_API_KEY="test-key")
    alex, _ = account(client)
    sam, _ = account(client, "sam@example.com")
    car = created(client, alex, "car", name="Model Y")
    service = created(
        client, alex, "serviceRecord", carId=car["id"], performedOn="2026-10-01", title="Oil"
    )
    created(client, alex, "reminder", carId=car["id"], title="Oil", everyMonths=6)
    created(client, alex, "todo", carId=car["id"], title="Mats")
    created(
        client,
        alex,
        "fuelFillup",
        carId=car["id"],
        filledAt="2026-10-01T10:00:00Z",
        gallons=10,
        total=40,
    )
    doc = upload(client, alex, jpeg_bytes(), kind="registration", carId=car["id"]).json()

    for path in (
        "/api/cars?includeSold=true",
        "/api/service-records",
        "/api/reminders",
        "/api/todos",
        "/api/recalls",
        "/api/documents",
        "/api/fuel/fillups",
        f"/api/service-records?carId={car['id']}",
        f"/api/documents?carId={car['id']}",
        f"/api/fuel/fillups?carId={car['id']}",
    ):
        listed = client.get(path, headers=bearer(sam))
        assert listed.status_code == 200, path
        assert listed.json() == {"items": [], "nextCursor": None}, path
    assert client.get("/api/garage/status", headers=bearer(sam)).json() == {"cars": []}

    for path in (
        f"/api/cars/{car['id']}",
        f"/api/documents/{doc['id']}",
        f"/api/documents/{doc['id']}/file",
        f"/api/fuel/stats?carId={car['id']}",
        f"/api/cars/{car['id']}/maintenance-report.pdf",
        f"/api/cars/{car['id']}/manual/questions",
    ):
        response = client.get(path, headers=bearer(sam))
        assert response.status_code == 404, path
        assert response.json()["error"] == "not_found"

    # Sam's pushes can't touch Alex's rows either.
    for type_, record_id in (("serviceRecord", service["id"]), ("document", doc["id"])):
        assert push_one(client, sam, type_, record_id, title="mine")["status"] == "rejected"
        assert push_one(client, sam, type_, record_id, deleted=True)["status"] == "rejected"
    assert fake_claude.calls == []
