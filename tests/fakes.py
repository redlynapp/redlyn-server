"""Stand-ins for the outside world, so no test ever calls Claude, OpenAI, NHTSA or Resend.

They run the server's real client code over an httpx2.MockTransport, so request building, error
handling and parsing are exercised exactly as in production. The conftest fixtures `fake_claude`,
`fake_openai` and `fake_http` are wired into every app `make_client` builds, and fail the test
at teardown if anything called out without a reply ready.
"""

from __future__ import annotations

import itertools
import json
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import anthropic
import httpx2
import openai

from redlyn.core.claude import Claude
from redlyn.core.http import Http
from redlyn.core.openai import OpenAI

# --- Claude ---------------------------------------------------------------------------------


@dataclass
class ClaudeCall:
    """One request the server sent to Claude, as JSON."""

    body: dict[str, Any]
    headers: Mapping[str, str]

    @property
    def model(self) -> str:
        return self.body["model"]

    @property
    def system(self) -> str:
        system = self.body.get("system", "")
        if isinstance(system, str):
            return system
        return "".join(block.get("text", "") for block in system)

    @property
    def blocks(self) -> list[dict[str, Any]]:
        """The user turn's content blocks."""
        return self.body["messages"][0]["content"]

    @property
    def text(self) -> str:
        """The user turn's text, joined."""
        return "".join(block.get("text", "") for block in self.blocks if block["type"] == "text")

    @property
    def block_types(self) -> list[str]:
        return [block["type"] for block in self.blocks]

    @property
    def effort(self) -> str | None:
        return self.body.get("output_config", {}).get("effort")

    @property
    def schema(self) -> dict[str, Any]:
        return self.body["output_config"]["format"]["schema"]

    @property
    def betas(self) -> list[str]:
        raw = self.headers.get("anthropic-beta", "")
        return [beta.strip() for beta in raw.split(",") if beta.strip()]


Responder = Callable[[ClaudeCall, httpx2.Request], httpx2.Response]


