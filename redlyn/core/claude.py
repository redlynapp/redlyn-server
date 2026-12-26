"""Claude implementation of core.ai.AiProvider. Existing imports remain compatible."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Annotated, Any

import anthropic
import httpx2
from fastapi import Depends, Request
from pydantic import BaseModel, ValidationError

# Re-export the original public contract for integrations importing core.claude.
from .ai import (
    ANSWER_TOOL,
    IMAGE_TYPES,
    MAX_TOOL_ROUNDS,
    SEARCHED_ENOUGH,
    AiError,
    AiFailed,
    AiResult,
    AiUnavailable,
    ContentBlock,
    Deadline,
    Effort,
    Purpose,
    StopTools,
    Tier,
    Tool,
    ToolRun,
    Usage,
    WebSearch,
    WebSource,
    add_usage,
    image_block,
    pdf_block,
    record,
    retry_after,
    run_tool,
    text_block,
)
from .config import Settings

__all__ = [
    "IMAGE_TYPES",
    "AiError",
    "AiFailed",
    "AiResult",
    "AiUnavailable",
    "ContentBlock",
    "Effort",
    "Purpose",
    "Tier",
    "Usage",
    "image_block",
    "pdf_block",
    "record",
    "text_block",
    "FAST_MODEL",
    "SMART_MODEL",
    "Claude",
    "ClaudeDep",
    "get_claude",
]

log = logging.getLogger("redlyn.claude")

# Current model ids, from the claude-api skill (2026-10). Change them here and nowhere else.
FAST_MODEL = "claude-haiku-5-5"  # Haiku-class: trip sorting
SMART_MODEL = "claude-sonnet-5-5"  # Sonnet-class: owner's manual answers, receipt reading

# Server-side refusal fallback: if the model declines for a policy reason, the API retries the
# same request on Anthropic's recommended substitute. Sonnet-class only (Haiku has none).
FALLBACK_BETA = "server-side-fallback-2026-07-01"

MAX_RETRIES = 2
"""Retries for connection errors, timeouts, 408/409/429 and 5xx, with backoff (the SDK's)."""

CONNECT_TIMEOUT = 5.0
KEY_CHECK_TIMEOUT = 10.0

# Web search with dynamic filtering runs on these models; others (Haiku-class) take the basic one.
_DYNAMIC_SEARCH = re.compile(r"^claude-(fable|mythos|opus-5|opus-4-[678]|sonnet-5|sonnet-4-6)")
NUDGE = "Now give your final answer by calling the answer tool."


@dataclass(frozen=True)
class TierSettings:
    model: str
    effort: Effort
    max_tokens: int  # includes Claude's thinking
    timeout: float  # seconds per attempt; a call can take (MAX_RETRIES + 1) times this
    server_fallback: bool


TIERS: dict[Tier, TierSettings] = {
    # A small classification. Low effort keeps it quick: POST /api/trips/{id}/sort waits ~15 s,
    # so that route should also pass a shorter timeout and max_retries=0.
    "fast": TierSettings(FAST_MODEL, "low", 4_096, 20.0, server_fallback=False),
    # Reading a receipt photo or a long manual: worth more thought, and it takes longer.
    "smart": TierSettings(SMART_MODEL, "medium", 16_000, 120.0, server_fallback=True),
}


class Claude:
    """A small wrapper over the Anthropic SDK. Thread-safe; one per app (app.state.ai)."""

    def __init__(
        self,
        api_key: str | None,
        *,
        max_retries: int = MAX_RETRIES,
        http_client: httpx2.Client | None = None,
        base_url: str | None = None,
        fast_model: str | None = None,
        smart_model: str | None = None,
    ) -> None:
        self._tiers = {
            "fast": replace(TIERS["fast"], model=fast_model or FAST_MODEL),
            "smart": replace(TIERS["smart"], model=smart_model or SMART_MODEL),
        }
        self.max_retries = max_retries
        self._sdk: anthropic.Anthropic | None = None
        if api_key:
            self._sdk = anthropic.Anthropic(
                api_key=api_key,
                base_url=base_url,
                max_retries=max_retries,
                timeout=anthropic.Timeout(TIERS["smart"].timeout, connect=CONNECT_TIMEOUT),
                http_client=http_client,
            )

    @classmethod
    def from_settings(cls, settings: Settings) -> Claude:
        return cls(
            settings.anthropic_api_key,
            fast_model=settings.ai_fast_model,
            smart_model=settings.ai_smart_model,
        )

    @property
    def enabled(self) -> bool:
        """True when this client has an API key. Features ask for the person's provider (AiDep)."""
        return self._sdk is not None

    def close(self) -> None:
        if self._sdk is not None:
            self._sdk.close()

    def check_key(self) -> bool | None:
        """Asks for the list of models: nothing personal goes out, and it costs nothing."""
        if self._sdk is None:
            return False
        try:
            self._sdk.with_options(timeout=KEY_CHECK_TIMEOUT, max_retries=0).models.list(limit=1)
        except anthropic.AuthenticationError:
            return False
        except anthropic.APIError:
            return None
        return True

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
    ) -> AiResult[T]:
        """Ask Claude one question and get back an instance of `output`.

        - `system`: the instructions. With `cache_system=True` it's cached for 5 minutes, which
          pays off when the same long text (a manual) is sent again soon.
        - `content`: the user turn, as text or blocks (text_block, image_block, pdf_block).
        - `output`: a pydantic model; its JSON schema is what Claude must answer with. Types,
          enums (Literal) and required fields are guaranteed. Bounds and lengths (ge, le,
          max_length, pattern) reach Claude only as hints, then are enforced when the reply is
          validated, so breaking one is an AiFailed("bad_output"). Use Field(description=...)
          to say what a field means.
        - `purpose`: what it's for (shown in logs; pass the same value to record()).
        - `effort`, `max_tokens`, `timeout` (seconds per attempt), `max_retries`: override the
          tier's defaults for this call.

        Raises AiUnavailable without a key, AiFailed when there's no usable answer.
        """
        if self._sdk is None:
            raise AiUnavailable()
        settings = self._tiers[tier]
        system_block: ContentBlock = text_block(system)
        if cache_system:
            system_block["cache_control"] = {"type": "ephemeral"}
        blocks = [text_block(content)] if isinstance(content, str) else list(content)
        params: dict[str, Any] = {
            "model": settings.model,
            "max_tokens": max_tokens or settings.max_tokens,
            "system": [system_block],
            "messages": [{"role": "user", "content": blocks}],
            # No `thinking` setting: these models think adaptively by default, and effort sets
            # how much. They reject `temperature` and friends, so there are none.
            "output_config": {
                "effort": effort or settings.effort,
                "format": {"type": "json_schema", "schema": _json_schema(output)},
            },
        }
        if settings.server_fallback:
            params["betas"] = [FALLBACK_BETA]
            params["fallbacks"] = "default"

        options: dict[str, Any] = {
            "timeout": anthropic.Timeout(timeout or settings.timeout, connect=CONNECT_TIMEOUT)
        }
        if max_retries is not None:
            options["max_retries"] = max_retries
        try:
            response = self._sdk.with_options(**options).beta.messages.create(**params)
        except anthropic.APIError as exc:
            raise _api_failure(settings.model, purpose, exc) from exc

        usage = _usage(response, settings.model)
        if response.stop_reason == "refusal":
            category = response.stop_details.category if response.stop_details else None
            reason = f"refused:{category}" if category else "refused"
            raise _failed(reason, usage, purpose)
        if response.stop_reason in ("max_tokens", "model_context_window_exceeded"):
            raise _failed("truncated", usage, purpose, detail=response.stop_reason)
        text = _answer_text(response)
        if not text.strip():
            raise _failed("empty", usage, purpose, detail=response.stop_reason)
        try:
            data = output.model_validate_json(text)
        except ValidationError as exc:
            raise _failed("bad_output", usage, purpose, detail=_first_error(exc)) from exc
        return AiResult(data=data, usage=usage)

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
        """The tool loop (core.ai.AiProvider.run_tools). The model finishes by calling the
        `answer` tool, a strict client tool whose input schema is `output`: structured outputs
        and web search citations don't mix, a tool call does. Lookups run here, in order; the
        provider's `web_search` runs on Anthropic's side and its results come back in the reply.
        A paused turn (`pause_turn`) is sent back as it is, so the search carries on."""
        if self._sdk is None:
            raise AiUnavailable()
        settings = self._tiers[tier]
        by_name = {tool.name: tool for tool in tools}
        definitions: list[dict[str, Any]] = [
            {
                "name": tool.name,
                "description": tool.description,
                "input_schema": tool.parameters,
                "strict": True,
            }
            for tool in tools
        ]
        definitions.append(
            {
                "name": ANSWER_TOOL,
                "description": "Give your final answer. Call it once, when you're done.",
                "input_schema": _json_schema(output),
                "strict": True,
            }
        )
        if web_search is not None:
            search: dict[str, Any] = {
                "type": web_search_type(settings.model),
                "name": "web_search",
                "max_uses": web_search.max_uses,
            }
            if web_search.allowed_domains:
                search["allowed_domains"] = list(web_search.allowed_domains)
            definitions.append(search)
        system_block: ContentBlock = text_block(system)
        if cache_system:  # caches the tools too: they come first, and they're always the same
            system_block["cache_control"] = {"type": "ephemeral"}
        blocks = [text_block(content)] if isinstance(content, str) else list(content)
        messages: list[dict[str, Any]] = [{"role": "user", "content": blocks}]
        params: dict[str, Any] = {
            "model": settings.model,
            "max_tokens": max_tokens or settings.max_tokens,
            "system": [system_block],
            "tools": definitions,
            "output_config": {"effort": effort or settings.effort},
        }
        if settings.server_fallback:
            params["betas"] = [FALLBACK_BETA]
            params["fallbacks"] = "default"
        clock = Deadline(deadline)
        usage: Usage | None = None
        found: dict[str, WebSource] = {}
        called: list[str] = []
        nudged = False
        told_to_stop_searching = False
        for _ in range(max_rounds):
            # Before every request, the first one included: still allowed to send.
            if may_send is not None and not may_send():
                raise StopTools(usage)
            round_timeout = clock.round_timeout(timeout or settings.timeout)
            if round_timeout is None:
                raise _failed("timeout", usage or Usage(settings.model), purpose, detail="deadline")
            options: dict[str, Any] = {
                "timeout": anthropic.Timeout(round_timeout, connect=CONNECT_TIMEOUT)
            }
            if max_retries is not None:
                options["max_retries"] = max_retries
            try:
                response = self._sdk.with_options(**options).beta.messages.create(
                    **params, messages=messages
                )
            except anthropic.APIError as exc:
                failure = _api_failure(settings.model, purpose, exc)
                total = add_usage(usage, failure.usage)
                raise AiFailed(failure.reason, usage=total, detail=failure.detail) from exc
            usage = add_usage(usage, _usage(response, settings.model))
            if response.stop_reason == "refusal":
                category = response.stop_details.category if response.stop_details else None
                raise _failed(f"refused:{category}" if category else "refused", usage, purpose)
            if response.stop_reason in ("max_tokens", "model_context_window_exceeded"):
                raise _failed("truncated", usage, purpose, detail=response.stop_reason)
            reply = _after_fallback(list(response.content))
            uses = []
            for block in reply:
                if block.type == "server_tool_use":
                    called.append(block.name)
                elif block.type == "web_search_tool_result" and isinstance(block.content, list):
                    for item in block.content:
                        url = getattr(item, "url", None)
                        if isinstance(url, str) and url not in found:
                            found[url] = WebSource(url=url, title=getattr(item, "title", None))
                elif block.type == "tool_use":
                    uses.append(block)
            answer = next((use for use in uses if use.name == ANSWER_TOOL), None)
            if answer is not None:
                called.append(ANSWER_TOOL)
                try:
                    data = output.model_validate(answer.input)
                except ValidationError as exc:
                    raise _failed("bad_output", usage, purpose, detail=_first_error(exc)) from exc
                return ToolRun(
                    data=data,
                    usage=usage,
                    web_sources=tuple(found.values()),
                    tools_called=tuple(called),
                )
            # The turn goes back as it came, a fallback hand-over included (the API checks
            # thinking blocks against it); only what follows the hand-over is acted on.
            messages.append({"role": "assistant", "content": list(response.content)})
            if response.stop_reason == "pause_turn":
                continue
            if uses:
                results = []
                for use in uses:
                    called.append(use.name)
                    text, failed = run_tool(by_name.get(use.name), use.input)
                    result: dict[str, Any] = {
                        "type": "tool_result",
                        "tool_use_id": use.id,
                        "content": text,
                    }
                    if failed:
                        result["is_error"] = True
                    results.append(result)
                # max_uses counts per request: across rounds, tell it when the budget is spent.
                # (The tools stay as they are: changing them mid-conversation would void the
                # thinking blocks already sent back.)
                searches = called.count("web_search")
                spent = web_search is not None and searches >= web_search.max_uses
                if spent and not told_to_stop_searching:
                    results.append(text_block(SEARCHED_ENOUGH))
                    told_to_stop_searching = True
                messages.append({"role": "user", "content": results})
                continue
            # It wrote the answer as JSON text instead of calling the tool: that counts too.
            text = "".join(block.text for block in reply if block.type == "text").strip()
            if text.startswith("{"):
                try:
                    data = output.model_validate_json(text)
                except ValidationError:
                    pass
                else:
                    return ToolRun(
                        data=data,
                        usage=usage,
                        web_sources=tuple(found.values()),
                        tools_called=(*called, ANSWER_TOOL),
                    )
            if nudged:
                raise _failed("bad_output", usage, purpose, detail="no answer tool call")
            nudged = True
            messages.append({"role": "user", "content": [text_block(NUDGE)]})
        raise _failed("truncated", usage or Usage(settings.model), purpose, detail="tool rounds")


