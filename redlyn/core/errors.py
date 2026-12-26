"""Every error leaves the server as {"error": "<snake_code>", "message": "<plain English>"}."""

from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

log = logging.getLogger("redlyn")

_DEFAULT_CODES = {
    400: ("bad_request", "The request couldn't be read."),
    401: ("unauthorized", "Sign in to continue."),
    403: ("forbidden", "You don't have access to that."),
    404: ("not_found", "That doesn't exist."),
    405: ("method_not_allowed", "That method isn't allowed here."),
    409: ("conflict", "That conflicts with something already saved."),
    413: ("too_large", "That request is too large."),
    415: ("unsupported_media_type", "That file type isn't supported."),
    422: ("invalid_request", "Some fields aren't valid."),
    429: ("rate_limited", "Too many requests. Try again shortly."),
    500: ("server_error", "Something went wrong on the server."),
    503: ("unavailable", "The server can't do that right now."),
}


# Validation errors that carry their own code instead of invalid_request. Raise them from a
# pydantic validator as PydanticCustomError("<code>", "<message safe to show>").
VALIDATION_CODES = frozenset({"weak_password", "invalid_email"})


class ApiError(Exception):
    """Raise this from any route to send a contract-shaped error."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers


def error_response(
    status: int, code: str, message: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    return JSONResponse({"error": code, "message": message}, status_code=status, headers=headers)


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(_request: Request, exc: ApiError) -> JSONResponse:
        return error_response(exc.status, exc.code, exc.message, exc.headers)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code, message = _DEFAULT_CODES.get(exc.status_code, ("error", "The request failed."))
        return error_response(exc.status_code, code, message, getattr(exc, "headers", None))

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = exc.errors()
        if errors and errors[0].get("type") in VALIDATION_CODES:
            return error_response(422, errors[0]["type"], str(errors[0].get("msg", "")))
        return error_response(422, "invalid_request", _describe_validation(exc))

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
        log.exception("Unhandled error on %s %s", request.method, request.url.path)
        code, message = _DEFAULT_CODES[500]
        return error_response(500, code, message)


def _describe_validation(exc: RequestValidationError) -> str:
    """Turn pydantic's error list into one readable sentence, naming the first bad field."""
    errors = exc.errors()
    if not errors:
        return _DEFAULT_CODES[422][1]
    first = errors[0]
    # loc looks like ("body", "deviceName") or ("query", "limit"); drop the location kind.
    field = ".".join(str(part) for part in first.get("loc", ())[1:])
    message = str(first.get("msg", "is not valid"))
    if message.startswith("Value error, "):
        message = message.removeprefix("Value error, ")
    if field:
        return f"{field}: {message}"
    if first.get("type") == "json_invalid":
        return "The request body isn't valid JSON."
    return message
