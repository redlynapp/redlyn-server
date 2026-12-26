"""OpenAI Responses adapter. Works with an OpenAI API key only, not a ChatGPT plan.

Use a strict JSON schema on the wire, then validate locally after collecting usage. Parsing
inside the SDK would discard the response's usage when the answer fails local validation.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx2
import openai
from pydantic import BaseModel, ValidationError

from .ai import (
    MAX_TOOL_ROUNDS,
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
    retry_after,
    run_tool,
)
from .config import Settings

log = logging.getLogger("redlyn.openai")

# Official model pages checked 2026-10-29; see docs/API.md for sources and overrides.
FAST_MODEL = "gpt-6-luna"
SMART_MODEL = "gpt-6.2-sol"
MAX_RETRIES = 2
CONNECT_TIMEOUT = 5.0
KEY_CHECK_TIMEOUT = 10.0


@dataclass(frozen=True)
class TierSettings:
    model: str
    effort: Effort
    max_tokens: int
    timeout: float


class OpenAI:
    def __init__(
        self,
        api_key: str | None,
        *,
        fast_model: str | None = None,
        smart_model: str | None = None,
        max_retries: int = MAX_RETRIES,
        http_client: httpx2.Client | None = None,
        base_url: str | None = None,
    ) -> None:
        self._tiers: dict[Tier, TierSettings] = {
            "fast": TierSettings(fast_model or FAST_MODEL, "low", 4_096, 20.0),
            "smart": TierSettings(smart_model or SMART_MODEL, "medium", 16_000, 120.0),
        }
        self.max_retries = max_retries
        self._sdk: openai.OpenAI | None = None
        if api_key:
            self._sdk = openai.OpenAI(
                api_key=api_key,
                base_url=base_url or "https://api.openai.com/v1",
                max_retries=max_retries,
                timeout=httpx2.Timeout(120.0, connect=CONNECT_TIMEOUT),
                http_client=http_client,
            )

    @classmethod
    def from_settings(cls, settings: Settings) -> OpenAI:
        return cls(
            settings.openai_api_key,
            fast_model=settings.ai_fast_model,
            smart_model=settings.ai_smart_model,
        )

    @property
    def enabled(self) -> bool:
        return self._sdk is not None

    def close(self) -> None:
        if self._sdk is not None:
            self._sdk.close()

    def check_key(self) -> bool | None:
        """Asks for the list of models: nothing personal goes out, and it costs nothing."""
        if self._sdk is None:
            return False
        try:
            self._sdk.with_options(timeout=KEY_CHECK_TIMEOUT, max_retries=0).models.list()
        except openai.AuthenticationError:
            return False
        except openai.APIError:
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
        if self._sdk is None:
            raise AiUnavailable()
        settings = self._tiers[tier]
        options: dict[str, Any] = {
            "timeout": httpx2.Timeout(timeout or settings.timeout, connect=CONNECT_TIMEOUT)
        }
        if max_retries is not None:
            options["max_retries"] = max_retries
        # The SDK's public Pydantic helper makes nested objects strict and optional fields
        # required-but-nullable. Only the schema is used; this request has no tools.
        schema = openai.pydantic_function_tool(output)["function"]["parameters"]
        try:
            response = self._sdk.with_options(**options).responses.create(
                model=settings.model,
                instructions=system,
                input=[{"role": "user", "content": _content(content)}],
                text={
                    "format": {
                        "type": "json_schema",
                        "name": "redlyn_answer",
                        "strict": True,
                        "schema": schema,
                    }
                },
                reasoning={"effort": effort or settings.effort},
                max_output_tokens=max_tokens or settings.max_tokens,
                store=False,
                # cache_system is a portable hint. OpenAI caches matching prefixes
                # automatically; never send Anthropic's cache_control blocks here.
            )
        except openai.APIError as exc:
            raise _api_failure(settings.model, purpose, exc) from exc
        except ValueError as exc:
            # A successful HTTP response with an unreadable JSON body.
            raise _failed("bad_output", Usage(settings.model, provider="openai"), purpose) from exc

        usage = _usage(response, settings.model)
        if response.status == "incomplete":
            reason = getattr(response.incomplete_details, "reason", None)
            raise _failed("refused" if reason == "content_filter" else "truncated", usage, purpose)
        if response.status != "completed":
            code = getattr(response.error, "code", None)
            reason = {
                "rate_limit_exceeded": "rate_limited",
                "invalid_api_key": "bad_api_key",
                "context_length_exceeded": "truncated",
            }.get(code, "api_error")
            raise _failed(reason, usage, purpose)
        blocks = [
            block for item in response.output if item.type == "message" for block in item.content
        ]
        if any(block.type == "refusal" for block in blocks):
            raise _failed("refused", usage, purpose)
        text = "".join(block.text for block in blocks if block.type == "output_text")
        if not text.strip():
            raise _failed("empty", usage, purpose)
        try:
            data = output.model_validate_json(text)
        except ValidationError as exc:
            # Error messages from custom validators can contain input. Keep only the code.
            raise _failed("bad_output", usage, purpose) from exc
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
        """The tool loop (core.ai.AiProvider.run_tools) on the Responses API. Lookups are strict
        function tools run here; `web_search` is OpenAI's own tool. The final answer is the
        reply's text in the strict JSON schema of `output`, as complete_json asks for it, so
        the pages a search cited come back as its url_citation annotations. Every
        request says store=False, so no round leans on a saved conversation: each one sends the
        whole conversation, reasoning included in its encrypted form. How long OpenAI keeps a
        request is up to its own policy."""
        if self._sdk is None:
            raise AiUnavailable()
        settings = self._tiers[tier]
        by_name = {tool.name: tool for tool in tools}
        definitions: list[dict[str, Any]] = [
            {
                "type": "function",
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters,
                "strict": True,
            }
            for tool in tools
        ]
        search: dict[str, Any] | None = None
        if web_search is not None:
            search = {"type": "web_search"}
            if web_search.allowed_domains:
                search["filters"] = {"allowed_domains": list(web_search.allowed_domains)}
        schema = openai.pydantic_function_tool(output)["function"]["parameters"]
        items: list[Any] = [{"role": "user", "content": _content(content)}]
        clock = Deadline(deadline)
        usage: Usage | None = None
        found: dict[str, WebSource] = {}
        called: list[str] = []
        include = ["reasoning.encrypted_content"]
        if web_search is not None:
            include.append("web_search_call.action.sources")  # every page a search read
        for _ in range(max_rounds):
            # Before every request, the first one included: still allowed to send.
            if may_send is not None and not may_send():
                raise StopTools(usage)
            round_timeout = clock.round_timeout(timeout or settings.timeout)
            if round_timeout is None:
                bad = usage or Usage(settings.model, provider="openai")
                raise _failed("timeout", bad, purpose)
            options: dict[str, Any] = {
                "timeout": httpx2.Timeout(round_timeout, connect=CONNECT_TIMEOUT)
            }
            if max_retries is not None:
                options["max_retries"] = max_retries
            # The search budget is held in each request: max_tool_calls caps OpenAI's own
            # tools in one response, and once it's spent the search tool isn't offered.
            left = web_search.max_uses - called.count("web_search") if web_search else 0
            extra: dict[str, Any] = {}
            tools_now = definitions
            if search is not None and left > 0:
                tools_now = [*definitions, search]
                extra["max_tool_calls"] = left
            try:
                response = self._sdk.with_options(**options).responses.create(
                    model=settings.model,
                    instructions=system,
                    input=items,
                    tools=tools_now,
                    **extra,
                    text={
                        "format": {
                            "type": "json_schema",
                            "name": "redlyn_answer",
                            "strict": True,
                            "schema": schema,
                        }
                    },
                    reasoning={"effort": effort or settings.effort},
                    max_output_tokens=max_tokens or settings.max_tokens,
                    store=False,
                    include=include,
                )
            except openai.APIError as exc:
                failure = _api_failure(settings.model, purpose, exc)
                raise AiFailed(failure.reason, usage=add_usage(usage, failure.usage)) from exc
            except ValueError as exc:
                bad = add_usage(usage, Usage(settings.model, provider="openai"))
                raise _failed("bad_output", bad, purpose) from exc
            usage = add_usage(usage, _usage(response, settings.model))
            if response.status == "incomplete":
                reason = getattr(response.incomplete_details, "reason", None)
                raise _failed(
                    "refused" if reason == "content_filter" else "truncated", usage, purpose
                )
            if response.status != "completed":
                code = getattr(response.error, "code", None)
                reason = {
                    "rate_limit_exceeded": "rate_limited",
                    "invalid_api_key": "bad_api_key",
                    "context_length_exceeded": "truncated",
                }.get(code, "api_error")
                raise _failed(reason, usage, purpose)
            calls = []
            text = ""
            for item in response.output:
                if item.type == "web_search_call":
                    called.append("web_search")
                    action = getattr(item, "action", None)
                    for source in getattr(action, "sources", None) or []:
                        url = getattr(source, "url", None)
                        if isinstance(url, str):
                            found.setdefault(url, WebSource(url, getattr(source, "title", None)))
                elif item.type == "function_call":
                    calls.append(item)
                elif item.type == "message":
                    for block in item.content:
                        if block.type == "refusal":
                            raise _failed("refused", usage, purpose)
                        if block.type != "output_text":
                            continue
                        text += block.text
                        for note in getattr(block, "annotations", None) or []:
                            url = getattr(note, "url", None)
                            if note.type == "url_citation" and isinstance(url, str):
                                found.setdefault(url, WebSource(url, getattr(note, "title", None)))
            if not calls:
                if not text.strip():
                    raise _failed("empty", usage, purpose)
                try:
                    data = output.model_validate_json(text)
                except ValidationError as exc:
                    raise _failed("bad_output", usage, purpose) from exc
                return ToolRun(
                    data=data,
                    usage=usage,
                    web_sources=tuple(found.values()),
                    tools_called=(*called, "answer"),
                )
            items.extend(
                item.model_dump(mode="json", exclude_none=True) for item in response.output
            )
            for call in calls:
                called.append(call.name)
                try:
                    arguments = json.loads(call.arguments or "{}")
                except ValueError:
                    arguments = None
                result, _ = run_tool(by_name.get(call.name), arguments)
                items.append(
                    {"type": "function_call_output", "call_id": call.call_id, "output": result}
                )

        raise _failed("truncated", usage or Usage(settings.model, provider="openai"), purpose)


def _content(content: str | Sequence[ContentBlock]) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "input_text", "text": content}]
    blocks: list[dict[str, Any]] = []
    for block in content:
        if block["type"] == "text":
            blocks.append({"type": "input_text", "text": block["text"]})
        elif block["type"] in ("image", "document"):
            source = block["source"]
            if source["type"] != "base64":
                raise ValueError("AI attachments must be inline base64 data.")
            data = f"data:{source['media_type']};base64,{source['data']}"
            if block["type"] == "image":
                blocks.append({"type": "input_image", "image_url": data, "detail": "auto"})
            else:
                # The PDF label is not a path and is never written to the provider's Files API.
                title = block.get("title") or "document"
                filename = title if title.lower().endswith(".pdf") else f"{title}.pdf"
                blocks.append({"type": "input_file", "filename": filename, "file_data": data})
        else:
            raise ValueError(f"Unsupported AI content block: {block['type']}.")
    return blocks


def _usage(response: Any, requested_model: str) -> Usage:
    usage = response.usage
    return Usage(
        model=response.model or requested_model,
        # Cached input and reasoning output are already included in these totals.
        input_tokens=usage.input_tokens if usage else 0,
        output_tokens=usage.output_tokens if usage else 0,
        request_id=response._request_id,
        provider="openai",
    )


def _failed(reason: str, usage: Usage, purpose: str, retry_after: float | None = None) -> AiFailed:
    log.warning(
        "OpenAI gave no usable answer (%s, purpose %s, model %s, request %s)",
        reason,
        purpose,
        usage.model,
        usage.request_id,
    )
    return AiFailed(reason, usage=usage, retry_after=retry_after)


def _api_failure(model: str, purpose: str, exc: openai.APIError) -> AiFailed:
    if isinstance(exc, openai.APITimeoutError):
        reason = "timeout"
    elif isinstance(exc, openai.APIConnectionError):
        reason = "connection"
    elif isinstance(exc, openai.AuthenticationError):
        reason = "bad_api_key"
    elif isinstance(exc, openai.RateLimitError):
        reason = "rate_limited"
    elif isinstance(exc, openai.APIResponseValidationError):
        reason = "bad_output"
    elif isinstance(exc, openai.APIStatusError):
        reason = f"http_{exc.status_code}"
    else:
        reason = "api_error"
    # Upstream messages can echo request content. Never log or persist them.
    return _failed(
        reason,
        Usage(model=model, request_id=getattr(exc, "request_id", None), provider="openai"),
        purpose,
        retry_after(exc),
    )
