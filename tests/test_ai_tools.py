"""The tool loop (core.ai.run_tools) on the real Claude and OpenAI SDKs over fake transports:
what goes out, how lookups run, web search, and the ways it can fail."""

from __future__ import annotations

import httpx2
import pytest
from pydantic import BaseModel, Field

from redlyn.core.ai import (
    LOOKUP_FAILED,
    SEARCHED_ENOUGH,
    AiFailed,
    AiUnavailable,
    Deadline,
    Tool,
    WebSearch,
)
from redlyn.core.claude import FAST_MODEL, SMART_MODEL, Claude, web_search_type
from redlyn.core.openai import SMART_MODEL as OPENAI_SMART
from redlyn.core.openai import OpenAI


class Answer(BaseModel):
    answer: str = Field(description="The answer.")
    pages: list[int] = Field(description="Pages.")


def lookup(seen: list[dict]) -> Tool:
    def run(arguments):
        seen.append(arguments)
        return f"Oil: 5W-30, 6 qt (asked about {arguments['what']})"

    return Tool(
        name="car_profile",
        description="The car.",
        parameters={
            "type": "object",
            "properties": {"what": {"type": "string"}},
            "required": ["what"],
            "additionalProperties": False,
        },
        run=run,
    )


def run(provider, tools, **extra):
    return provider.run_tools(
        **{
            "tier": "smart",
            "system": "Answer about the car.",
            "content": "What oil?",
            "tools": tools,
            "output": Answer,
            "purpose": "manual",
            **extra,
        }
    )


# --- Claude -----------------------------------------------------------------------------------