def web_search_type(model: str) -> str:
    """The web search tool version this model takes."""
    return "web_search_20260209" if _DYNAMIC_SEARCH.match(model) else "web_search_20250305"


def _after_fallback(blocks: list[Any]) -> list[Any]:
    """The blocks after the last server-side fallback hand-over: what came before it is from the
    model that declined, so no tool it asked for is run and no answer of its is read."""
    start = 0
    for index, block in enumerate(blocks):
        if block.type == "fallback":
            start = index + 1
    return blocks[start:]


def _json_schema(output: type[BaseModel]) -> dict[str, Any]:
    # The SDK turns a pydantic schema into the subset structured outputs accepts.
    return anthropic.transform_schema(output)


def _usage(response: Any, requested_model: str) -> Usage:
    u = response.usage
    prompt_tokens = (
        u.input_tokens + (u.cache_creation_input_tokens or 0) + (u.cache_read_input_tokens or 0)
    )
    return Usage(
        model=response.model or requested_model,
        input_tokens=prompt_tokens,
        output_tokens=u.output_tokens,
        request_id=response._request_id,
    )


def _answer_text(response: Any) -> str:
    """The reply's text. After a server-side fallback, only what follows the last hand-over
    counts: anything before it came from the model that declined."""
    blocks = list(response.content)
    start = 0
    for index, block in enumerate(blocks):
        if block.type == "fallback":
            start = index + 1
    return "".join(block.text for block in blocks[start:] if block.type == "text")


