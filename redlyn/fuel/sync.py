"""The `fuelFillup` sync type, and filling in the third of gallons, price and total.

**Two of three.** A fill-up needs at least two of gallons, price per gallon and total; the
server works out the third (docs/API.md, "fuelFillup"). When an edit changes one of them, the
one it didn't touch follows:
- gallons or price changed → total = gallons × price;
- total changed → price = total ÷ gallons;
- two changed → the third from those two;
- all three sent → kept exactly as sent (receipts can carry discounts).
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy.orm import Session

from ..core.errors import ApiError
from ..core.syncing import touch
from ..garage.common import check_ref, to_cents, to_mills
from ..garage.pushing import PushContext, PushSpec, blank_to_none, sync_type
from ..garage.reminders import recompute_for_car
from ..models import Car, Document, FuelFillup
from .schemas import TRIO, FillupFields, to_json


def _convert(ctx: PushContext) -> dict[str, Any]:
    values: dict[str, Any] = {}
    db, user_id = ctx.db, ctx.user.id
    for name in (
        "filled_at",
        "gallons",
        "odometer",
        "lat",
        "lon",
        "notes",
        "dash_mpg",
        "trip_miles",
        "date_window_from",
        "date_window_to",
    ):
        if ctx.has(name):
            values[name] = ctx.get(name)
    for name in ("fuel_grade", "station", "station_address"):
        if ctx.has(name):
            values[name] = blank_to_none(ctx.get(name))
    if ctx.has("price_per_gallon"):
        values["price_per_gallon_mills"] = to_mills(ctx.get("price_per_gallon"))
    if ctx.has("total"):
        values["total_cents"] = to_cents(ctx.get("total"))
    if ctx.has("is_full_tank"):
        values["is_full_tank"] = ctx.get("is_full_tank") is not False
    if ctx.has("mpg_confirmed"):
        values["mpg_confirmed"] = ctx.get("mpg_confirmed") is True
    if ctx.has("car_id"):
        check_ref(db, Car, user_id, ctx.get("car_id"), "carId")
        values["car_id"] = ctx.get("car_id")
    if ctx.has("receipt_document_id"):
        check_ref(db, Document, user_id, ctx.get("receipt_document_id"), "receiptDocumentId")
        values["receipt_document_id"] = ctx.get("receipt_document_id")
    if ctx.has("document_ids"):
        ids = list(dict.fromkeys(ctx.get("document_ids") or []))  # in order, once each
        for document_id in ids:
            check_ref(db, Document, user_id, document_id, "documentIds")
        values["document_ids"] = ids
    return values


def _check(db: Session, row: FuelFillup) -> None:
    check_fillup(row)


def check_fillup(row: FuelFillup) -> None:
    """What every fill-up must hold, however it was written (push, receipt, scanned stack)."""
    if sum(getattr(row, name) is not None for name in TRIO) < 2:
        raise ApiError(
            422,
            "invalid_request",
            "gallons: Give at least two of gallons, pricePerGallon and total.",
        )
    start, end = row.date_window_from, row.date_window_to
    if (start is None) != (end is None) or (start is not None and end is not None and start > end):
        raise ApiError(
            422,
            "invalid_request",
            "dateWindowFrom: Give both ends of the date window, the earlier one first.",
        )


def derive_third(row: FuelFillup, changed: set[str]) -> str | None:
    """Fill in the dependent one of gallons, price and total. Returns the field it set."""
    gallons, mills, cents = row.gallons, row.price_per_gallon_mills, row.total_cents
    missing = [name for name in TRIO if getattr(row, name) is None]
    changed_trio = changed & set(TRIO)

    if len(missing) == 1:
        target = missing[0]
    elif missing or len(changed_trio) in (0, 3):
        return None
    elif len(changed_trio) == 2:
        (target,) = set(TRIO) - changed_trio
    elif "total_cents" in changed_trio:
        target = "price_per_gallon_mills"
    else:
        target = "total_cents"

    if target == "total_cents" and gallons is not None and mills is not None:
        amount = Decimal(str(gallons)) * Decimal(mills) / 10
    elif target == "price_per_gallon_mills" and gallons and cents is not None:
        amount = Decimal(cents) * 10 / Decimal(str(gallons))
    elif target == "gallons" and mills and cents is not None:
        amount = Decimal(cents) * 10 / Decimal(mills)
    else:
        return None
    # Derived amounts must obey the same upper bounds as submitted amounts. Check before
    # quantizing: tiny positive gallons can produce hundreds of digits (or overflow SQLite).
    name, maximum = {
        "gallons": ("gallons", 1000),
        "price_per_gallon_mills": ("pricePerGallon", 100_000),
        "total_cents": ("total", 10_000_000),
    }[target]
    if not amount.is_finite() or not 0 <= amount <= maximum:
        raise ApiError(422, "invalid_request", f"{name}: The calculated amount is too large.")
    value: Any = (
        float(amount.quantize(Decimal("0.001"), ROUND_HALF_UP))
        if target == "gallons"
        else int(amount.quantize(Decimal(1), ROUND_HALF_UP))
    )
    if getattr(row, target) == value:
        return None
    setattr(row, target, value)
    return target


def _after_write(ctx: PushContext, row: FuelFillup, applied: set[str], created: bool) -> None:
    derived = derive_third(row, applied)
    if derived is not None:
        touch(ctx.db, row, [derived])
    if row.odometer is not None and (created or applied & {"odometer", "filled_at", "car_id"}):
        recompute_for_car(ctx.db, row.user_id, row.car_id)


SPEC = PushSpec(
    name="fuelFillup",
    model=FuelFillup,
    fields=FillupFields,
    to_json=to_json,
    convert=_convert,
    required=("filled_at",),
    defaults=lambda: {"is_full_tank": True, "source": "manual"},
    check=_check,
    after_write=_after_write,
    wire_names={"price_per_gallon_mills": "pricePerGallon", "total_cents": "total"},
)

SYNC_TYPES = [sync_type(SPEC)]
