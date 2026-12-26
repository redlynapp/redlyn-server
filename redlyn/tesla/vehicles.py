"""Vehicle discovery, VIN matching, and local status. Status never polls Tesla."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..core.config import Settings
from ..core.errors import ApiError
from ..core.timestamps import format_utc, utcnow
from ..garage.tesla import link_car, matching_cars
from ..models import TeslaAccount, TeslaVehicle, User
from . import budget, records
from .client import Tesla, bad_reply

VIN = re.compile(r"[A-HJ-NPR-Z0-9]{17}")


def account_for(db: Session, user_id: str) -> TeslaAccount | None:
    return db.scalar(
        select(TeslaAccount)
        .where(TeslaAccount.user_id == user_id)
        .execution_options(populate_existing=True)
    )


def linked(db: Session, user_id: str) -> list[TeslaVehicle]:
    return list(
        db.scalars(
            select(TeslaVehicle)
            .where(TeslaVehicle.user_id == user_id)
            .order_by(TeslaVehicle.name, TeslaVehicle.id)
        )
    )


def discover(tesla: Tesla) -> None:
    db, user_id = tesla.db, tesla.account.user_id
    found: dict[str, dict] = {}
    page = 1
    while True:
        data = tesla.vehicles(page)
        batch = data.get("response")
        if not isinstance(batch, list):
            raise bad_reply()
        for item in batch:
            if not isinstance(item, dict) or not isinstance(item.get("vin"), str):
                raise bad_reply()
            vin = item["vin"].upper()
            if not VIN.fullmatch(vin) or vin in found:
                raise bad_reply()
            found[vin] = item
        if len(batch) < 100:
            break
        page += 1  # bounded by the durable daily budget, even if Tesla's pagination misbehaves
    existing = {row.vin: row for row in linked(db, user_id)}
    for vin, item in found.items():
        row = existing.get(vin)
        if row is None:
            row = TeslaVehicle(user_id=user_id, vin=vin)
            db.add(row)
        name = item.get("display_name")
        row.name = name.strip()[:80] if isinstance(name, str) and name.strip() else "Tesla"
        row.state = vehicle_state(item)
        row.checked_at = tesla.now
        match(db, row)
    for vin, row in existing.items():
        if vin not in found:
            db.delete(row)
    tesla.account.last_error = None
    db.commit()


def vehicle_state(data: dict) -> str:
    value = data.get("state")
    return value if value in ("online", "asleep", "offline") else "unknown"


def match(db: Session, vehicle: TeslaVehicle) -> None:
    matches = matching_cars(db, vehicle.user_id, vehicle.vin)
    if vehicle.car_id not in {car.id for car in matches}:
        vehicle.car_id = matches[0].id if len(matches) == 1 else None


def attach(
    db: Session, user: User, vehicle_id: str, car_id: str | None, create: bool, name: str | None
) -> TeslaVehicle:
    row = db.scalar(
        select(TeslaVehicle).where(
            TeslaVehicle.user_id == user.id,
            TeslaVehicle.id == vehicle_id,
        )
    )
    if row is None:
        raise ApiError(404, "not_found", "That Tesla vehicle wasn't found.")
    car = link_car(db, user, row.vin, name or row.name, car_id, create)
    row.car_id = car.id
    db.commit()
    return row


def status(db: Session, user_id: str, settings: Settings) -> dict[str, Any]:
    account = account_for(db, user_id)
    vehicles = linked(db, user_id)
    for row in vehicles:
        match(db, row)
    db.commit()
    history = records.readings(db, user_id, [row.car_id for row in vehicles if row.car_id])
    latest = {row.car_id: records.reading_json(row) for row in history}
    calls, cost = budget.usage(db, user_id, utcnow())
    errors = [account.last_error] if account and account.last_error else []
    errors.extend(row.last_error for row in vehicles if row.last_error)
    return {
        "enabled": settings.tesla_enabled,
        "connected": bool(account and account.refresh_token),
        "connectedAt": format_utc(account.connected_at)
        if account and account.connected_at
        else None,
        "vehicles": [vehicle_json(row, latest.get(row.car_id)) for row in vehicles],
        "lastReading": records.reading_json(history[-1]) if history else None,
        "errors": errors,
        "retryAfter": format_utc(account.retry_after) if account and account.retry_after else None,
        "usage": {
            "date": utcnow().date().isoformat(),
            "calls": calls,
            "reservedCost": cost / 1_000_000,
            "dailyCallLimit": settings.tesla_daily_call_limit,
            "dailyBudget": settings.tesla_daily_budget_cents / 100,
        },
    }


def vehicle_json(row: TeslaVehicle, reading: dict | None = None) -> dict[str, Any]:
    return {
        "id": row.id,
        "vin": row.vin,
        "name": row.name,
        "state": row.state,
        "carId": row.car_id,
        "needsCar": row.car_id is None,
        "checkedAt": format_utc(row.checked_at) if row.checked_at else None,
        "lastReading": reading,
        "lastError": row.last_error,
    }


def forget(db: Session, user_id: str) -> None:
    db.execute(delete(TeslaVehicle).where(TeslaVehicle.user_id == user_id))
    db.execute(delete(TeslaAccount).where(TeslaAccount.user_id == user_id))
    db.commit()  # history and call reservations deliberately survive disconnect
