"""Shared AI contract, content helpers and accounting. Features depend only on this module.

AI runs only on the person's own yes, so features get their provider per person: AiDep in a route,
provider_for(app_state, route_for(...)) in a background task. Its `enabled` is False when they
haven't said yes. Record successes and AiFailed outcomes with record(); never store prompts.
Providers accept the same text/image/PDF blocks and return a validated Pydantic model. The
internal block shape retains the original Claude representation; other adapters translate it at
the boundary. No provider SDK types escape the interface.
"""

from __future__ import annotations

import base64
import logging
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Annotated, Any, Literal, Protocol

from fastapi import Depends, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..models import AiRequest, User
from .access import AiRoute, route_for, still_routed
from .config import Provider, Settings
from .deps import CurrentUser, DbSession
from .errors import ApiError

Tier = Literal["fast", "smart"]
Effort = Literal["low", "medium", "high", "xhigh", "max"]
Purpose = Literal["sort", "manual", "receipt", "specs", "work", "manual_find"]
IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})


@dataclass(frozen=True)
class Usage:
    model: str  # the model that answered (after a fallback, the substitute)
    input_tokens: int = 0  # including cached prompt tokens
    output_tokens: int = 0  # including thinking
    request_id: str | None = None  # provider request id, for support tickets
    provider: str = "claude"  # default preserves existing Claude callers


@dataclass(frozen=True)
class AiResult[T: BaseModel]:
    data: T
    usage: Usage

    @property
    def model(self) -> str:
        return self.usage.model


class AiError(ApiError):
    """Base for AI problems. A subclass of ApiError, so routes can let it through."""


class AiUnavailable(AiError):
    """AI is off: the person hasn't said yes in Settings → AI, or the key for their choice is
    missing. No call was made."""

    def __init__(self, message: str = "AI is off for your account. See Settings, then AI.") -> None:
        super().__init__(403, "ai_unavailable", message)


class AiFailed(AiError):
    """The provider didn't give a usable answer. `reason` is a short code for logs and ai_requests:
    timeout, connection, rate_limited, bad_api_key, http_<status>, refused[:<category>],
    truncated, empty, bad_output or api_error. `usage` says what the attempt cost (zero tokens
    if it never got an answer)."""

    def __init__(
        self,
        reason: str,
        *,
        usage: Usage,
        detail: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        provider = {"claude": "Claude", "openai": "OpenAI"}.get(usage.provider, "AI")
        super().__init__(
            502, "ai_failed", f"{provider} couldn't answer right now. Try again later."
        )
        self.reason = reason
        self.usage = usage
        self.detail = detail
        self.retry_after = retry_after
        """Seconds to wait before the same request may be sent again; None if that won't help."""

    @property
    def error_text(self) -> str:
        """What goes in ai_requests.error. Never contains the prompt."""
        return f"{self.reason}: {self.detail}" if self.detail else self.reason


RETRY_SECONDS = 1.0


def retry_after(exc: Any) -> float | None:
    """When to send a failed request again, by the SDKs' own rules: a dropped connection, a
    timeout, 408, 409, 429 or 5xx, after the wait the API asks for (a minute at most), unless it
    says not to. For callers that ask for the person's yes again before each try."""
    response = getattr(exc, "response", None)
    if response is None:
        return RETRY_SECONDS
    said = response.headers.get("x-should-retry")
    status = response.status_code
    if said == "false" or (said != "true" and status not in (408, 409, 429) and status < 500):
        return None
    for header, per_second in (("retry-after-ms", 1000), ("retry-after", 1)):
        try:
            wait = float(response.headers.get(header, "")) / per_second
        except ValueError:
            continue
        if 0 < wait <= 60:
            return wait
    return RETRY_SECONDS


# --- Content blocks -------------------------------------------------------------------------

ContentBlock = dict[str, Any]


def text_block(text: str) -> ContentBlock:
    return {"type": "text", "text": text}


def image_block(data: bytes, media_type: str) -> ContentBlock:
    """A photo for either provider to read. See IMAGE_TYPES for what to convert or shrink first."""
    if media_type not in IMAGE_TYPES:
        raise ValueError(f"AI can't read {media_type} images; convert to JPEG or PNG first.")
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": media_type, "data": _b64(data)},
    }


def pdf_block(data: bytes, *, title: str | None = None) -> ContentBlock:
    """An inline PDF. Callers trim large documents before passing them to a provider."""
    block: ContentBlock = {
        "type": "document",
        "source": {"type": "base64", "media_type": "application/pdf", "data": _b64(data)},
    }
    if title:
        block["title"] = title
    return block


def _b64(data: bytes) -> str:
    return base64.standard_b64encode(data).decode("ascii")


# --- Tools ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Tool:
    """A lookup the model may call while it works (`run_tools`). `parameters` is a JSON schema
    object with every property required and additionalProperties false (both providers run tools
    strictly). `run` gets the parsed arguments and returns text for the model; an exception
    becomes a short "that lookup failed" the model sees, never the exception's text."""

    name: str
    description: str
    parameters: dict[str, Any]
    run: Callable[[dict[str, Any]], str]


