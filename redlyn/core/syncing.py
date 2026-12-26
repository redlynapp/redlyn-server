"""Shared rules for the sync protocol (docs/API.md, "Sync").

Every write to a synced row, from the phone or from the server itself (sorting, jobs, assistants),
goes through merge() or touch(), so that:
- the row gets a new change number (pull returns rows above the phone's cursor), and
- each field remembers when it last changed (last-writer-wins per field).

Feature packages describe their synced types with SyncType and register() them; the sync
routes look them up by wire name ("trip", "car", ...).

**The push handler contract.** A type's `apply_push(db, user, change) -> PushResult`:
- gets one validated envelope (`PushChange`): the canonical lowercase id, the phone's edit
  time, the fields as sent (camelCase), and the id of the device that pushed it;
- checks and writes the change with merge()/touch(), raising ApiError to reject it (the push
  route reports `status: "rejected"` and rolls back just that change);
- returns what it did: `PushResult.created(row)`, `PushResult.edited(row, applied)` (applied =
  the model attributes merge() saved; "unchanged" when there are none) or `PushResult.deleted()`.
The push route turns that into the wire result: wire field names (camelCase, or the type's
`wire_names`), sorted, and the record read at the very end of the push so it includes anything
the server did afterwards (sorting, linking).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from pydantic.alias_generators import to_camel
from sqlalchemy import update
from sqlalchemy.orm import Session

from ..models import User
from .timestamps import format_utc, parse_utc, to_utc, utcnow

# A trip's tag and its explanation change together, as one unit.
TAG_FIELDS = ("tag", "tag_source", "tag_reason", "confidence")
USER = "user"

PushStatus = Literal["created", "applied", "unchanged", "deleted"]


@dataclass(frozen=True)
class PushChange:
    """One change from POST /api/sync/push, before the entity's own validation."""

    type: str
    id: str  # canonical lowercase UUID
    updated_at: datetime
    deleted: bool = False
    fields: dict[str, Any] = field(default_factory=dict)  # camelCase, as sent
    device_id: str | None = None  # the device that pushed it; None for server-side calls


@dataclass(frozen=True)
class PushResult:
    """What a type's apply_push did with one change. See the module docstring."""

    status: PushStatus
    row: Any = None  # the row as saved; None only for "deleted"
    applied: tuple[str, ...] = ()  # model attributes saved (for "applied")

    @classmethod
    def created(cls, row: Any) -> PushResult:
        return cls("created", row)

    @classmethod
    def edited(cls, row: Any, applied: Iterable[str]) -> PushResult:
        names = tuple(dict.fromkeys(applied))
        return cls("applied" if names else "unchanged", row, names)

    @classmethod
    def deleted(cls) -> PushResult:
        return cls("deleted")


ApplyPush = Callable[[Session, User, PushChange], PushResult]


@dataclass(frozen=True)
class SyncType:
    name: str  # wire name, e.g. "trip"
    model: type[Any]
    to_json: Callable[[Any], dict[str, Any]]
    # None means pull-only (the phone can't push this type).
    apply_push: ApplyPush | None = None
    # Model attributes whose wire name isn't just their camelCase (weekday_mask -> weekdays).
    wire_names: Mapping[str, str] = field(default_factory=dict)

    def wire(self, attribute: str) -> str:
        return self.wire_names.get(attribute) or to_camel(attribute)

    def applied_wire_names(self, applied: Iterable[str]) -> list[str]:
        """A push result's `applied` list: wire names, sorted, without bookkeeping columns."""
        return sorted({self.wire(name) for name in applied if name not in _BOOKKEEPING})


_BOOKKEEPING = frozenset({"id", "user_id", "deleted_at", "field_clock", "sync_seq"})


_registry: dict[str, SyncType] = {}


def register(sync_type: SyncType) -> None:
    if sync_type.name in _registry:
        raise ValueError(f"sync type {sync_type.name!r} is already registered")
    _registry[sync_type.name] = sync_type


def registered() -> Mapping[str, SyncType]:
    return dict(_registry)


def next_change_number(db: Session, user_id: str) -> int:
    """Hand out the user's next change number. Pull cursors are built from these."""
    stmt = (
        update(User)
        .where(User.id == user_id)
        .values(sync_seq=User.sync_seq + 1)
        .returning(User.sync_seq)
    )
    return db.execute(stmt).scalar_one()


def touch(db: Session, row: Any, changed: Iterable[str], at: datetime | None = None) -> None:
    """Mark fields of row as changed at `at` (default now) and give the row a new change number.

    Use this for server-side writes that should simply win, and for deletes (pass "deleted_at").
    """
    stamp = format_utc(at or utcnow())
    clock = dict(row.field_clock or {})
    for name in changed:
        clock[name] = stamp
    row.field_clock = clock
    row.sync_seq = next_change_number(db, row.user_id)


def merge(db: Session, row: Any, values: Mapping[str, Any], changed_at: datetime) -> list[str]:
    """Apply values (model attribute name -> value) that are at least as new as what's stored.

    Last writer wins per field, by changed_at. One exception: a tag the user set always beats a
    tag from a rule or the AI, whatever the timestamps; a user's tag only loses to a newer user tag.
    A changed_at later than the server's clock counts as now, so a phone with a fast clock
    can't win every future edit. Returns the names of the fields that were applied.
    """
    changed_at = min(to_utc(changed_at), utcnow())
    clock = row.field_clock or {}
    pending = dict(values)
    applied: list[str] = []

    if hasattr(row, "tag_source") and any(name in pending for name in TAG_FIELDS):
        tag_values = {name: pending.pop(name, None) for name in TAG_FIELDS}
        if _tag_wins(row, tag_values["tag_source"], clock, changed_at):
            for name, value in tag_values.items():
                setattr(row, name, value)
            applied.extend(TAG_FIELDS)
            if hasattr(row, "status"):
                row.status = "sorted" if row.tag else "needs_answer"

    for name, value in pending.items():
        if _is_newer_or_same(clock.get(name), changed_at):
            setattr(row, name, value)
            applied.append(name)

    if applied:
        touch(db, row, applied, changed_at)
    return applied


def _tag_wins(
    row: Any, incoming_source: str | None, clock: Mapping[str, str], at: datetime
) -> bool:
    stored_is_user = row.tag_source == USER
    incoming_is_user = incoming_source == USER
    if stored_is_user != incoming_is_user:
        return incoming_is_user
    return _is_newer_or_same(clock.get("tag"), at)


def _is_newer_or_same(stored_stamp: str | None, at: datetime) -> bool:
    return stored_stamp is None or at >= parse_utc(stored_stamp)