def _first_error(exc: ValidationError) -> str:
    errors = exc.errors()
    if not errors:
        return "invalid JSON"
    first = errors[0]
    field = ".".join(str(part) for part in first.get("loc", ())) or "reply"
    return f"{field}: {first.get('msg', 'invalid')}"


def _failed(reason: str, usage: Usage, purpose: str, detail: str | None = None) -> AiFailed:
    log.warning(
        "Claude gave no usable answer (%s, purpose %s, model %s, request %s)",
        reason,
        purpose,
        usage.model,
        usage.request_id,
    )
    return AiFailed(reason, usage=usage, detail=detail)


def _api_failure(model: str, purpose: str, exc: anthropic.APIError) -> AiFailed:
    detail: str | None = None
    if isinstance(exc, anthropic.APITimeoutError):
        reason = "timeout"
    elif isinstance(exc, anthropic.APIConnectionError):
        reason = "connection"
    elif isinstance(exc, anthropic.AuthenticationError):
        reason = "bad_api_key"
    elif isinstance(exc, anthropic.RateLimitError):
        reason = "rate_limited"
    elif isinstance(exc, anthropic.APIStatusError):
        reason = f"http_{exc.status_code}"
        detail = _api_message(exc)  # the API's own words, e.g. "image exceeds 5 MB maximum"
    else:
        reason = "api_error"
    request_id = getattr(exc, "request_id", None)
    # A bad key or a malformed request is ours to fix; the rest is weather.
    ours = reason == "bad_api_key" or reason in ("http_400", "http_404", "http_413")
    log.log(
        logging.ERROR if ours else logging.WARNING,
        "Claude call failed (%s, purpose %s, model %s, request %s)%s",
        reason,
        purpose,
        model,
        request_id,
        f": {detail}" if detail else "",
    )
    usage = Usage(model=model, request_id=request_id)
    return AiFailed(reason, usage=usage, detail=detail, retry_after=retry_after(exc))


def _api_message(exc: anthropic.APIStatusError) -> str:
    body = exc.body
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return error["message"][:300]
    return f"HTTP {exc.status_code}"


# --- FastAPI --------------------------------------------------------------------------------


def get_claude(request: Request) -> Claude:
    return request.app.state.claude


ClaudeDep = Annotated[Claude, Depends(get_claude)]
