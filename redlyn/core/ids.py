"""Record ids: UUIDs in any letter case on the way in, canonical lowercase everywhere else.

The phone makes the ids (Swift's UUID().uuidString is uppercase); the server stores, compares
and sends one spelling, the lowercase hyphenated form. Every place an id comes in goes through
here:
- JSON fields and form fields: type them `UuidStr` (or call canonical_uuid);
- path segments and query values: CanonicalIdsMiddleware lowercases anything shaped like a UUID
  before routing, so every route (and every future one) gets the stored spelling.
"""

from __future__ import annotations

import re
import uuid
from typing import Annotated, Any

from pydantic import AfterValidator


def canonical_uuid(value: str) -> str:
    """The lowercase hyphenated form of a UUID in any case. Raises ValueError for anything else."""
    if not isinstance(value, str):
        raise ValueError("must be a UUID")
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise ValueError("must be a UUID") from None


def is_uuid(value: Any) -> bool:
    try:
        canonical_uuid(value)
    except ValueError:
        return False
    return True


def _check_uuid(value: str) -> str:
    return canonical_uuid(value)


UuidStr = Annotated[str, AfterValidator(_check_uuid)]
"""A UUID string in any case, validated and stored in its lowercase canonical form."""


def lower_if_uuid(value: str) -> str:
    """The canonical form if it's a UUID; anything else is left for the caller's own check
    (a reference that isn't a UUID simply points at nothing)."""
    try:
        return canonical_uuid(value)
    except ValueError:
        return value


IdRef = Annotated[str, AfterValidator(lower_if_uuid)]
"""A reference to another record (carId, receiptDocumentId...): canonical if it's a UUID."""


_HEX = "[0-9A-Fa-f]"
_SHAPE = f"{_HEX}{{8}}-{_HEX}{{4}}-{_HEX}{{4}}-{_HEX}{{4}}-{_HEX}{{12}}"
# A whole path segment, or a whole query value, that is a UUID. Nothing else is touched.
_PATH_ID = re.compile(f"(?<=/){_SHAPE}(?=/|$)")
_QUERY_ID = re.compile(f"(?<==){_SHAPE}(?=&|$)")


def _lower(pattern: re.Pattern[str], text: str) -> str:
    return pattern.sub(lambda match: match.group(0).lower(), text)


class CanonicalIdsMiddleware:
    """Lowercase UUID path segments and query values of /api requests before routing.

    Only whole segments and whole values shaped exactly like a UUID change, and only under /api
    (the OAuth and MCP endpoints carry other people's opaque strings, like `state`). A plain ASGI
    middleware: bodies and streaming responses are untouched.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if (
            scope["type"] == "http"
            and scope.get("path", "").startswith("/api/")
            and scope.get("path") != "/api/tesla/callback"
        ):
            scope = _rewrite(scope)
        await self.app(scope, receive, send)


def _rewrite(scope: dict[str, Any]) -> dict[str, Any]:
    path: str = scope["path"]
    query: bytes = scope.get("query_string", b"")
    new_path = _lower(_PATH_ID, path)
    new_query = _lower(_QUERY_ID, query.decode("latin-1")).encode("latin-1")
    if new_path == path and new_query == query:
        return scope
    scope = dict(scope)
    scope["path"] = new_path
    raw_path = scope.get("raw_path")
    if raw_path:
        scope["raw_path"] = _lower(_PATH_ID, raw_path.decode("latin-1")).encode("latin-1")
    scope["query_string"] = new_query
    return scope
