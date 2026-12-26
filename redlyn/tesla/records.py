"""Pull-only Tesla readings; the garage and reports reuse these scoped reads."""

from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.timestamps import format_utc
from ..models import TeslaReading


def readings(db: Session, user_id: str, car_ids: Iterable[str]) -> list[TeslaReading]:
    return list(
        db.scalars(
            select(TeslaReading)
            .where(
                TeslaReading.user_id == user_id,
                TeslaReading.car_id.in_(set(car_ids)),
                TeslaReading.deleted_at.is_(None),
            )
            .order_by(TeslaReading.read_at, TeslaReading.id)
        )
    )


def reading_json(row: TeslaReading) -> dict[str, Any]:
    return {
        "id": row.id,
        "carId": row.car_id,
        "readOn": row.read_on.isoformat(),
        "readAt": format_utc(row.read_at),
        "odometer": row.odometer,
        "batteryLevel": row.battery_level,
        "chargingState": row.charging_state,
        "createdAt": format_utc(row.created_at),
        "updatedAt": format_utc(row.updated_at),
    }
