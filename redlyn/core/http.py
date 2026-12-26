"""Outbound HTTP (NHTSA vPIC and recalls, Resend, anything else the server calls), in one place:
the User-Agent, timeouts, retries, error handling, and one seam for tests.

- In a route, take `http: HttpDep`; elsewhere (jobs, background tasks) use `app.state.http`.
- `http.get_json(url, service="NHTSA", params=...)` and `http.post_json(...)` cover most calls.
  Any failure (network, timeout, a non-2xx status, a body that isn't JSON) becomes
  UpstreamFailed: a 502 upstream_failed a route can just let through, with `status_code` set
  when the other side answered, for callers that treat some statuses differently.
- For anything else, `with http.client(base_url=...) as client:` gives a configured httpx2.Client.
- httpx2 is the maintained fork of httpx (same API); the Anthropic SDK and Starlette use it too.
- Tests get the fake_http fixture (tests/fakes.py): it answers from replies the test registers
  and fails the test on any other request, so the suite never touches the network.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from typing import Annotated, Any

import httpx2
from fastapi import Depends, Request

from .. import __version__
from .errors import ApiError

log = logging.getLogger("redlyn.http")

USER_AGENT = f"Redlyn/{'.'.join(__version__.split('.')[:2])} (+https://redlyn.app)"

DEFAULT_TIMEOUT = httpx2.Timeout(15.0, connect=5.0)
"""15 s to read (vPIC can be slow), 5 s to connect. Pass `timeout=` to change it per call."""

CONNECT_RETRIES = 2
"""Retries when a connection can't be made. Safe for POSTs too: nothing was sent yet."""


class UpstreamFailed(ApiError):
    """Another service failed us. The response says so plainly; the details go to the log."""

    def __init__(self, service: str, detail: str, *, status_code: int | None = None) -> None:
        super().__init__(
            502, "upstream_failed", f"{service} isn't answering right now. Try again later."
        )
        self.service = service
        self.detail = detail
        self.status_code = status_code  # the other side's HTTP status, if it answered


class Http:
    """Makes httpx2 clients. One per app (app.state.http). `transport` is the test seam."""

    def __init__(self, transport: httpx2.BaseTransport | None = None) -> None:
        self._transport = transport

    def client(
        self,
        *,
        base_url: str = "",
        timeout: httpx2.Timeout | float = DEFAULT_TIMEOUT,
        headers: Mapping[str, str] | None = None,
        http2: bool = False,
    ) -> httpx2.Client:
        """A client with Redlyn's User-Agent and timeouts. Use it in a `with` block."""
        return httpx2.Client(
            base_url=base_url,
            timeout=timeout,
            headers={"User-Agent": USER_AGENT, **(headers or {})},
            transport=self._transport
            or httpx2.HTTPTransport(retries=CONNECT_RETRIES, http2=http2, http1=not http2),
            http2=http2,
            http1=not http2,
            follow_redirects=False,
        )

    def get_json(
        self,
        url: str,
        *,
        service: str,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: httpx2.Timeout | float = DEFAULT_TIMEOUT,
    ) -> Any:
        return self.request_json(
            "GET", url, service=service, params=params, headers=headers, timeout=timeout
        )

    def post_json(
        self,
        url: str,
        *,
        service: str,
        json: Any,
        headers: Mapping[str, str] | None = None,
        timeout: httpx2.Timeout | float = DEFAULT_TIMEOUT,
    ) -> Any:
        return self.request_json(
            "POST", url, service=service, json=json, headers=headers, timeout=timeout
        )

    def request_json(
        self,
        method: str,
        url: str,
        *,
        service: str,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        headers: Mapping[str, str] | None = None,
        timeout: httpx2.Timeout | float = DEFAULT_TIMEOUT,
    ) -> Any:
        """Send one request and return the decoded JSON body, or raise UpstreamFailed.

        `service` names the other side in the error message ("NHTSA", "Resend").
        """
        where = f"{method} {_without_query(url)}"
        try:
            with self.client(timeout=timeout, headers=headers) as client:
                response = client.request(method, url, params=params, json=json)
        except httpx2.TimeoutException as exc:
            raise _failed(service, where, f"timed out ({type(exc).__name__})") from exc
        except httpx2.HTTPError as exc:
            raise _failed(service, where, f"couldn't connect ({type(exc).__name__})") from exc
        if not response.is_success:
            raise _failed(
                service,
                where,
                f"HTTP {response.status_code}: {response.text[:200]}",
                status_code=response.status_code,
            )
        try:
            return response.json()
        except ValueError as exc:
            raise _failed(service, where, "the reply wasn't JSON") from exc


def _without_query(url: str) -> str:
    """Logs get the address without its query string (which can hold a VIN or a key)."""
    return str(httpx2.URL(url).copy_with(query=None))


_VIN = re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b", re.IGNORECASE)


def redact(text: str) -> str:
    """No VIN in a log line: vPIC's address has one in its path, and an error page can echo it."""
    return _VIN.sub("<VIN>", text)


def _redacted_arg(value: Any) -> Any:
    """A log argument without a VIN in how it prints: a string, or an object such as an httpx
    URL (which the HTTP clients pass as it is), replaced by its printed form when that had one.
    Numbers stay numbers, for the formats that need them (uvicorn's access line)."""
    if value is None or isinstance(value, bool | int | float):
        return value
    text = str(value)
    clean = redact(text)
    return clean if clean != text or isinstance(value, str) else value


class _RedactVins(logging.Filter):
    """Takes VINs out of a log line before it's written: the message, and each argument as it
    prints."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(str(record.msg))
        if isinstance(record.args, tuple):
            record.args = tuple(_redacted_arg(a) for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: _redacted_arg(v) for k, v in record.args.items()}
        return True


def keep_vins_out_of_logs() -> None:
    """No VIN in any log: the access log (GET /api/garage/vin/{vin}) and the HTTP clients' own
    request lines (vPIC's address has the VIN in it). Safe to call more than once."""
    for name in ("uvicorn.access", "httpx", "httpx2", "httpcore"):
        logger = logging.getLogger(name)
        if not any(isinstance(f, _RedactVins) for f in logger.filters):
            logger.addFilter(_RedactVins())


def _failed(
    service: str, where: str, detail: str, status_code: int | None = None
) -> UpstreamFailed:
    where, detail = redact(where), redact(detail)
    log.warning("%s failed: %s: %s", service, where, detail)
    return UpstreamFailed(service, detail, status_code=status_code)


def get_http(request: Request) -> Http:
    return request.app.state.http


HttpDep = Annotated[Http, Depends(get_http)]