class FakeClaude(Claude):
    """A real Claude client whose requests get canned replies instead of reaching the API.

    Queue what Claude says, in call order:
        fake_claude.reply({"tag": "business", "confidence": 0.92, "reason": "..."})
        fake_claude.reply_after_fallback({...})  # the model declined, a substitute answered
        fake_claude.refuse("general_harms")      # stop_reason "refusal"      -> AiFailed
        fake_claude.truncate()                   # ran out of max_tokens      -> AiFailed
        fake_claude.reply_text("not json")       # not the asked-for schema   -> AiFailed
        fake_claude.fail(529)                    # an API error status        -> AiFailed
        fake_claude.timeout()                    # the request times out      -> AiFailed
    Or answer every call from a function (e.g. background sorting of many trips):
        fake_claude.answer_with(lambda call: {"tag": "personal", ...})
    Then look at fake_claude.calls (ClaudeCall: .model, .system, .text, .block_types, .effort,
    .schema, .betas, .body). A call with nothing queued gets a 500 and fails the test at teardown.
    """

    def __init__(self) -> None:
        self.calls: list[ClaudeCall] = []
        self.unexpected: list[ClaudeCall] = []
        self._queue: deque[Responder] = deque()
        self._answer: Callable[[ClaudeCall], Mapping[str, Any]] | None = None
        self._ids = itertools.count(1)
        self.keys_built: list[str] = []
        self.key_answer: int = 200  # what the provider says to GET /v1/models (a key check)
        super().__init__(
            "sk-ant-fake-key-for-tests",
            max_retries=0,
            base_url="https://api.anthropic.test",
            http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(self._handle)),
        )

    # Queueing replies

    def reply(
        self,
        data: Mapping[str, Any],
        *,
        model: str | None = None,
        input_tokens: int = 120,
        output_tokens: int = 40,
    ) -> None:
        """Claude answers with this JSON. `model` defaults to the model that was asked."""
        self.reply_text(
            json.dumps(data), model=model, input_tokens=input_tokens, output_tokens=output_tokens
        )

    def reply_text(
        self,
        text: str,
        *,
        model: str | None = None,
        input_tokens: int = 120,
        output_tokens: int = 40,
    ) -> None:
        def respond(call: ClaudeCall, request: httpx2.Request) -> httpx2.Response:
            content = [{"type": "thinking", "thinking": "", "signature": "fake"}, _text(text)]
            return self._message(model or call.model, content, usage=(input_tokens, output_tokens))

        self._queue.append(respond)

    def use_tools(
        self,
        *calls: tuple[str, Mapping[str, Any]],
        searches: Mapping[str, list[tuple[str, str]]] | None = None,
        stop_reason: str = "tool_use",
    ) -> None:
        """Claude calls these client tools in one turn (name, input). `searches` maps a query to
        the (url, title) results Anthropic's web search returned in the same turn. The answer
        tool is just another name here: use answer_tool() for it."""

        def respond(call: ClaudeCall, request: httpx2.Request) -> httpx2.Response:
            content: list[dict[str, Any]] = [
                {"type": "thinking", "thinking": "", "signature": "fake"}
            ]
            for query, results in (searches or {}).items():
                use_id = f"srvtoolu_{next(self._ids)}"
                content.append(
                    {
                        "type": "server_tool_use",
                        "id": use_id,
                        "name": "web_search",
                        "input": {"query": query},
                    }
                )
                content.append(
                    {
                        "type": "web_search_tool_result",
                        "tool_use_id": use_id,
                        "content": [
                            {
                                "type": "web_search_result",
                                "url": url,
                                "title": title,
                                "encrypted_content": "fake",
                                "page_age": None,
                            }
                            for url, title in results
                        ],
                    }
                )
            for name, arguments in calls:
                content.append(
                    {
                        "type": "tool_use",
                        "id": f"toolu_{next(self._ids)}",
                        "name": name,
                        "input": dict(arguments),
                    }
                )
            return self._message(call.model, content, stop_reason=stop_reason)

        self._queue.append(respond)

    def answer_tool(
        self,
        data: Mapping[str, Any],
        *,
        searches: Mapping[str, list[tuple[str, str]]] | None = None,
    ) -> None:
        """Claude finishes by calling the answer tool (core.ai.ANSWER_TOOL) with this input."""
        self.use_tools(("answer", data), searches=searches)

    def reply_after_fallback(
        self, data: Mapping[str, Any], *, to_model: str = "claude-sonnet-5"
    ) -> None:
        """The asked model starts, declines, and the API's fallback model answers."""

        def respond(call: ClaudeCall, request: httpx2.Request) -> httpx2.Response:
            content = [
                _text('{"partial": '),
                {
                    "type": "fallback",
                    "from": {"model": call.model},
                    "to": {"model": to_model},
                    "trigger": {"type": "refusal", "category": "cyber"},
                },
                _text(json.dumps(data)),
            ]
            return self._message(to_model, content)

        self._queue.append(respond)

    def refuse(self, category: str | None = "general_harms") -> None:
        def respond(call: ClaudeCall, request: httpx2.Request) -> httpx2.Response:
            details = {"type": "refusal", "category": category, "explanation": None}
            return self._message(call.model, [], stop_reason="refusal", stop_details=details)

        self._queue.append(respond)

    def truncate(self) -> None:
        def respond(call: ClaudeCall, request: httpx2.Request) -> httpx2.Response:
            return self._message(call.model, [_text('{"tag": "busi')], stop_reason="max_tokens")

        self._queue.append(respond)

    def fail(self, status: int = 529, *, retryable: bool = False) -> None:
        """An API error. `retryable=True` lets the SDK's retries kick in (with no wait)."""
        error_type = {
            400: "invalid_request_error",
            401: "authentication_error",
            429: "rate_limit_error",
            529: "overloaded_error",
        }.get(status, "api_error")

        def respond(call: ClaudeCall, request: httpx2.Request) -> httpx2.Response:
            headers = {"request-id": self._request_id()}
            if retryable:
                headers["retry-after-ms"] = "1"
            else:
                headers["x-should-retry"] = "false"
            body = {"type": "error", "error": {"type": error_type, "message": f"fake {status}"}}
            return httpx2.Response(status, json=body, headers=headers)

        self._queue.append(respond)

    def timeout(self) -> None:
        def respond(call: ClaudeCall, request: httpx2.Request) -> httpx2.Response:
            raise httpx2.ReadTimeout("fake timeout", request=request)

        self._queue.append(respond)

    def answer_with(self, answer: Callable[[ClaudeCall], Mapping[str, Any]] | None) -> None:
        """Answer every call that has nothing queued with answer(call). None turns it off."""
        self._answer = answer

    @property
    def pending(self) -> int:
        """Replies queued but not used yet."""
        return len(self._queue)

    def with_key(self, key: str) -> Claude:
        """The real client on someone's own key, answered by this fake."""
        return Claude(
            key,
            max_retries=0,
            base_url="https://api.anthropic.test",
            http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(self._handle)),
        )

    # The transport

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET" and request.url.path == "/v1/models":
            if self.key_answer == 401:
                body = {"type": "error", "error": {"type": "authentication_error", "message": "x"}}
                return httpx2.Response(401, json=body, headers={"x-should-retry": "false"})
            if self.key_answer != 200:
                body = {"type": "error", "error": {"type": "api_error", "message": "x"}}
                return httpx2.Response(
                    self.key_answer, json=body, headers={"x-should-retry": "false"}
                )
            return httpx2.Response(
                200, json={"data": [], "has_more": False, "first_id": None, "last_id": None}
            )
        call = ClaudeCall(body=json.loads(request.content or b"{}"), headers=dict(request.headers))
        self.calls.append(call)
        if request.method == "POST" and request.url.path == "/v1/messages":
            if self._queue:
                return self._queue.popleft()(call, request)
            if self._answer is not None:
                content = [_text(json.dumps(self._answer(call)))]
                return self._message(call.model, content)
        self.unexpected.append(call)
        body = {"type": "error", "error": {"type": "api_error", "message": "unexpected call"}}
        return httpx2.Response(500, json=body, headers={"x-should-retry": "false"})

    def _message(
        self,
        model: str,
        content: list[dict[str, Any]],
        *,
        stop_reason: str = "end_turn",
        stop_details: dict[str, Any] | None = None,
        usage: tuple[int, int] = (120, 40),
    ) -> httpx2.Response:
        n = next(self._ids)
        body = {
            "id": f"msg_fake_{n}",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "stop_details": stop_details,
            "usage": {"input_tokens": usage[0], "output_tokens": usage[1]},
        }
        return httpx2.Response(200, json=body, headers={"request-id": f"req_fake_{n}"})

    def _request_id(self) -> str:
        return f"req_fake_{next(self._ids)}"


