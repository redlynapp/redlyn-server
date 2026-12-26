"""The `place` and `workSchedule` sync record types (docs/API.md, Record types)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field, field_validator
from sqlalchemy.orm import Session

from ..core import syncing
from ..core.syncing import PushChange, PushResult
from ..core.timestamps import format_utc
from ..driving import pushing
from ..driving.pushing import (
    FieldsModel,
    UuidStr,
    get_own,
    invalid,
    not_found,
    parse_fields,
    require_owned,
)
from ..driving.scrub import scrub_place
from ..driving.units import (
    check_hhmm,
    check_timezone,
    mask_to_weekdays,
    parse_hhmm,
    weekdays_to_mask,
)
from ..models import Place, User, WorkSchedule

PlaceKind = Literal["home", "work", "client", "store", "daycare", "other"]
Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

DEFAULT_RADIUS_M = 150.0
DEFAULT_GRACE_MINUTES = 45
"""Room for a stop on the way, like picking up a child."""
MAX_GRACE_MINUTES = 360


# --- place ------------------------------------------------------------------------------------


class PlaceFields(FieldsModel):
    name: str = Field(None, min_length=1, max_length=120)
    kind: PlaceKind = None  # type: ignore[assignment]
    lat: float = Field(None, ge=-90, le=90)
    lon: float = Field(None, ge=-180, le=180)
    radius_m: float = Field(None, ge=25, le=2000)
    address: str | None = Field(None, max_length=300)
    notes: str | None = Field(None, max_length=10_000)

    @field_validator("name")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("can't be blank")
        return value


PLACE_REQUIRED = ("name", "kind", "lat", "lon")
_PLACE_MOVES = {"lat", "lon", "radius_m"}
_PLACE_WORDS = {"address", "name"}


def place_to_json(place: Place) -> dict[str, Any]:
    return {
        "id": place.id,
        "name": place.name,
        "kind": place.kind,
        "lat": place.lat,
        "lon": place.lon,
        "radiusM": place.radius_m,
        "address": place.address,
        "notes": place.notes,
        "createdAt": format_utc(place.created_at),
        "updatedAt": format_utc(place.updated_at),
    }


def apply_place_push(db: Session, user: User, change: PushChange) -> PushResult:
    row = get_own(db, Place, user.id, change.id)
    effects = pushing.effects()
    if change.deleted:
        if row is None:
            raise not_found()
        pushing.soft_delete(db, row)
        scrub_place(db, row)  # a tombstone keeps no name, position or address
        effects.places_changed.add(row.id)
        return PushResult.deleted()

    fields = parse_fields(PlaceFields, change.fields)
    values = fields.sent()
    if row is None:
        missing = [name for name in PLACE_REQUIRED if values.get(name) is None]
        if missing:
            raise invalid(f"{_camel(missing[0])}: Field required")
        row = Place(id=change.id, user_id=user.id, radius_m=DEFAULT_RADIUS_M, field_clock={})
        db.add(row)
        syncing.merge(db, row, values, change.updated_at)
        effects.places_changed.add(row.id)
        return PushResult.created(row)

    applied = syncing.merge(db, row, values, change.updated_at)
    if _PLACE_MOVES & set(applied):
        effects.places_changed.add(row.id)
    elif _PLACE_WORDS & set(applied):
        effects.places_renamed.add(row.id)
    if "kind" in applied:
        # Home and work places drive the commute rule.
        effects.rules_changed = True
    return PushResult.edited(row, applied)


# --- workSchedule -----------------------------------------------------------------------------


class WorkScheduleFields(FieldsModel):
    label: str | None = Field(None, max_length=80)
    place_id: UuidStr | None = None
    weekdays: list[Weekday] = Field(None, min_length=1, max_length=7)
    start_time: str = None  # type: ignore[assignment]
    end_time: str = None  # type: ignore[assignment]
    timezone: str = None  # type: ignore[assignment]
    grace_minutes: int = Field(None, ge=0, le=MAX_GRACE_MINUTES)

    @field_validator("weekdays")
    @classmethod
    def _unique_days(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("list each weekday once")
        return value

    @field_validator("start_time", "end_time")
    @classmethod
    def _time(cls, value: str) -> str:
        return check_hhmm(value)

    @field_validator("timezone")
    @classmethod
    def _zone(cls, value: str) -> str:
        return check_timezone(value)


SCHEDULE_REQUIRED = ("weekdays", "start_time", "end_time", "timezone")


def work_schedule_to_json(row: WorkSchedule) -> dict[str, Any]:
    return {
        "id": row.id,
        "label": row.label,
        "placeId": row.place_id,
        "weekdays": mask_to_weekdays(row.weekday_mask),
        "startTime": row.start_time,
        "endTime": row.end_time,
        "timezone": row.timezone,
        "graceMinutes": row.grace_minutes,
        "createdAt": format_utc(row.created_at),
        "updatedAt": format_utc(row.updated_at),
    }


def apply_work_schedule_push(db: Session, user: User, change: PushChange) -> PushResult:
    row = get_own(db, WorkSchedule, user.id, change.id)
    effects = pushing.effects()
    if change.deleted:
        if row is None:
            raise not_found()
        pushing.soft_delete(db, row)
        effects.rules_changed = True
        return PushResult.deleted()

    fields = parse_fields(WorkScheduleFields, change.fields)
    values = fields.sent()
    if "weekdays" in values:
        values["weekday_mask"] = weekdays_to_mask(values.pop("weekdays"))
    require_owned(db, Place, user.id, values.get("place_id"), "placeId")

    created = row is None
    if created:
        missing = [
            name
            for name in SCHEDULE_REQUIRED
            if values.get("weekday_mask" if name == "weekdays" else name) is None
        ]
        if missing:
            raise invalid(f"{_camel(missing[0])}: Field required")
        row = WorkSchedule(
            id=change.id,
            user_id=user.id,
            grace_minutes=DEFAULT_GRACE_MINUTES,
            field_clock={},
        )
        db.add(row)

    applied = syncing.merge(db, row, values, change.updated_at)
    if applied:
        effects.rules_changed = True
    if parse_hhmm(row.start_time) == parse_hhmm(row.end_time):
        raise invalid("endTime: must be different from startTime")
    return PushResult.created(row) if created else PushResult.edited(row, applied)


def _camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(part.title() for part in rest)
