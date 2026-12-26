"""GET /api/cars/{id}/maintenance-report.pdf: the per-car maintenance report."""

from __future__ import annotations

import io
from datetime import timedelta

import pytest
from garage_kit import account, add_trip, created, days_ago, iso, jpeg_bytes, push_one, upload
from helpers import bearer
from pypdf import PdfReader

from redlyn.core import syncing
from redlyn.garage.common import local_today, zone_or_utc
from redlyn.models import Recall


def _text(response) -> str:
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/pdf"
    reader = PdfReader(io.BytesIO(response.content))
    return "\n".join(page.extract_text() for page in reader.pages)


@pytest.fixture
def garage(client):
    token, user_id = account(client)
    today = local_today(zone_or_utc("UTC"))
    car = created(
        client,
        token,
        "car",
        name="Model Y",
        year=2023,
        make="TESLA",
        model="Model Y",
        vin="7SAYGDEE1PF000000",
        plate="8ABC123",
        plateState="CA",
        odometerBaseline=20000,
        odometerBaselineOn=str(today - timedelta(days=200)),
    )
    created(
        client,
        token,
        "serviceRecord",
        carId=car["id"],
        performedOn=str(today - timedelta(days=150)),
        odometer=22000,
        title="Tire rotation",
        category="tires",
        cost=60,
        shop="Discount Tire",
    )
    created(
        client,
        token,
        "serviceRecord",
        carId=car["id"],
        performedOn=str(today - timedelta(days=20)),
        odometer=25000,
        title="Cabin filter <HEPA> & wipers",
        cost=89.5,
    )
    created(
        client,
        token,
        "fuelFillup",
        carId=car["id"],
        filledAt=iso(days_ago(10)),
        gallons=10,
        total=50,
        odometer=25200,
    )
    add_trip(client, user_id, car["id"], days_ago(5), 300)
    created(
        client,
        token,
        "reminder",
        carId=car["id"],
        title="Brake fluid check",
        everyMonths=24,
        lastDoneOn=str(today - timedelta(days=800)),
    )
    created(client, token, "todo", carId=car["id"], title="Floor mats", costEstimate=120)
    upload(
        client,
        token,
        jpeg_bytes(),
        kind="registration",
        carId=car["id"],
        expiresOn=str(today + timedelta(days=12)),
        issuedOn=str(today - timedelta(days=353)),
    )
    with client.app.state.sessionmaker() as db:
        recall = Recall(
            user_id=user_id,
            car_id=car["id"],
            campaign_id="24V051000",
            component="STEERING",
            summary="Steering may lose power assist.",
            consequence="Crash risk.",
            remedy="OTA update.",
        )
        db.add(recall)
        syncing.touch(db, recall, ["summary"])
        fixed = Recall(
            user_id=user_id,
            car_id=car["id"],
            campaign_id="22V844000",
            summary="Taillights",
            fixed_on=today,
        )
        db.add(fixed)
        syncing.touch(db, fixed, ["summary"])
        db.commit()
    return client, token, user_id, car


def test_report_has_every_section(garage):
    client, token, _, car = garage
    response = client.get(f"/api/cars/{car['id']}/maintenance-report.pdf", headers=bearer(token))
    text = _text(response)

    assert response.headers["content-disposition"].startswith(
        'inline; filename="redlyn-maintenance-model-y-'
    )
    assert response.headers["cache-control"] == "private, no-store"
    for expected in (
        "MAINTENANCE REPORT",
        "Model Y",
        "2023 TESLA Model Y",
        "VIN 7SAYGDEE1PF000000",
        "All time",
        "Odometer (estimated)",
        "25,500 mi",  # 25,200 at the fill-up + 300 tracked since
        "Miles in this period",
        "5,500 mi",
        "$149.50",  # service spend
        "$50.00",  # fuel spend
        "$0.036/mi",  # (149.50 + 50) / 5,500 mi
        "Registration",
        "Expires in 12 days",
        "Brake fluid check",
        "Overdue by",
        "To-do: Floor mats (about $120.00)",
        "24V051000",
        "Steering may lose power assist.",
        "Tire rotation (tires)",
        "Discount Tire",
        "Cabin filter <HEPA> & wipers",
        "Total",
    ):
        assert expected in text, expected
    assert "22V844000" not in text  # fixed recalls aren't open
    reader = PdfReader(io.BytesIO(response.content))
    assert reader.metadata.title == "Maintenance report: Model Y"


def test_a_range_narrows_the_history_and_spend(garage):
    client, token, _, car = garage
    since = str(local_today(zone_or_utc("UTC")) - timedelta(days=60))
    text = _text(
        client.get(
            f"/api/cars/{car['id']}/maintenance-report.pdf?from={since}", headers=bearer(token)
        )
    )
    assert "Since " in text
    assert "Cabin filter" in text
    assert "Tire rotation" not in text
    assert "$89.50" in text


def test_an_empty_car_still_gets_a_report(client):
    token, _ = account(client)
    car = created(client, token, "car", name="New car")
    text = _text(client.get(f"/api/cars/{car['id']}/maintenance-report.pdf", headers=bearer(token)))
    for expected in (
        "No registration, insurance or smog documents yet.",
        "Nothing scheduled.",
        "No open recalls on file.",
        "No service records in this period.",
        "n/a",
    ):
        assert expected in text, expected


def test_unicode_and_markup_in_names_dont_break_it(client):
    token, _ = account(client)
    car = created(client, token, "car", name="Sam’s <b>car</b> & more 🚗")
    created(
        client,
        token,
        "serviceRecord",
        carId=car["id"],
        performedOn="2026-10-01",
        title="Ölwechsel </para> <font>",
        notes="x",
    )
    response = client.get(f"/api/cars/{car['id']}/maintenance-report.pdf", headers=bearer(token))
    text = _text(response)
    assert "<b>car</b> & more" in text
    assert "</para> <font>" in text


def test_report_is_owner_only_and_validates_dates(make_client):
    client = make_client(SIGNUPS_ALLOWED="true")
    alex_token, _ = account(client)
    sam_token, _ = account(client, "sam@example.com")
    car = created(client, alex_token, "car", name="Model Y")
    url = f"/api/cars/{car['id']}/maintenance-report.pdf"

    assert client.get(url).status_code == 401
    assert client.get(url, headers=bearer(sam_token)).status_code == 404
    assert client.get(f"{url}?from=yesterday", headers=bearer(alex_token)).status_code == 422
    backwards = client.get(f"{url}?from=2026-10-10&to=2026-10-01", headers=bearer(alex_token))
    assert backwards.status_code == 422
    push_one(client, alex_token, "car", car["id"], deleted=True)
    assert client.get(url, headers=bearer(alex_token)).status_code == 404