def _text(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


# --- Other HTTP -----------------------------------------------------------------------------


@dataclass
class _Route:
    method: str
    url: str
    params: dict[str, str] | None
    respond: Callable[[httpx2.Request], httpx2.Response]


class FakeHttp(Http):
    """Outbound HTTP for tests. Register replies by method and URL; any other request fails.

        fake_http.add("GET", "https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/7SAY...",
                      json={"Results": [...]})
        fake_http.add("POST", "https://api.resend.com/emails", status=500, json={...})
        fake_http.add("GET", url, error=httpx2.ConnectTimeout)      # network trouble
        fake_http.add("GET", url, handler=lambda request: httpx2.Response(200, json=...))

    A URL matches without its query string unless you pass `params`, which must then equal the
    request's query exactly. The newest matching route wins, so a test can override a default.
    fake_http.requests holds every request (httpx2.Request: .method, .url, .headers, .content).
    """

    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []
        self.unexpected: list[httpx2.Request] = []
        self._routes: list[_Route] = []
        super().__init__(transport=httpx2.MockTransport(self._handle))

    def add(
        self,
        method: str,
        url: str,
        *,
        json: Any = None,
        text: str | None = None,
        status: int = 200,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, str] | None = None,
        error: type[httpx2.TransportError] | httpx2.TransportError | None = None,
        handler: Callable[[httpx2.Request], httpx2.Response] | None = None,
    ) -> None:
        def respond(request: httpx2.Request) -> httpx2.Response:
            if error is not None:
                raise error("fake failure", request=request) if isinstance(error, type) else error
            if handler is not None:
                return handler(request)
            if text is not None:
                return httpx2.Response(status, text=text, headers=headers)
            return httpx2.Response(status, json=json, headers=headers)

        self._routes.append(
            _Route(method.upper(), _base(url), dict(params) if params else None, respond)
        )

    def vpic_models(self, make: str, year: int | None, *names: str) -> None:
        """vPIC's model list for a make (a maker key, "tesla") and year, as public_vehicle asks."""
        from urllib.parse import quote

        url = (
            f"https://vpic.nhtsa.dot.gov/api/vehicles/GetModelsForMakeYear/make/{quote(make)}"
            f"/modelyear/{year}"
            if year
            else f"https://vpic.nhtsa.dot.gov/api/vehicles/GetModelsForMake/{quote(make)}"
        )
        rows = [{"Make_Name": make.upper(), "Model_Name": name} for name in names]
        self.add("GET", url, json={"Count": len(rows), "Results": rows})

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        query = dict(request.url.params)
        for route in reversed(self._routes):
            if route.method != request.method or route.url != _base(str(request.url)):
                continue
            if route.params is not None and route.params != query:
                continue
            return route.respond(request)
        self.unexpected.append(request)
        raise AssertionError(f"Unexpected outbound request: {request.method} {request.url}")


