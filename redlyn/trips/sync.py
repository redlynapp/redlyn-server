"""The sync protocol: POST /api/sync/push and GET /api/sync/pull (docs/API.md, section 3).

Push applies each change in its own savepoint, so a rejected change leaves no trace and doesn't
stop the others, then stores the GPS points, then runs what the changes asked for once (re-link
trips to moved places, learn from the user's answers, sort). The records in the results are read
at the very end, so they include the sorting.

Pull walks every registered record type in change-number order. The cursor is the last record
handed out (change number, type, id), so records that share a number (rows made before they were
ever changed) still page cleanly.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from pydantic import Field, ValidationError
from sqlalchemy import and_, or_, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..core import syncing
from ..core.deps import Auth
from ..core.errors import ApiError
from ..core.schema import ApiModel, UtcTimestamp
from ..core.syncing import PushChange, PushResult, SyncType
from ..driving import pushing
from ..driving.paging import decode_cursor, encode_cursor
from ..driving.pushing import UuidStr, begin_write, describe
from ..driving.scrub import forget_trips_undo
from ..models import User
from .points import MAX_POINTS_PER_PUSH, PointsResult, add_points, remeasure_split_parts

log = logging.getLogger("redlyn.sync")

MAX_CHANGES = 500
MAX_PUSH_BYTES = 5 * 1024 * 1024
PULL_DEFAULT = 500
PULL_MAX = 1000


# --- Push -------------------------------------------------------------------------------------


class PushBody(ApiModel):
    changes: list[Any] = Field(default_factory=list, max_length=MAX_CHANGES)
    points: list[Any] = Field(default_factory=list, max_length=MAX_POINTS_PER_PUSH)


class ChangeEnvelope(ApiModel):
    type: str = Field(min_length=1, max_length=40)
    id: UuidStr
    updated_at: UtcTimestamp
    deleted: bool = False
    fields: dict[str, Any] = Field(default_factory=dict)


@dataclass
class _Result:
    """One change's wire result. The record is read when the response is built, after every
    change, the points and the follow-ups (sorting, linking) are in."""

    type: str | None
    id: str | None
    status: str
    applied: list[str] | None = None
    error: dict[str, str] | None = None
    sync_type: SyncType | None = None
    key: Any = None  # the row's primary key (the change's id)

    def to_json(self, db: Session) -> dict[str, Any]:
        body: dict[str, Any] = {"type": self.type, "id": self.id, "status": self.status}
        if self.applied is not None:
            body["applied"] = self.applied
        if self.error is not None:
            body["error"] = self.error
        if self.status not in ("deleted", "rejected") and self.sync_type is not None:
            row = db.get(self.sync_type.model, self.key)
            if row is not None:
                body["record"] = self.sync_type.to_json(row)
        return body


@dataclass
class PushOutcome:
    body: dict[str, Any]
    ai_trip_ids: list[str] = field(default_factory=list)
    # new drives AI will look at first; the default (settle_quietly) comes after it
    quiet_after_ai: list[str] = field(default_factory=list)
    email_to_confirm: bool = False  # send the daily email's confirmation link


def push(db: Session, auth: Auth, body: PushBody) -> PushOutcome:
    """Apply one push. Commits."""
    try:
        return _push(db, auth, body, strict=False)
    except IntegrityError:
        # A reference only checked at commit (a deferred foreign key) failed somewhere. Do the
        # push again, checking each change on its own, so only the bad ones are rejected.
        db.rollback()
        log.warning("Push hit a deferred constraint; retrying change by change")
        return _push(db, auth, body, strict=True)


def _push(db: Session, auth: Auth, body: PushBody, *, strict: bool) -> PushOutcome:
    user = auth.user
    begin_write(db, user.id)
    types = syncing.registered()
    results: list[_Result] = []
    with pushing.push_context() as ctx:
        for raw in body.changes:
            results.append(_apply_change(db, user, auth.device.id, raw, types, ctx, strict=strict))
        points = add_points(db, user.id, body.points)
        remeasure_split_parts(db, user.id, points.trip_ids)
        forget_trips_undo(db, user.id, ctx.effects.trips_deleted)
        ai_trip_ids = _after_push(db, user, ctx.effects, points)
        db.flush()
        payload = {
            "results": [r.to_json(db) for r in results],
            "points": points.to_json(),
        }
        email_to_confirm = ctx.effects.email_to_confirm
        quiet_after_ai = list(ctx.effects.quiet_after_ai)
    db.commit()
    return PushOutcome(
        body=payload,
        ai_trip_ids=ai_trip_ids,
        quiet_after_ai=quiet_after_ai,
        email_to_confirm=email_to_confirm,
    )


def _after_push(db: Session, user, effects: pushing.PushEffects, points: PointsResult) -> list[str]:
    # Sorting imports trips, so it's imported here, at call time, to keep imports one-way.
    from ..sorting import service as sorting

    return sorting.after_push(db, user, effects, points.trip_ids)


def _apply_change(
    db: Session,
    user,
    device_id: str,
    raw: Any,
    types: Mapping[str, SyncType],
    ctx: pushing.PushContext,
    *,
    strict: bool,
) -> _Result:
    raw_type = raw.get("type") if isinstance(raw, dict) else None
    raw_id = raw.get("id") if isinstance(raw, dict) else None
    echo_type = raw_type if isinstance(raw_type, str) else None
    echo_id = raw_id if isinstance(raw_id, str) else None
    try:
        envelope = ChangeEnvelope.model_validate(raw)
    except ValidationError as exc:
        return _rejected(echo_type, echo_id, "invalid_request", describe(exc))

    sync_type = types.get(envelope.type)
    if sync_type is None:
        return _rejected(envelope.type, envelope.id, "invalid_request", "type: unknown type.")
    if sync_type.apply_push is None:
        return _rejected(
            envelope.type,
            envelope.id,
            "invalid_request",
            f"type: {envelope.type} records can't be changed from the app.",
        )

    model = sync_type.model
    existing = db.get(model, envelope.id)
    if existing is not None and existing.user_id != user.id:
        return _rejected(envelope.type, envelope.id, "not_found", "That record doesn't exist.")
    if existing is not None and getattr(existing, "deleted_at", None) is not None:
        if envelope.deleted:
            return _Result(envelope.type, envelope.id, "deleted")
        return _rejected(envelope.type, envelope.id, "not_found", "That record was deleted.")

    change = PushChange(
        type=envelope.type,
        id=envelope.id,
        updated_at=envelope.updated_at,
        deleted=envelope.deleted,
        fields=envelope.fields,
        device_id=device_id,
    )
    savepoint = db.begin_nested()
    try:
        outcome = sync_type.apply_push(db, user, change)
        if not isinstance(outcome, PushResult):
            raise TypeError(f"{envelope.type} apply_push returned {type(outcome).__name__}")
        db.flush()
        if strict:
            _check_references(db, model)
        savepoint.commit()
    except ApiError as error:
        savepoint.rollback()
        ctx.drop_pending()
        return _rejected(envelope.type, envelope.id, error.code, error.message)
    except Exception:
        savepoint.rollback()
        ctx.drop_pending()
        log.exception("Push change failed (type %s)", envelope.type)
        return _rejected(
            envelope.type, envelope.id, "server_error", "Something went wrong on the server."
        )
    ctx.keep_pending()

    if outcome.status == "deleted":
        return _Result(envelope.type, envelope.id, "deleted")
    applied = sync_type.applied_wire_names(outcome.applied) if outcome.status == "applied" else None
    return _Result(
        envelope.type,
        envelope.id,
        outcome.status,
        applied=applied,
        sync_type=sync_type,
        key=_identity(outcome.row, envelope.id),
    )


def _identity(row: Any, fallback: str) -> Any:
    """The primary key of the row a handler saved, to read it again when the response is built."""
    if row is None:
        return fallback
    state = sa_inspect(row)
    return state.identity if state.identity is not None else fallback


def _rejected(type_: str | None, id_: str | None, code: str, message: str) -> _Result:
    return _Result(type_, id_, "rejected", error={"error": code, "message": message})


def _check_references(db: Session, model: type[Any]) -> None:
    """Find a broken reference in this table now rather than at commit (slow; retry path only)."""
    table = model.__tablename__
    if db.connection().exec_driver_sql(f'PRAGMA foreign_key_check("{table}")').first():
        raise ApiError(
            422, "invalid_request", "A field points at a record that isn't in your account."
        )


# --- Pull -------------------------------------------------------------------------------------


def pull(db: Session, user_id: str, cursor: str | None, limit: int) -> dict[str, Any]:
    after = decode_cursor(cursor, size=3) if cursor else None
    if after is not None and not (
        type(after[0]) is int
        and -1 <= after[0] <= 2**63 - 1
        and isinstance(after[1], str)
        and isinstance(after[2], str)
    ):
        raise ApiError(422, "invalid_request", "cursor: That cursor isn't valid.")

    # Every type is read with its own SELECT, and the driver gives each one the latest commit, so
    # a write landing between two of them could hand out a change number below the cursor in a
    # type already read. Reading only changes up to the user's last committed change number
    # makes the page one consistent cut: anything newer waits for the next pull. (SQLite has
    # one writer, so every number up to the committed counter belongs to a committed write.)
    upto = db.scalar(select(User.sync_seq).where(User.id == user_id)) or 0
    # A cursor past the newest change number can only come from before a restore (the
    # database went back to an older backup). Start over from the beginning and say so: the
    # phone then pushes again whatever it has that this copy doesn't.
    reset = after is not None and after[0] > upto
    if reset:
        after = None

    found: list[tuple[int, str, str, SyncType, Any]] = []
    for name, sync_type in sorted(syncing.registered().items()):
        model = sync_type.model
        key = _key_column(model)
        stmt = select(model).where(model.user_id == user_id, model.sync_seq <= upto)
        if after is not None:
            seq, after_type, after_id = after
            if name < after_type:
                stmt = stmt.where(model.sync_seq > seq)
            elif name == after_type:
                stmt = stmt.where(
                    or_(model.sync_seq > seq, and_(model.sync_seq == seq, key > after_id))
                )
            else:
                stmt = stmt.where(model.sync_seq >= seq)
        stmt = stmt.order_by(model.sync_seq, key).limit(limit + 1)
        for row in db.scalars(stmt):
            found.append((row.sync_seq, name, _key(row), sync_type, row))

    found.sort(key=lambda item: item[:3])
    page = found[:limit]
    changes = []
    for _seq, name, row_id, sync_type, row in page:
        if getattr(row, "deleted_at", None) is not None:
            changes.append({"type": name, "id": row_id, "deleted": True})
        else:
            changes.append(
                {"type": name, "id": row_id, "deleted": False, "record": sync_type.to_json(row)}
            )
    if page:
        last = page[-1]
        next_cursor = encode_cursor([last[0], last[1], last[2]])
    else:
        next_cursor = encode_cursor([-1, "", ""]) if reset or not cursor else cursor
    body: dict[str, Any] = {
        "changes": changes,
        "cursor": next_cursor,
        "hasMore": len(found) > limit,
    }
    if reset:
        body["reset"] = True
    return body


def _key_column(model: type[Any]) -> Any:
    return model.id if hasattr(model, "id") else model.user_id


def _key(row: Any) -> str:
    return row.id if hasattr(row, "id") else row.user_id