def test_claude_runs_a_lookup_then_takes_the_answer_tool(fake_claude):
    seen: list[dict] = []
    fake_claude.use_tools(("car_profile", {"what": "oil"}))
    fake_claude.answer_tool({"answer": "5W-30, 6 quarts.", "pages": []})

    result = run(fake_claude, [lookup(seen)], cache_system=True)

    assert result.data.answer == "5W-30, 6 quarts."
    assert seen == [{"what": "oil"}]
    assert result.tools_called == ("car_profile", "answer")
    assert (result.usage.input_tokens, result.usage.output_tokens) == (240, 80)  # both rounds
    first, second = fake_claude.calls
    tools = {tool["name"]: tool for tool in first.body["tools"]}
    assert set(tools) == {"car_profile", "answer"}  # no web_search unless asked
    assert tools["car_profile"]["strict"] is True and tools["answer"]["strict"] is True
    assert tools["answer"]["input_schema"]["required"] == ["answer", "pages"]
    assert "tool_choice" not in first.body  # forced tool use is a 400 on Sonnet 5.5
    assert first.body["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert first.model == SMART_MODEL
    # The second round carries the lookup's result, in order, after the assistant's turn.
    assistant, results = second.body["messages"][1:]
    assert assistant["role"] == "assistant"
    (result_block,) = results["content"]
    assert result_block["type"] == "tool_result"
    assert result_block["content"].startswith("Oil: 5W-30")
    assert "is_error" not in result_block


def test_claude_web_search_is_limited_and_its_results_are_kept(fake_claude):
    fake_claude.answer_tool(
        {"answer": "See the manual.", "pages": []},
        searches={"impala manual": [("https://www.chevrolet.com/m.pdf", "2014 Impala")]},
    )

    result = run(
        fake_claude, [], web_search=WebSearch(max_uses=2, allowed_domains=("chevrolet.com",))
    )

    (search,) = [t for t in fake_claude.calls[0].body["tools"] if t["name"] == "web_search"]
    assert search == {
        "type": "web_search_20260209",
        "name": "web_search",
        "max_uses": 2,
        "allowed_domains": ["chevrolet.com"],
    }
    assert result.searched
    assert result.found_url("https://www.chevrolet.com/m.pdf").title == "2014 Impala"
    assert result.found_url("https://example.com/m.pdf") is None


def test_web_search_version_follows_the_model():
    assert web_search_type(SMART_MODEL) == "web_search_20260209"
    assert web_search_type("claude-opus-5-5") == "web_search_20260209"
    assert web_search_type(FAST_MODEL) == "web_search_20250305"  # Haiku-class takes the basic one


def test_claude_a_failing_lookup_is_told_not_raised(fake_claude):
    def broken(_arguments):
        raise RuntimeError("database is gone")

    tool = Tool("car_profile", "The car.", lookup([]).parameters, broken)
    fake_claude.use_tools(("car_profile", {"what": "oil"}), ("no_such_tool", {}))
    fake_claude.answer_tool({"answer": "Not sure.", "pages": []})

    run(fake_claude, [tool])

    results = fake_claude.calls[1].body["messages"][-1]["content"]
    assert [r["is_error"] for r in results] == [True, True]
    assert results[0]["content"] == LOOKUP_FAILED  # never the exception's words
    assert "database" not in str(results)


def test_claude_a_paused_search_is_sent_back_as_it_is(fake_claude):
    fake_claude.use_tools(
        searches={"q": [("https://www.tesla.com/a.pdf", "Manual")]}, stop_reason="pause_turn"
    )
    fake_claude.answer_tool({"answer": "Done.", "pages": []})

    result = run(fake_claude, [], web_search=WebSearch())

    second = fake_claude.calls[1].body["messages"]
    assert [m["role"] for m in second] == ["user", "assistant"]  # no "continue" added
    assert result.found_url("https://www.tesla.com/a.pdf") is not None


def test_claude_json_text_counts_as_the_answer(fake_claude):
    fake_claude.reply({"answer": "5W-30.", "pages": [3]})
    assert run(fake_claude, []).data.pages == [3]
    assert len(fake_claude.calls) == 1


def test_claude_is_nudged_once_then_it_fails(fake_claude):
    fake_claude.reply_text("I think it's 5W-30.")
    fake_claude.reply_text("Still just text.")
    with pytest.raises(AiFailed) as failed:
        run(fake_claude, [])
    assert failed.value.reason == "bad_output"
    assert failed.value.usage.input_tokens == 240  # both rounds billed
    nudge = fake_claude.calls[1].body["messages"][-1]
    assert nudge["role"] == "user" and "answer tool" in nudge["content"][0]["text"]


def test_claude_stops_after_max_rounds(fake_claude):
    for _ in range(2):
        fake_claude.use_tools(("car_profile", {"what": "oil"}))
    with pytest.raises(AiFailed) as failed:
        run(fake_claude, [lookup([])], max_rounds=2)
    assert failed.value.reason == "truncated"


def test_claude_refusal_and_bad_answer_fail(fake_claude):
    fake_claude.refuse("cyber")
    with pytest.raises(AiFailed) as refused:
        run(fake_claude, [])
    assert refused.value.reason == "refused:cyber"
    fake_claude.answer_tool({"answer": "no pages field"})
    with pytest.raises(AiFailed) as bad:
        run(fake_claude, [])
    assert bad.value.reason == "bad_output"


def test_claude_api_error_keeps_the_rounds_already_billed(fake_claude):
    fake_claude.use_tools(("car_profile", {"what": "oil"}))
    fake_claude.fail(529)
    with pytest.raises(AiFailed) as failed:
        run(fake_claude, [lookup([])])
    assert failed.value.reason == "http_529"
    assert failed.value.usage.input_tokens == 120


def test_no_key_is_unavailable():
    with pytest.raises(AiUnavailable):
        run(Claude(None), [])
    with pytest.raises(AiUnavailable):
        run(OpenAI(None), [])


# --- OpenAI -----------------------------------------------------------------------------------


def test_openai_runs_a_function_then_reads_the_json_answer(fake_openai):
    seen: list[dict] = []
    fake_openai.call_functions(("car_profile", {"what": "oil"}), searched=True)
    fake_openai.reply_cited(
        {"answer": "5W-30.", "pages": []}, [("https://www.chevrolet.com/m.pdf", "Manual")]
    )

    result = run(fake_openai, [lookup(seen)], web_search=WebSearch(allowed_domains=("gm.com",)))

    assert result.data.answer == "5W-30."
    assert seen == [{"what": "oil"}]
    assert result.searched
    assert result.found_url("https://www.chevrolet.com/m.pdf").title == "Manual"
    assert (result.usage.input_tokens, result.usage.provider) == (240, "openai")
    first, second = fake_openai.calls
    assert first.model == OPENAI_SMART == "gpt-6.2-sol"
    assert first.body["store"] is False
    assert first.body["include"] == [
        "reasoning.encrypted_content",
        "web_search_call.action.sources",
    ]
    assert first.body["text"]["format"]["strict"] is True
    function, search = first.body["tools"]
    assert (function["type"], function["name"], function["strict"]) == (
        "function",
        "car_profile",
        True,
    )
    assert search == {"type": "web_search", "filters": {"allowed_domains": ["gm.com"]}}
    # Round two sends the whole conversation back, reasoning included, then the result.
    types = [item.get("type") for item in second.body["input"]]
    assert types == [None, "reasoning", "web_search_call", "function_call", "function_call_output"]
    output = second.body["input"][-1]
    assert output["call_id"] == "call_1_0" and output["output"].startswith("Oil: 5W-30")


def test_openai_bad_json_and_empty_fail(fake_openai):
    fake_openai.reply_text("not json")
    with pytest.raises(AiFailed) as bad:
        run(fake_openai, [])
    assert bad.value.reason == "bad_output"
    fake_openai.respond(content=[])
    with pytest.raises(AiFailed) as empty:
        run(fake_openai, [])
    assert empty.value.reason == "empty"


def test_openai_keeps_every_page_a_search_read(fake_openai):
    def respond(call, request):
        return fake_openai._response(
            call.model,
            output=[
                {
                    "id": "ws_1",
                    "type": "web_search_call",
                    "status": "completed",
                    "action": {
                        "type": "search",
                        "query": "impala manual",
                        "sources": [{"type": "url", "url": "https://www.chevrolet.com/m.pdf"}],
                    },
                },
                {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {
                            "type": "output_text",
                            "text": '{"answer": "x", "pages": []}',
                            "annotations": [],
                        }
                    ],
                },
            ],
        )

    fake_openai._queue.append(respond)
    result = run(fake_openai, [], web_search=WebSearch())
    assert result.found_url("https://www.chevrolet.com/m.pdf") is not None, "no citation needed"