def _base(url: str) -> str:
    return str(httpx2.URL(url).copy_with(query=None))


class FakeApns:
    """APNs replies over the existing FakeHttp; even JWT signing is the production path."""

    def __init__(self, http: FakeHttp) -> None:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        self.http = http
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.env = {
            "APNS_KEY_P8": self.key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ).decode(),
            "APNS_KEY_ID": "TESTKEY123",
            "APNS_TEAM_ID": "TESTTEAM12",
        }

    def add(self, token: str, environment: str = "sandbox", **kwargs: Any) -> None:
        from redlyn.push.apns import HOSTS

        self.http.add("POST", f"{HOSTS[environment]}/3/device/{token}", **kwargs)

    @property
    def requests(self) -> list[httpx2.Request]:
        return [r for r in self.http.requests if r.url.path.startswith("/3/device/")]


# --- Tesla (the same FakeHttp transport; no live vehicle or auth calls) -----------------------


class FakeTesla:
    VIN = "7SAYGDEE1PF000000"
    FLEET = "https://fleet-api.prd.na.vn.cloud.tesla.com"
    TOKEN = "https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3/token"

    def __init__(self, http: FakeHttp) -> None:
        self.http = http
        self.generation = 0
        self.tokens: list[dict[str, str]] = []
        self.inventory = [{"vin": self.VIN, "display_name": "Model Y", "state": "asleep"}]
        http.add("POST", self.TOKEN, handler=self._token)
        http.add(
            "GET",
            self.FLEET + "/api/1/vehicles",
            handler=lambda r: httpx2.Response(
                200,
                json={"response": self.inventory, "count": len(self.inventory)},
            ),
        )

    def _token(self, request: httpx2.Request) -> httpx2.Response:
        from urllib.parse import parse_qs

        self.tokens.append({k: v[0] for k, v in parse_qs(request.content.decode()).items()})
        self.generation += 1
        return httpx2.Response(
            200,
            json={
                "access_token": f"fake-tesla-access-{self.generation}",
                "refresh_token": f"fake-tesla-refresh-{self.generation}",
                "expires_in": 3600,
                "token_type": "Bearer",
                "scope": "openid offline_access vehicle_device_data",
            },
        )

    def state(self, value: str, vin: str | None = None) -> None:
        self.http.add(
            "GET",
            self.FLEET + "/api/1/vehicles/" + (vin or self.VIN),
            json={"response": {"state": value}},
        )

    def reading(self, *, odometer=12345.6, timestamp=None, vin: str | None = None) -> None:
        self.http.add(
            "GET",
            self.FLEET + "/api/1/vehicles/" + (vin or self.VIN) + "/vehicle_data",
            json={
                "response": {
                    "vehicle_state": {"odometer": odometer, "timestamp": timestamp},
                    "charge_state": {"battery_level": 72, "charging_state": "Disconnected"},
                    "drive_state": {"latitude": 1.0},  # must never be persisted
                }
            },
        )


