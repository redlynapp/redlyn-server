"""Opaque cursors for list routes (docs/API.md, "Lists and pagination").

A cursor is the sort key of the last item on a page, as base64url JSON. The app never builds or
parses one; a cursor that doesn't decode is a 422 naming the `cursor` field.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import Query
from sqlalchemy import Select, and_, or_
from sqlalchemy.orm import Session

from ..core.errors import ApiError
from ..core.timestamps import format_utc, parse_utc

DEFAULT_LIMIT = 50
MAX_LIMIT = 200

LimitQuery = Annotated[int, Query(ge=1, le=MAX_LIMIT)]
CursorQuery = Annotated[str | None, Query(max_length=500)]


def encode_cursor(key: list[Any]) -> str:
    raw = json.dumps(key, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def decode_cursor(cursor: str, *, size: int) -> list[Any]:
    """The key list a cursor holds, checked to have `size` parts."""
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        key = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except (ValueError, binascii.Error, UnicodeError):
        raise bad_cursor() from None
    if not isinstance(key, list) or len(key) != size:
        raise bad_cursor()
    return key


def bad_cursor() -> ApiError:
    return ApiError(422, "invalid_request", "cursor: That cursor isn't valid. Start from the top.")


def page_by_created(
    db: Session,
    model: type[Any],
    stmt: Select,
    to_json: Callable[[Any], dict[str, Any]],
    limit: int,
    cursor: str | None,
) -> dict[str, Any]:
    """One page of `stmt`, oldest first by (createdAt, id): {"items": [...], "nextCursor": ...}."""
    if cursor is not None:
        created_text, last_id = decode_cursor(cursor, size=2)
        if not isinstance(created_text, str) or not isinstance(last_id, str):
            raise bad_cursor()
        try:
            created = parse_utc(created_text)
        except ValueError:
            raise bad_cursor() from None
        stmt = stmt.where(
            or_(
                model.created_at > created,
                and_(model.created_at == created, model.id > last_id),
            )
        )
    rows = list(db.scalars(stmt.order_by(model.created_at, model.id).limit(limit + 1)))
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        last = rows[-1]
        next_cursor = encode_cursor([format_utc(last.created_at), last.id])
    return {"items": [to_json(row) for row in rows], "nextCursor": next_cursor}
