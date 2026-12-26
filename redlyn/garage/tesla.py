"""Garage operations for the Tesla link. VIN matches never cross account boundaries."""

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..core.errors import ApiError
from ..core.syncing import PushChange
from ..core.timestamps import utcnow
from ..models import Car, User, new_id
from .pushing import apply_push
from .sync import CAR


def matching_cars(db: Session, user_id: str, vin: str) -> list[Car]:
    return list(
        db.scalars(
            select(Car)
            .where(
                Car.user_id == user_id,
                func.upper(Car.vin) == vin,
                Car.deleted_at.is_(None),
                or_(Car.sold_on.is_(None), Car.sold_on > utcnow().date()),
            )
            .order_by(Car.id)
        )
    )


def link_car(db: Session, user: User, vin: str, name: str, car_id: str | None, create: bool) -> Car:
    matches = matching_cars(db, user.id, vin)
    if car_id is not None:
        car = next((car for car in matches if car.id == car_id), None)
        if car is None:
            raise ApiError(404, "not_found", "No matching car with that VIN was found.")
        return car
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise ApiError(409, "conflict", "More than one car has this VIN. Choose a carId.")
    if not create:
        raise ApiError(409, "tesla_car_missing", "Add this Tesla to your garage first.")
    result = apply_push(
        CAR,
        db,
        user,
        PushChange(
            type="car",
            id=new_id(),
            updated_at=utcnow(),
            fields={"name": name, "vin": vin, "make": "Tesla", "fuelType": "electric"},
        ),
    )
    return result.row