# --- OpenAI ---------------------------------------------------------------------------------


@dataclass
class OpenAICall:
    body: dict[str, Any]
    headers: Mapping[str, str]
    timeout: Mapping[str, float]

    @property
    def model(self) -> str:
        return self.body["model"]

    @property
    def system(self) -> str:
        return self.body["instructions"]

    @property
    def blocks(self) -> list[dict[str, Any]]:
        return self.body["input"][0]["content"]

    @property
    def text(self) -> str:
        return "".join(b.get("text", "") for b in self.blocks if b["type"] == "input_text")

    @property
    def schema(self) -> dict[str, Any]:
        return self.body["text"]["format"]["schema"]

    @property
    def effort(self) -> str:
        return self.body["reasoning"]["effort"]


class FakeOpenAI(OpenAI):
    """Real SDK and adapter over MockTransport, just like FakeClaude. No network calls."""

    def __init__(self, **kwargs) -> None:
        self.calls: list[OpenAICall] = []
        self.unexpected: list[OpenAICall] = []
        self._queue: deque[Callable[[OpenAICall, httpx2.Request], httpx2.Response]] = deque()
        self._answer: Callable[[OpenAICall], Mapping[str, Any]] | None = None
        self._ids = itertools.count(1)
        self.keys_built: list[str] = []
        self.key_answer: int = 200  # what the provider says to GET /v1/models (a key check)
        super().__init__(
            "openai-fake-key-for-tests",
            max_retries=0,
            base_url="https://api.openai.test/v1",
            http_client=openai.DefaultHttpxClient(transport=httpx2.MockTransport(self._handle)),
            **kwargs,
        )

    def with_key(self, key: str) -> OpenAI:
        """The real client on someone's own key, answered by this fake."""
        return OpenAI(
            key,
            max_retries=0,
            base_url="https://api.openai.test/v1",
            http_client=openai.DefaultHttpxClient(transport=httpx2.MockTransport(self._handle)),
        )

    def reply(self, data: Mapping[str, Any], **kwargs) -> None:
        self.reply_text(json.dumps(data), **kwargs)

    def reply_text(self, text: str, **kwargs) -> None:
        self.respond(content=[{"type": "output_text", "text": text, "annotations": []}], **kwargs)

    def call_functions(self, *calls: tuple[str, Mapping[str, Any]], searched: bool = False) -> None:
        """The model calls these function tools (name, arguments), and maybe searched first."""

        def respond(call, request):
            n = next(self._ids)
            output: list[dict[str, Any]] = [
                {
                    "id": f"rs_{n}",
                    "type": "reasoning",
                    "summary": [],
                    "encrypted_content": "fake-encrypted",
                }
            ]
            if searched:
                output.append(
                    {
                        "id": f"ws_{n}",
                        "type": "web_search_call",
                        "status": "completed",
                        "action": {"type": "search", "query": "fake"},
                    }
                )
            for index, (name, arguments) in enumerate(calls):
                output.append(
                    {
                        "id": f"fc_{n}_{index}",
                        "type": "function_call",
                        "call_id": f"call_{n}_{index}",
                        "name": name,
                        "arguments": json.dumps(dict(arguments)),
                        "status": "completed",
                    }
                )
            return self._response(call.model, output=output)

        self._queue.append(respond)

    def reply_cited(self, data: Mapping[str, Any], citations: list[tuple[str, str]]) -> None:
        """The JSON answer, with url_citation annotations for (url, title) pages it cites."""
        annotations = [
            {"type": "url_citation", "url": url, "title": title, "start_index": 0, "end_index": 1}
            for url, title in citations
        ]
        self.respond(
            content=[{"type": "output_text", "text": json.dumps(data), "annotations": annotations}]
        )

    def refuse(self) -> None:
        self.respond(content=[{"type": "refusal", "refusal": "fake refusal"}])

    def truncate(self) -> None:
        self.respond(status="incomplete", incomplete_details={"reason": "max_output_tokens"})

    def respond(self, **kwargs) -> None:
        """Queue a Responses body, including incomplete/failed responses with billed usage."""
        self._queue.append(lambda call, request: self._response(call.model, **kwargs))

    def fail(self, status: int = 500, *, retryable: bool = False, message="fake error") -> None:
        headers = {"x-request-id": "req_openai_error"}
        headers.update({"retry-after-ms": "1"} if retryable else {"x-should-retry": "false"})
        self._queue.append(
            lambda call, request: httpx2.Response(
                status, json={"error": {"message": message, "type": "api_error"}}, headers=headers
            )
        )

    def timeout(self) -> None:
        self.transport_error(httpx2.ReadTimeout)

    def transport_error(self, error: type[httpx2.TransportError]) -> None:
        def respond(call, request):
            raise error("fake transport failure", request=request)

        self._queue.append(respond)

    def answer_with(self, answer: Callable[[OpenAICall], Mapping[str, Any]]) -> None:
        self._answer = answer

    @property
    def pending(self) -> int:
        return len(self._queue)

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET" and request.url.path == "/v1/models":
            if self.key_answer != 200:
                body = {"error": {"message": "x", "type": "invalid_request_error"}}
                return httpx2.Response(
                    self.key_answer, json=body, headers={"x-should-retry": "false"}
                )
            return httpx2.Response(200, json={"object": "list", "data": []})
        call = OpenAICall(
            json.loads(request.content),
            dict(request.headers),
            request.extensions.get("timeout", {}),
        )
        self.calls.append(call)
        if request.method == "POST" and request.url.path == "/v1/responses":
            if self._queue:
                return self._queue.popleft()(call, request)
            if self._answer:
                return self._response(
                    call.model,
                    content=[
                        {
                            "type": "output_text",
                            "text": json.dumps(self._answer(call)),
                            "annotations": [],
                        }
                    ],
                )
        self.unexpected.append(call)
        return httpx2.Response(
            500,
            json={"error": {"type": "api_error", "message": "unexpected call"}},
            headers={"x-should-retry": "false"},
        )

    def _response(
        self,
        requested_model: str,
        *,
        model: str | None = None,
        content: list[dict[str, Any]] | None = None,
        input_tokens: int = 120,
        output_tokens: int = 40,
        **overrides,
    ) -> httpx2.Response:
        n = next(self._ids)
        output = overrides.pop("output", None)
        body = {
            "id": f"resp_fake_{n}",
            "object": "response",
            "created_at": 1793232000,
            "status": "completed",
            "model": model or requested_model,
            "error": None,
            "incomplete_details": None,
            "output": output
            or [
                {
                    "id": f"msg_{n}",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": content or [],
                }
            ],
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": input_tokens + output_tokens,
                "input_tokens_details": {"cached_tokens": 20},
                "output_tokens_details": {"reasoning_tokens": 10},
            },
            **overrides,
        }
        return httpx2.Response(200, json=body, headers={"x-request-id": f"req_openai_{n}"})
