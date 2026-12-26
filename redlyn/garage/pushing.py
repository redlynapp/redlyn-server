"""Applying one sync-push change (docs/API.md, "Sync") to a garage, document or fuel record.

Each record type describes itself with a PushSpec; `apply_push(spec, db, user, change)` does the
rest the same way for every type:

- the id must be a UUID; someone else's id is never edited, and a create can't take it over;
- `deleted: true` tombstones the row (idempotent) and runs the type's on_delete hook;
- a deleted row can't be edited (`not_found`);
- the fields are validated by the type's pydantic model (unknown and read-only keys are ignored);
- values go through core.syncing.merge (last writer wins per field, future clocks count as now);
- the merged row is checked, then the type's after_write hook runs (server-side follow-ups).

It returns a core.syncing.PushResult like every other record type (created, edited with the
attributes merge() saved, or deleted); a rejected change raises ApiError. The push route
(trips/sync.py) runs each change in its own savepoint, so a rejected one leaves no trace, and
builds the wire result from the PushResult.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ValidationError
from pydantic.alias_generators import to_camel
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..core.errors import ApiError
from ..core.syncing import PushChange, PushResult, SyncType, merge, touch
from ..core.timestamps import utcnow
from ..models import User
from .common import invalid, is_uuid


@dataclass
class PushContext:
    """What a type's hooks get: the change, its validated fields, and the row (None = create)."""

    db: Session
    user: User
    change: PushChange
    sent: BaseModel
    keys: set[str]  # python names of the fields the phone sent (a sent null is included)
    row: Any | None

    def has(self, name: str) -> bool:
        return name in self.keys

    def get(self, name: str) -> Any:
        return getattr(self.sent, name)


@dataclass(frozen=True)
class PushSpec:
    name: str  # wire type, e.g. "car"
    model: type[Any]
    fields: type[BaseModel]  # what the phone may send; every field optional
    to_json: Callable[[Any], dict[str, Any]]
    convert: Callable[[PushContext], dict[str, Any]]  # sent fields -> model attribute values
    required: tuple[str, ...] = ()  # python names required to create (and never null)
    defaults: Callable[[], dict[str, Any]] = dict  # model values for a brand-new row
    allow_create: bool = True
    create_hint: str = "That record doesn't exist."
    check: Callable[[Session, Any], None] | None = None  # the merged row; raise ApiError
    after_write: Callable[[PushContext, Any, set[str], bool], None] | None = None
    on_delete: Callable[[Session, Any], None] | None = None
    wire_names: Mapping[str, str] = field(default_factory=dict)  # attribute -> wire name

    def wire(self, attribute: str) -> str:
        return self.wire_names.get(attribute) or to_camel(attribute)


def sync_type(spec: PushSpec) -> SyncType:
    """The registry entry for a PushSpec."""
    return SyncType(
        spec.name,
        spec.model,
        spec.to_json,
        lambda db, user, change: apply_push(spec, db, user, change),
        wire_names=dict(spec.wire_names),
    )


def apply_push(spec: PushSpec, db: Session, user: User, change: PushChange) -> PushResult:
    if not is_uuid(change.id):
        raise ApiError(422, "invalid_request", "id: must be a UUID.")
    row = db.get(spec.model, change.id)
    if row is not None and row.user_id != user.id:
        if change.deleted:
            raise _not_found()
        # Phones make random UUIDs, so this only happens on purpose. Never take the row over.
        raise ApiError(409, "conflict", "That id is already in use. Make a new one.")

    if change.deleted:
        if row is None:
            raise _not_found()
        if row.deleted_at is None:
            row.deleted_at = utcnow()
            touch(db, row, ["deleted_at"])
            if spec.on_delete is not None:
                spec.on_delete(db, row)
            db.flush()
        return PushResult.deleted()

    if row is not None and row.deleted_at is not None:
        raise ApiError(404, "not_found", "That was deleted. A deleted record can't be edited.")

    try:
        sent = spec.fields.model_validate(change.fields or {})
    except ValidationError as exc:
        raise invalid(exc) from None
    keys = set(sent.model_fields_set)
    for name in spec.required:
        if row is None and name not in keys:
            raise ApiError(422, "invalid_request", f"{spec.wire(name)}: Field required")
        if name in keys and getattr(sent, name) is None:
            raise ApiError(422, "invalid_request", f"{spec.wire(name)}: can't be empty.")

    created = row is None
    if created and not spec.allow_create:
        raise ApiError(404, "not_found", spec.create_hint)

    ctx = PushContext(db=db, user=user, change=change, sent=sent, keys=keys, row=row)
    values = spec.convert(ctx)
    if created:
        row = spec.model(id=change.id, user_id=user.id, **spec.defaults())
        db.add(row)
        ctx.row = row
    applied = merge(db, row, values, change.updated_at)
    if created and not applied:
        touch(db, row, ["id"], change.updated_at)
    if spec.check is not None:
        spec.check(db, row)
    _flush(db)
    if spec.after_write is not None:
        spec.after_write(ctx, row, set(applied), created)
        _flush(db)

    if created:
        return PushResult.created(row)
    return PushResult.edited(row, applied)


def _flush(db: Session) -> None:
    try:
        db.flush()
    except IntegrityError:
        raise ApiError(409, "conflict", "That clashes with something already saved.") from None


def _not_found() -> ApiError:
    return ApiError(404, "not_found", "That record doesn't exist.")


def blank_to_none(value: str | None) -> str | None:
    """Optional text: surrounding spaces go, and an empty string means "not set"."""
    if value is None:
        return None
    value = value.strip()
    return value or None