@dataclass(frozen=True)
class WebSearch:
    """The provider's own web search, where it has one. `allowed_domains` limits the results to
    those sites (and their subdomains)."""

    max_uses: int = 3
    allowed_domains: tuple[str, ...] = ()


@dataclass(frozen=True)
class WebSource:
    url: str
    title: str | None = None


@dataclass(frozen=True)
class ToolRun[T: BaseModel]:
    """What `run_tools` came back with: the final answer, the cost of every round, and every web
    page a search returned in this run (so a cited page can be checked against them)."""

    data: T
    usage: Usage
    web_sources: tuple[WebSource, ...] = ()
    tools_called: tuple[str, ...] = ()

    @property
    def model(self) -> str:
        return self.usage.model

    @property
    def searched(self) -> bool:
        return "web_search" in self.tools_called

    def found_url(self, url: str) -> WebSource | None:
        """The search result with this address, if a search in this run returned it."""
        wanted = url.strip().rstrip("/")
        return next((s for s in self.web_sources if s.url.rstrip("/") == wanted), None)


ANSWER_TOOL = "answer"
"""The tool the model calls to finish: its arguments are the `output` model."""

MAX_TOOL_ROUNDS = 6
TOOL_RESULT_CHARS = 30_000
"""A tool's text is cut here, so one lookup can't fill the context."""

LOOKUP_FAILED = "That lookup failed. Answer without it, or try a different lookup."


SEARCHED_ENOUGH = "You've used all your web searches. Don't search again; answer now."
MIN_ROUND_SECONDS = 5.0


class Deadline:
    """The time left for a whole tool run: no round starts that the caller can't wait for."""

    def __init__(self, seconds: float | None) -> None:
        self._end = None if seconds is None else time.monotonic() + seconds

    def remaining(self) -> float | None:
        """Seconds left (never below zero); None without a deadline. Hand it to a nested call
        so the whole run, lookups included, stays inside one budget."""
        if self._end is None:
            return None
        return max(0.0, self._end - time.monotonic())

    def http_timeout(self, most: float = 10.0) -> float:
        """A timeout for a plain HTTP call inside the budget (an NHTSA lookup before the AI):
        at most `most`, never past the end."""
        left = self.remaining()
        return most if left is None else max(0.5, min(most, left))

    def round_timeout(self, timeout: float) -> float | None:
        """This round's timeout, or None when there's no time left for one."""
        if self._end is None:
            return timeout
        left = self._end - time.monotonic()
        return min(timeout, left) if left >= MIN_ROUND_SECONDS else None


class StopTools(Exception):
    """The loop ended before a request because `may_send` said no (their AI settings changed
    while it worked): nothing more went to the provider. `usage`: what the rounds already sent
    cost, for the caller to record."""

    def __init__(self, usage: Usage | None = None) -> None:
        super().__init__("stopped")
        self.usage = usage


def run_tool(tool: Tool | None, arguments: Any) -> tuple[str, bool]:
    """Runs one tool call for an adapter: (text for the model, whether it failed)."""
    if tool is None:
        return "There's no tool by that name.", True
    if not isinstance(arguments, dict):
        return "The arguments weren't a JSON object.", True
    try:
        text = tool.run(arguments)
    except StopTools:
        raise
    except Exception:  # a lookup bug shouldn't lose the answer; the model is told it failed
        logging.getLogger("redlyn.ai").exception("Tool %s failed", tool.name)
        return LOOKUP_FAILED, True
    return text[:TOOL_RESULT_CHARS], False


def add_usage(total: Usage | None, more: Usage) -> Usage:
    if total is None:
        return more
    return Usage(
        model=more.model,
        input_tokens=total.input_tokens + more.input_tokens,
        output_tokens=total.output_tokens + more.output_tokens,
        request_id=more.request_id or total.request_id,
        provider=more.provider,
    )


class AiProvider(Protocol):
    """One synchronous provider per app; safe to use from FastAPI's worker threads."""

    max_retries: int
    """How often a failed request is sent again when a call doesn't say."""

    @property
    def enabled(self) -> bool: ...

    def close(self) -> None: ...

    def check_key(self) -> bool | None:
        """Whether the provider takes this key: False when it says no, None if it can't tell
        right now. Sends no personal data."""
        ...

    def complete_json[T: BaseModel](
        self,
        *,
        tier: Tier,
        system: str,
        content: str | Sequence[ContentBlock],
        output: type[T],
        purpose: Purpose,
        effort: Effort | None = None,
        max_tokens: int | None = None,
        timeout: float | None = None,
        max_retries: int | None = None,
        cache_system: bool = False,
    ) -> AiResult[T]: ...

    def run_tools[T: BaseModel](
        self,
        *,
        tier: Tier,
        system: str,
        content: str | Sequence[ContentBlock],
        tools: Sequence[Tool],
        output: type[T],
        purpose: Purpose,
        web_search: WebSearch | None = None,
        max_rounds: int = MAX_TOOL_ROUNDS,
        effort: Effort | None = None,
        max_tokens: int | None = None,
        timeout: float | None = None,
        max_retries: int | None = None,
        cache_system: bool = False,
        deadline: float | None = None,
        may_send: Callable[[], bool] | None = None,
    ) -> ToolRun[T]:
        """Let the model call `tools` (and the provider's web search, when asked and it has one)
        until it calls the `answer` tool, whose arguments are an `output`. Raises AiUnavailable
        without a key, AiFailed when there's no usable answer within `max_rounds` requests or
        `deadline` seconds in all (each round's timeout is cut to what's left); the AiFailed's
        usage counts every round. After `web_search.max_uses` searches in all, the model is told
        to answer without searching again. `may_send` is asked before every request, the first
        included: when it says no, StopTools ends the loop before anything more is sent."""
        ...


