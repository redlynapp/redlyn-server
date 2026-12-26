"""Say it to log it: "I just added 6 quarts of oil to my Malibu" as a draft service record.

For a sentence the app couldn't place by itself, and only with AI on. Nothing is saved here: the
reply is a draft, and the person logs it through sync like any service.

The fast tier reads the sentence with the person's cars (names, year, make, model, quick specs)
and today's date. Anything it says is checked: the car must be one of theirs, the day can't be
in the future or more than a year back, and amounts must be sane.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date, timedelta
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..core.ai import AiFailed, AiProvider, record
from ..core.errors import ApiError
from ..core.schema import ApiModel
from ..models import User
from . import specs as spec_store
from .status import live_cars

Kind = Literal[
    "oil_change",
    "oil_top_off",
    "wipers",
    "tires",
    "tire_rotation",
    "engine_air_filter",
    "cabin_air_filter",
    "coolant",
    "brake_fluid",
    "transmission_fluid",
    "washer_fluid",
    "battery",
    "spark_plugs",
    "brakes",
    "other",
]
Unit = Literal["qt", "gal", "L", "oz", "mL", "each"]
# What was done to it: replaced, flushed or serviced; only added to (topped up); only looked at.
Action = Literal["replaced", "added", "checked", "other"]

TIMEOUT = 15.0  # the person is waiting with the card half drawn
OLDEST_DAYS = 400
SPEC_KEYS_SENT = ("oil", "oilCapacity", "coolant", "transmissionFluid", "brakeFluid", "wiperDriver")

INSTRUCTIONS = """You turn one sentence about car work into a service log entry, inside Redlyn, \
a mileage and car app. The owner said it in a hurry; read it the way they meant it.

- car_id: which of their cars it was, by name, nickname, model or make. Null if you can't tell \
and they have more than one car.
- performed_on: the date, as YYYY-MM-DD. "Just", "today" or no day: today. "Yesterday": the \
day before. A weekday ("Monday") is the most recent one, today included. Never a future date.
- kind: what was done. Adding oil is oil_top_off unless they say it was an oil change. \
title: a short log line ("Oil top-off", "Oil change", "New wiper blades").
- quantity and unit: how much went in, if they said ("6 quarts" is 6 qt; "a quart" is 1 qt).
- product: what went in, only if they named it ("5W-30", "Rain-X wipers"). Null otherwise; the \
app fills it from the car's quick specs.
- action: replaced when they say a part was replaced or new, or a fluid was changed, flushed or \
serviced; added when they only added or topped it up ("refilled the brake fluid"); checked when \
they only looked at or checked it ("checked the cabin air filter"); other when you can't tell. \
Only replaced closes a to-do or counts for a reminder, so never guess replaced.
- cost: dollars, if they said. odometer: miles on the odometer, only if they said it.
- ask_change_or_top_off: true when they added oil and the amount is about what the engine holds \
(look at the car's oilCapacity), so it might have been a full oil change."""


class AiDraft(BaseModel):
    car_id: str | None = Field(description="One of the car ids given, or null.")
    performed_on: str | None = Field(description="YYYY-MM-DD.")
    kind: Kind
    title: str = Field(description="A short log line.")
    quantity: float | None
    unit: Unit | None
    product: str | None
    cost: float | None
    odometer: float | None
    ask_change_or_top_off: bool
    action: Action


class WorkDraft(ApiModel):
    """POST /api/garage/understand: the draft, checked. Not saved."""

    car_id: str | None
    performed_on: date
    kind: str
    title: str
    category: str
    quantity: float | None
    unit: str | None
    product: str | None
    cost: float | None
    odometer: float | None
    ask_change_or_top_off: bool
    # replaced|added|checked|other: only "replaced" closes a to-do or satisfies a reminder.
    action: str


CATEGORY: dict[str, str] = {
    "oil_change": "oil",
    "oil_top_off": "oil",
    "wipers": "wipers",
    "tires": "tires",
    "tire_rotation": "tires",
    "engine_air_filter": "filters",
    "cabin_air_filter": "filters",
    "coolant": "fluids",
    "brake_fluid": "fluids",
    "transmission_fluid": "fluids",
    "washer_fluid": "fluids",
    "battery": "battery",
    "spark_plugs": "engine",
    "brakes": "brakes",
    "other": "other",
}


def understand(
    db: Session,
    provider: AiProvider,
    user: User,
    text: str,
    today: date,
    *,
    recheck: Callable[[], bool] | None = None,
) -> WorkDraft:
    """Ask the fast tier, then check what it said. Raises AiFailed (recorded), or 409
    ai_settings_changed when `recheck` says their AI settings changed just before the call."""
    cars = live_cars(db, user.id)
    garage = []
    for car in cars:
        quick = {
            item.key: " ".join(
                str(p) for p in (item.value, item.amount, item.unit) if p is not None
            )
            for item in spec_store.resolve(car).items
            if item.key in SPEC_KEYS_SENT
        }
        garage.append(
            {
                "id": car.id,
                "name": car.name,
                "year": car.year,
                "make": car.make,
                "model": car.model,
                "trim": car.trim,
                "fuelType": car.fuel_type,
                "default": car.is_default,
                "quickSpecs": quick,
            }
        )
    content = (
        f"Today is {today.strftime('%A')}, {today.isoformat()}.\n"
        f"Their cars: {json.dumps(garage, ensure_ascii=False)}\n"
        f"What they said: {text}"
    )
    # Right before anything goes out: still the AI and the yes the request began with.
    if recheck is not None and not recheck():
        raise ApiError(
            409, "ai_settings_changed", "Your AI settings changed. Say it again to log it."
        )
    try:
        result = provider.complete_json(
            tier="fast",
            system=INSTRUCTIONS,
            content=content,
            output=AiDraft,
            purpose="work",
            timeout=TIMEOUT,
            max_retries=0,
        )
    except AiFailed as failure:
        record(db, user_id=user.id, purpose="work", outcome=failure)
        db.commit()
        raise
    record(db, user_id=user.id, purpose="work", outcome=result)
    db.commit()
    return checked(result.data, {car.id for car in cars}, today)


def checked(draft: AiDraft, car_ids: set[str], today: date) -> WorkDraft:
    """What the model said, kept only where it makes sense."""
    car_id = draft.car_id if draft.car_id in car_ids else None
    if car_id is None and len(car_ids) == 1:
        car_id = next(iter(car_ids))
    day = today
    if draft.performed_on:
        try:
            said = date.fromisoformat(draft.performed_on)
        except ValueError:
            said = today
        if today - timedelta(days=OLDEST_DAYS) <= said <= today:
            day = said

    def sane(value: float | None, top: float) -> float | None:
        return value if value is not None and 0 < value <= top else None

    quantity = sane(draft.quantity, 1_000)
    title = " ".join(draft.title.split())[:200] or "Service"
    product = " ".join((draft.product or "").split())[:120] or None
    return WorkDraft(
        car_id=car_id,
        performed_on=day,
        kind=draft.kind,
        title=title,
        category=CATEGORY.get(draft.kind, "other"),
        quantity=quantity,
        unit=draft.unit if quantity is not None else None,
        product=product,
        cost=sane(draft.cost, 100_000),
        odometer=sane(draft.odometer, 10_000_000),
        ask_change_or_top_off=draft.ask_change_or_top_off and draft.kind.startswith("oil"),
        action=draft.action,
    )
