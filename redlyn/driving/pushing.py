"""Helpers for the driving types' apply_push functions, and the per-push context they report to.

An apply_push(db, user, change) function (core/syncing.py) validates one change, writes it with
merge() or touch(), and returns a PushResult. It raises ApiError to reject the change; the push
engine (trips/sync.py) turns that into a `rejected` result and rolls back just that change.

Work that should happen once per push, after every change is in (re-linking trips to a moved
place, sorting, learning from the user's answers), is reported to the PushContext instead of being
done inline. The engine runs it at the end, so a push that creates a place and then trips at that
place sorts them with the place already known.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError
from pydantic.alias_generators import to_camel
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..core import syncing
from ..core.errors import VALIDATION_CODES, ApiError
from ..core.ids import UuidStr
from ..core.timestamps import utcnow
from ..models import User

__all__ = ["UuidStr"]  # re-exported: the driving packages type their id fields with it


class FieldsModel(BaseModel):
    """Base for a record type's pushable fields: camelCase in, unknown and read-only keys ignored.

    Declare every field with a default of None. A field typed without `| None` then accepts
    "not sent" but rejects an explicit null, which is what "required, can't be cleared" means.
    """

    model_config = ConfigDict(
        alias_generator=to_camel,
        validate_by_name=False,
        validate_by_alias=True,
        extra="ignore",
        str_strip_whitespace=False,
        allow_inf_nan=False,
    )

    def sent(self) -> dict[str, Any]:
        """Only the fields the phone sent, by attribute name."""
        return {name: getattr(self, name) for name in self.model_fields_set}


def parse_fields[M: FieldsModel](model: type[M], fields: Mapping[str, Any]) -> M:
    try:
        return model.model_validate(dict(fields))
    except ValidationError as exc:
        first = exc.errors()[0] if exc.errors() else {}
        if first.get("type") in VALIDATION_CODES:  # e.g. invalid_email: its own code
            raise ApiError(422, first["type"], str(first.get("msg", ""))) from None
        raise invalid(describe(exc)) from None


def describe(exc: ValidationError) -> str:
    """The first problem as "field: message", like the app's other 422s."""
    errors = exc.errors()
    if not errors:
        return "Some fields aren't valid."
    first = errors[0]
    where = ".".join(str(part) for part in first.get("loc", ()))
    message = str(first.get("msg", "is not valid")).removeprefix("Value error, ")
    return f"{where}: {message}" if where else message


def invalid(message: str) -> ApiError:
    return ApiError(422, "invalid_request", message)


def not_found(message: str = "That record doesn't exist.") -> ApiError:
    return ApiError(404, "not_found", message)


def require_owned(
    db: Session, model: type[Any], user_id: str, record_id: str | None, field_name: str
) -> None:
    """Reject a reference to a row that isn't this user's (or doesn't exist).

    Foreign keys are only checked at commit, and would let one user point at another's row, so
    every id a phone sends is checked here. A tombstoned row still counts: a trip made offline in
    a car deleted on another device keeps its car.
    """
    if record_id is None:
        return
    found = db.scalar(select(model.id).where(model.id == record_id, model.user_id == user_id))
    if found is None:
        raise invalid(f"{field_name}: there's no such record in your account.")


def get_own(db: Session, model: type[Any], user_id: str, record_id: str) -> Any:
    """The user's live row with this id, or None if the id is new. Another user's row or a
    tombstone is a 404 (the push engine checks this too; this keeps each type safe on its own)."""
    row = db.get(model, record_id)
    if row is None:
        return None
    if row.user_id != user_id or getattr(row, "deleted_at", None) is not None:
        raise not_found()
    return row


def begin_write(db: Session, user_id: str) -> None:
    """Start the write transaction now, before reading what's about to be changed.

    SQLite allows one writer at a time, and the driver only opens a transaction at the first
    write, so reads before it can go stale. A no-op write to the user's row takes the lock first;
    everything read after it is current until commit.
    """
    db.execute(update(User).where(User.id == user_id).values(sync_seq=User.sync_seq))


def soft_delete(db: Session, row: Any) -> None:
    """Tombstone a row (deletes win, whatever their time)."""
    if row.deleted_at is None:
        row.deleted_at = utcnow()
        syncing.touch(db, row, ["deleted_at"])


# --- What a push asks to be done once, at the end ---------------------------------------------


@dataclass
class PushEffects:
    """Follow-up work collected while changes are applied."""

    # trip id -> True when the trip's sort inputs changed (its machine tag is reset first)
    trips_to_sort: dict[str, bool] = field(default_factory=dict)
    # trips new in this push, or whose places, times or car the push changed: their first sort,
    # which spot history and the quiet default may decide (an old drive sorted again never is)
    fresh_trips: set[str] = field(default_factory=set)
    # set by sorting.after_push: the fresh trips that wait for AI before the default
    quiet_after_ai: list[str] = field(default_factory=list)
    # trip id -> (tag, tag_source) before a user tag was applied, for learning
    user_tagged: dict[str, tuple[str | None, str | None]] = field(default_factory=dict)
    # places created, moved or deleted: their trips get re-linked and re-sorted
    places_changed: set[str] = field(default_factory=set)
    # Only the name or address: imported drives match those; a live drive's places stay.
    places_renamed: set[str] = field(default_factory=set)
    # drives deleted: their entries in undo records are emptied in one go
    trips_deleted: set[str] = field(default_factory=set)
    # work hours, rules or the confidence bar changed: recent trips get re-sorted
    rules_changed: bool = False
    # the daily email's address changed to one that needs its confirmation link
    email_to_confirm: bool = False

    def absorb(self, other: PushEffects) -> None:
        for trip_id, reset in other.trips_to_sort.items():
            self.trips_to_sort[trip_id] = self.trips_to_sort.get(trip_id, False) or reset
        self.fresh_trips |= other.fresh_trips
        for trip_id, before in other.user_tagged.items():
            self.user_tagged.setdefault(trip_id, before)
        self.places_changed |= other.places_changed
        self.places_renamed |= other.places_renamed
        self.trips_deleted |= other.trips_deleted
        self.rules_changed = self.rules_changed or other.rules_changed
        self.email_to_confirm = self.email_to_confirm or other.email_to_confirm


@dataclass
class PushContext:
    """The follow-up work of one push. (The device is on each PushChange: change.device_id.)"""

    received_at: datetime = field(default_factory=utcnow)
    effects: PushEffects = field(default_factory=PushEffects)
    # Effects of the change being applied right now; kept only if the change succeeds.
    pending: PushEffects = field(default_factory=PushEffects)

    def keep_pending(self) -> None:
        self.effects.absorb(self.pending)
        self.pending = PushEffects()

    def drop_pending(self) -> None:
        self.pending = PushEffects()


_current: ContextVar[PushContext | None] = ContextVar("redlyn_push", default=None)


@contextmanager
def push_context() -> Iterator[PushContext]:
    ctx = PushContext()
    token = _current.set(ctx)
    try:
        yield ctx
    finally:
        _current.reset(token)


def current() -> PushContext:
    """The push being applied. Outside a push (a direct call in a test), a throwaway context."""
    ctx = _current.get()
    return ctx if ctx is not None else PushContext()


def effects() -> PushEffects:
    return current().pending