def from_settings(settings: Settings) -> AiProvider:
    """Select once at startup. Auto chooses a key, never fails over after a request."""
    if settings.ai_provider == "openai" or settings.selected_ai_provider == "openai":
        from .openai import OpenAI

        return OpenAI.from_settings(settings)
    from .claude import Claude

    return Claude.from_settings(settings)


class _NoAi:
    """Everything an AI-off account gets: not enabled, and nothing can reach a provider."""

    max_retries = 0

    @property
    def enabled(self) -> bool:
        return False

    def close(self) -> None:
        pass

    def complete_json(self, **_: Any) -> Any:
        raise AiUnavailable()

    def run_tools(self, **_: Any) -> Any:
        raise AiUnavailable()


NO_AI: AiProvider = _NoAi()


def provider_with_key(settings: Settings, provider: Provider, api_key: str) -> AiProvider:
    """A provider on the person's own key. The server's model overrides only apply when they are
    for the same provider. The caller closes it (provider_for does)."""
    same = settings.selected_ai_provider == provider
    fast, smart = (settings.ai_fast_model, settings.ai_smart_model) if same else (None, None)
    if provider == "openai":
        from .openai import OpenAI

        return OpenAI(api_key, fast_model=fast, smart_model=smart)
    from .claude import Claude

    return Claude(api_key, fast_model=fast, smart_model=smart)


def server_ai(app_state: Any) -> tuple[Settings, AiProvider]:
    """The server's settings and its own provider, from one read: a key change replaces the pair
    at once (`ai_settings.server_key`), so a consent read from one is never used with the other."""
    pair = getattr(app_state, "server_ai", None)
    return pair if pair is not None else (app_state.settings, app_state.ai)


@contextmanager
def provider_for(
    app_state: Any, route: AiRoute, server: AiProvider | None = None
) -> Iterator[AiProvider]:
    """The provider for this person's calls, closed afterward if it was made just for them.
    `server`: the server's provider from the same read as the settings `route` came from."""
    if not route.active:
        yield NO_AI
    elif not route.own_key:
        yield server if server is not None else app_state.ai
    else:
        provider = app_state.ai_for_key(route.provider, route.api_key)
        try:
            yield provider
        finally:
            provider.close()


def get_ai(request: Request, user: CurrentUser, db: DbSession) -> Iterator[AiProvider]:
    state = request.app.state
    settings, server = server_ai(state)
    route = route_for(db, user, settings)
    # The consent scope goes with the provider it was read with (AiRouteDep), never a second
    # read that another phone's change, or an admin's key change, could fall between.
    request.state.ai_route = route
    request.state.ai_server = server
    with provider_for(state, route, server) as provider:
        yield provider


AiDep = Annotated[AiProvider, Depends(get_ai)]


def get_ai_route(request: Request, provider: AiDep) -> AiRoute:
    """The route this request's provider was made for, from the same read."""
    return request.state.ai_route


AiRouteDep = Annotated[AiRoute, Depends(get_ai_route)]


def still_yes(request: Request, db: Session, user: User, route: AiRoute) -> Callable[[], bool]:
    """Whether the person's AI is still the one this request began with: the same yes and key
    (their row, read again), and on the server's AI the same provider (an admin's key change
    swaps it)."""
    state = request.app.state
    began = request.state.ai_server

    def check() -> bool:
        settings, server = server_ai(state)
        if route.active and not route.own_key and server is not began:
            return False
        return still_routed(db, user, settings, route)

    return check


def record(
    db: Session,
    *,
    user_id: str,
    purpose: Purpose,
    outcome: AiResult[Any] | ToolRun[Any] | AiFailed,
    subject_id: str | None = None,
) -> AiRequest:
    """Add one ai_requests row for a call (spend tracking and debugging). The caller commits.

    Record failures too: catch AiFailed, record it, commit, then re-raise or carry on.
    `subject_id` is the trip, car or fill-up the call was about.
    """
    if isinstance(outcome, AiResult | ToolRun):
        usage, ok, error = outcome.usage, True, None
    else:
        usage, ok, error = outcome.usage, False, outcome.error_text
    row = AiRequest(
        user_id=user_id,
        purpose=purpose,
        model=usage.model,
        provider=usage.provider,
        request_id=usage.request_id,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        ok=ok,
        error=error,
        subject_id=subject_id,
    )
    db.add(row)
    return row
