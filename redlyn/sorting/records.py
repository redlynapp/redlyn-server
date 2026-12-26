"""The `sortingRule` sync record type (docs/API.md, Record types: sortingRule)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field, field_validator
from sqlalchemy.orm import Session

from ..core import syncing
from ..core.schema import UtcTimestamp
from ..core.syncing import PushChange, PushResult
from ..core.timestamps import format_utc
from ..driving import pushing
from ..driving.pushing import FieldsModel, UuidStr, get_own, invalid, not_found, parse_fields
from ..driving.units import check_hhmm, format_hhmm, mask_to_weekdays, parse_hhmm, weekdays_to_mask
from ..models import Place, SortingRule, User

Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
Tag = Literal["business", "commute", "personal"]
RuleKind = Literal["route", "place", "commute_stop", "business_trip"]

# Wire names for the stored columns, so a push result's "applied" list reads like the record.
WIRE_NAMES = {
    "weekday_mask": "weekdays",
    "start_minute": "startTime",
    "end_minute": "endTime",
}


class SortingRuleFields(FieldsModel):
    # User commute stops name a place; learned ones also remember a particular leg.
    kind: RuleKind = None  # type: ignore[assignment]
    start_place_id: UuidStr | None = None
    end_place_id: UuidStr | None = None
    place_id: UuidStr | None = None
    both_directions: bool = None  # type: ignore[assignment]
    weekdays: list[Weekday] | None = Field(None, min_length=1, max_length=7)
    start_time: str | None = None
    end_time: str | None = None
    tag: Tag = None  # type: ignore[assignment]
    enabled: bool = None  # type: ignore[assignment]
    notes: str | None = Field(None, max_length=2000)
    # business_trip only
    starts_at: UtcTimestamp | None = None
    ends_at: UtcTimestamp | None = None
    purpose: str | None = Field(None, max_length=300)

    @field_validator("weekdays")
    @classmethod
    def _unique_days(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and len(set(value)) != len(value):
            raise ValueError("list each weekday once")
        return value

    @field_validator("start_time", "end_time")
    @classmethod
    def _time(cls, value: str | None) -> str | None:
        return None if value is None else check_hhmm(value)


def sorting_rule_to_json(rule: SortingRule) -> dict[str, Any]:
    return {
        "id": rule.id,
        "kind": rule.kind,
        "startPlaceId": rule.start_place_id,
        "endPlaceId": rule.end_place_id,
        "placeId": rule.place_id,
        "bothDirections": rule.both_directions,
        "weekdays": None if rule.weekday_mask is None else mask_to_weekdays(rule.weekday_mask),
        "startTime": None if rule.start_minute is None else format_hhmm(rule.start_minute),
        "endTime": None if rule.end_minute is None else format_hhmm(rule.end_minute),
        "tag": rule.tag,
        "source": rule.source,
        "timesSeen": rule.times_seen,
        "lastSeenAt": format_utc(rule.last_seen_at) if rule.last_seen_at else None,
        "enabled": rule.enabled,
        "notes": rule.notes,
        "startsAt": format_utc(rule.starts_at) if rule.starts_at else None,
        "endsAt": format_utc(rule.ends_at) if rule.ends_at else None,
        "purpose": rule.purpose,
        "createdAt": format_utc(rule.created_at),
        "updatedAt": format_utc(rule.updated_at),
    }


def apply_sorting_rule_push(db: Session, user: User, change: PushChange) -> PushResult:
    row = get_own(db, SortingRule, user.id, change.id)
    effects = pushing.effects()
    if change.deleted:
        if row is None:
            raise not_found()
        pushing.soft_delete(db, row)
        effects.rules_changed = True
        return PushResult.deleted()

    fields = parse_fields(SortingRuleFields, change.fields)
    values = fields.sent()
    if "weekdays" in values:
        days = values.pop("weekdays")
        values["weekday_mask"] = None if days is None else weekdays_to_mask(days)
    for wire, column in (("start_time", "start_minute"), ("end_time", "end_minute")):
        if wire in values:
            text = values.pop(wire)
            values[column] = None if text is None else parse_hhmm(text)
    for name, wire in (
        ("start_place_id", "startPlaceId"),
        ("end_place_id", "endPlaceId"),
        ("place_id", "placeId"),
    ):
        pushing.require_owned(db, Place, user.id, values.get(name), wire)

    created = row is None
    if created:
        for name in ("kind", "tag"):
            if values.get(name) is None:
                raise invalid(f"{name}: Field required")
        row = SortingRule(
            id=change.id,
            user_id=user.id,
            source="user",
            times_seen=0,
            both_directions=False,
            enabled=True,
            field_clock={},
        )
        db.add(row)
    elif "kind" in values and values["kind"] != row.kind:
        for fixed in ("commute_stop", "business_trip"):
            if fixed in (row.kind, values["kind"]):
                raise invalid(f"kind: a {fixed.replace('_', ' ')} rule can't change kind")

    applied = syncing.merge(db, row, values, change.updated_at)
    if applied:
        effects.rules_changed = True
    _check_shape(row)
    return PushResult.created(row) if created else PushResult.edited(row, applied)


def _check_shape(rule: SortingRule) -> None:
    if rule.kind == "route" and (rule.start_place_id is None or rule.end_place_id is None):
        raise invalid("startPlaceId: a route rule needs startPlaceId and endPlaceId")
    if rule.kind in ("place", "commute_stop") and rule.place_id is None:
        raise invalid("placeId: a place rule needs placeId")
    if rule.kind == "commute_stop":
        # "personal" is what older apps and older rules carry; sorting doesn't read it.
        if rule.tag not in ("commute", "personal"):
            raise invalid("tag: a commute stop is always Commute")
        if rule.source == "user" and (
            rule.start_place_id is not None or rule.end_place_id is not None
        ):
            raise invalid("placeId: a user commute stop names only the stop, not a leg")
    if (rule.start_minute is None) != (rule.end_minute is None):
        raise invalid("endTime: give both startTime and endTime, or neither")
    if rule.kind == "business_trip":
        if rule.starts_at is None:
            raise invalid("startsAt: a business trip needs startsAt")
        if rule.ends_at is not None and rule.ends_at <= rule.starts_at:
            raise invalid("endsAt: must be after startsAt")
        if rule.tag != "business":
            raise invalid("tag: a business trip is always Business")
        if any(p is not None for p in (rule.start_place_id, rule.end_place_id, rule.place_id)):
            raise invalid("placeId: a business trip names no places")
    elif any(v is not None for v in (rule.starts_at, rule.ends_at, rule.purpose)):
        raise invalid("startsAt: only a business trip has startsAt, endsAt and purpose")
