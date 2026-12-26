"""A cap on request body size, checked before any route reads the body.

FastAPI reads a JSON body into memory before it runs the route's dependencies (the sign-in check,
the rate limiter), so without a cap anyone could make the server hold an endless body. This
plain ASGI middleware refuses a body over its route's limit with `413 too_large`:
- a Content-Length over the limit is refused before a single byte is read;
- a body without one (chunked) is counted as it arrives and stopped at the limit.

Most routes take small JSON (64 KB is plenty); the few that take more name their own limit.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from starlette.exceptions import HTTPException

from .errors import error_response

DEFAULT_LIMIT = 64 * 1024
TOO_LARGE_MESSAGE = "That request is too large."


class BodyTooLarge(HTTPException):
    """Raised from `receive` when a streamed body passes its limit (the error handlers turn any
    413 into the contract's too_large body)."""

    def __init__(self) -> None:
        super().__init__(status_code=413, detail=TOO_LARGE_MESSAGE)


class BodyLimitMiddleware:
    """Refuse request bodies over a per-path limit.

    `limits` maps an exact path ("/api/sync/push") or a prefix ending in "/*" ("/mcp/*", which
    also covers "/mcp" itself) to its limit in bytes; everything else gets `default`.
    """

    def __init__(
        self, app: Any, *, limits: Mapping[str, int] | None = None, default: int = DEFAULT_LIMIT
    ) -> None:
        self.app = app
        self.default = default
        self.exact: dict[str, int] = {}
        self.prefixes: list[tuple[str, int]] = []
        for path, limit in (limits or {}).items():
            if path.endswith("/*"):
                self.prefixes.append((path[:-2], limit))
            else:
                self.exact[path.rstrip("/") or "/"] = limit

    def limit_for(self, path: str) -> int:
        trimmed = path.rstrip("/") or "/"
        if trimmed in self.exact:
            return self.exact[trimmed]
        for prefix, limit in self.prefixes:
            if trimmed == prefix or trimmed.startswith(prefix + "/"):
                return limit
        return self.default

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = self.limit_for(scope.get("path", ""))
        try:
            declared = _content_length(scope)
        except ValueError:
            response = error_response(400, "bad_request", "Content-Length must be a byte count.")
            await response(scope, receive, send)
            return
        if declared is not None and declared > limit:
            await _refuse(scope, receive, send)
            return

        seen = 0

        async def limited_receive() -> dict[str, Any]:
            nonlocal seen
            message = await receive()
            if message.get("type") == "http.request":
                seen += len(message.get("body", b""))
                if seen > limit:
                    raise BodyTooLarge()
            return message

        await self.app(scope, limited_receive, send)


def _content_length(scope: dict[str, Any]) -> int | None:
    for name, value in scope.get("headers", ()):
        if name == b"content-length":
            text = value.decode("latin-1").strip()
            if not text.isascii() or not text.isdigit():
                raise ValueError("Invalid Content-Length")
            # Twenty significant digits already exceed every body limit. Avoid Python's
            # integer-string digit cap for huge headers, including ones padded with zeros.
            return int((text.lstrip("0") or "0")[:20])
    return None


async def _refuse(scope: dict[str, Any], receive: Any, send: Any) -> None:
    response = error_response(413, "too_large", TOO_LARGE_MESSAGE, {"Connection": "close"})
    await response(scope, receive, send)