def test_claude_is_told_when_its_searches_are_spent(fake_claude):
    seen: list[dict] = []
    fake_claude.use_tools(
        ("car_profile", {"what": "oil"}),
        searches={
            "a": [("https://www.chevrolet.com/1", "1")],
            "b": [("https://www.chevrolet.com/2", "2")],
        },
    )
    fake_claude.answer_tool({"answer": "Done.", "pages": []})
    run(fake_claude, [lookup(seen)], web_search=WebSearch(max_uses=2))
    last = fake_claude.calls[1].body["messages"][-1]["content"]
    assert [block["type"] for block in last] == ["tool_result", "text"]
    assert last[-1]["text"] == SEARCHED_ENOUGH


def test_a_deadline_stops_new_rounds(fake_claude):
    fake_claude.use_tools(("car_profile", {"what": "oil"}))
    with pytest.raises(AiFailed) as failed:
        run(fake_claude, [lookup([])], deadline=0)
    assert failed.value.reason == "timeout"
    assert fake_claude.calls == [] and fake_claude.pending == 1  # no round started
    fake_claude._queue.clear()
    assert Deadline(None).round_timeout(30) == 30
    assert Deadline(100).round_timeout(30) == 30


def test_openai_holds_the_search_budget_in_each_request(fake_openai):
    def searched_twice_then_called(call, request):
        output = [
            {"id": f"ws_{n}", "type": "web_search_call", "status": "completed",
             "action": {"type": "search", "query": "q"}}
            for n in range(2)
        ] + [
            {"id": "fc_1", "type": "function_call", "call_id": "call_1", "name": "car_profile",
             "arguments": '{"what": "oil"}', "status": "completed"},
        ]  # fmt: skip
        return fake_openai._response(call.model, output=output)

    fake_openai._queue.append(searched_twice_then_called)
    fake_openai.reply({"answer": "x", "pages": []})
    run(fake_openai, [lookup([])], web_search=WebSearch(max_uses=2))
    first, second = fake_openai.calls
    assert first.body["max_tool_calls"] == 2
    assert {t["type"] for t in first.body["tools"]} == {"function", "web_search"}
    assert "max_tool_calls" not in second.body, "spent: no search offered"
    assert {t["type"] for t in second.body["tools"]} == {"function"}


def test_claude_sends_a_fallback_turn_back_as_it_came(fake_claude):
    def fell_back_then_called(call, request):
        content = [
            {"type": "text", "text": "partial"},
            {"type": "fallback", "from": {"model": call.model}, "to": {"model": "claude-sonnet-5"},
             "trigger": {"type": "refusal", "category": "cyber"}},
            {"type": "tool_use", "id": "toolu_1", "name": "car_profile", "input": {"what": "oil"}},
        ]  # fmt: skip
        return fake_claude._message("claude-sonnet-5", content, stop_reason="tool_use")

    seen: list[dict] = []
    fake_claude._queue.append(fell_back_then_called)
    fake_claude.answer_tool({"answer": "x", "pages": []})
    run(fake_claude, [lookup(seen)])
    assert seen == [{"what": "oil"}]
    assistant = fake_claude.calls[1].body["messages"][1]
    assert [b["type"] for b in assistant["content"]] == ["text", "fallback", "tool_use"]


def test_vins_are_taken_out_of_log_lines(caplog):
    import logging

    from redlyn.core.http import keep_vins_out_of_logs

    keep_vins_out_of_logs()
    with caplog.at_level(logging.INFO):
        logging.getLogger("httpx2").info(
            "HTTP Request: GET %s",
            "https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/1G1105S30KU000000",
        )
        logging.getLogger("uvicorn.access").info(
            '"GET /api/garage/vin/1G1105S30KU000000 HTTP/1.1" 200'
        )
        # httpx logs the request's URL object itself, not a string.
        logging.getLogger("httpx").info(
            'HTTP Request: %s %s "%s %d %s"',
            "GET",
            httpx2.URL("https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/1G1105S30KU000000"),
            "HTTP/1.1",
            200,
            "OK",
        )
        # uvicorn's access line keeps its arguments, numbers as numbers.
        logging.getLogger("uvicorn.access").info(
            '%s - "%s %s HTTP/%s" %d',
            "127.0.0.1",
            "GET",
            "/api/garage/vin/1G1105S30KU000000",
            "1.1",
            200,
        )
    text = caplog.text
    assert "1G1105S30KU000000" not in text and text.count("<VIN>") == 4
    assert '" 200' in text
