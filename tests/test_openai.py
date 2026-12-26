"""Real OpenAI SDK over a fake transport: requests, validation, usage and failures."""

from __future__ import annotations

import base64
from typing import Literal

import httpx2
import pytest
from fakes import FakeOpenAI
from pydantic import BaseModel, Field

from redlyn.core.ai import AiFailed, AiUnavailable, image_block, pdf_block, text_block
from redlyn.core.openai import FAST_MODEL, SMART_MODEL, OpenAI


class Sort(BaseModel):
    tag: Literal["business", "commute", "personal"]
    confidence: float = Field(ge=0, le=1)
    reason: str


ANSWER = {"tag": "business", "confidence": 0.93, "reason": "A client visit."}


def ask(provider, **overrides):
    return provider.complete_json(
        **{
            "tier": "fast",
            "system": "Classify the drive.",
            "content": "Home to client",
            "output": Sort,
            "purpose": "sort",
            **overrides,
        }
    )


def test_no_key_does_not_use_sdk_environment_key():
    provider = OpenAI(None)
    assert not provider.enabled
    with pytest.raises(AiUnavailable):
        ask(provider)
    provider.close()


@pytest.mark.parametrize(
    "tier,model,effort,tokens",
    [
        ("fast", FAST_MODEL, "low", 4096),
        ("smart", SMART_MODEL, "medium", 16000),
    ],
)
def test_structured_request_and_usage(fake_openai, tier, model, effort, tokens):
    fake_openai.reply(ANSWER, model="returned-model", input_tokens=310, output_tokens=55)
    result = ask(fake_openai, tier=tier, cache_system=True)
    call = fake_openai.calls[0]
    assert (call.model, call.effort, call.body["max_output_tokens"]) == (model, effort, tokens)
    assert call.body["store"] is False
    assert call.body["text"]["format"]["strict"] is True
    assert call.schema["additionalProperties"] is False
    assert set(call.schema["required"]) == {"tag", "confidence", "reason"}
    assert call.schema["properties"]["tag"]["enum"] == ["business", "commute", "personal"]
    assert "cache_control" not in str(call.body) and "temperature" not in call.body
    assert (result.data.tag, result.model) == ("business", "returned-model")
    # Cached and reasoning counts are subsets, never added twice.
    assert (result.usage.input_tokens, result.usage.output_tokens) == (310, 55)
    assert result.usage.provider == "openai"
    assert result.usage.request_id == "req_openai_1"


def test_nullable_nested_schema(fake_openai):
    class Line(BaseModel):
        label: str
        amount: float | None = None

    class Receipt(BaseModel):
        lines: list[Line]
        station: str | None = None

    fake_openai.reply({"lines": [{"label": "fuel", "amount": None}], "station": None})
    result = ask(fake_openai, output=Receipt)
    schema = fake_openai.calls[0].schema
    assert set(schema["required"]) == {"lines", "station"}
    assert schema["$defs"]["Line"]["additionalProperties"] is False
    assert set(schema["$defs"]["Line"]["required"]) == {"label", "amount"}
    assert result.data.lines[0].amount is None


def test_images_pdfs_and_text_are_translated_in_order(fake_openai):
    fake_openai.reply(ANSWER)
    ask(
        fake_openai,
        content=[
            text_block("Read these"),
            image_block(b"photo", "image/jpeg"),
            pdf_block(b"pdf", title="Receipt"),
        ],
    )
    blocks = fake_openai.calls[0].blocks
    assert [b["type"] for b in blocks] == ["input_text", "input_image", "input_file"]
    assert blocks[0]["text"] == "Read these"
    assert blocks[1]["image_url"] == "data:image/jpeg;base64," + base64.b64encode(b"photo").decode()
    assert (
        blocks[2]["file_data"] == "data:application/pdf;base64," + base64.b64encode(b"pdf").decode()
    )
    assert blocks[2]["filename"] == "Receipt.pdf"


def test_model_and_per_call_overrides():
    provider = FakeOpenAI(fast_model="fast-override", smart_model="smart-override")
    try:
        for tier, model in [("fast", "fast-override"), ("smart", "smart-override")]:
            provider.reply(ANSWER)
            ask(provider, tier=tier, effort="high", max_tokens=800, timeout=3, max_retries=0)
            call = provider.calls[-1]
            assert (call.model, call.effort, call.body["max_output_tokens"]) == (model, "high", 800)
            assert call.timeout["read"] == 3
    finally:
        provider.close()


@pytest.mark.parametrize(
    "trouble,reason",
    [
        ("refuse", "refused"),
        ("truncate", "truncated"),
        ("empty", "empty"),
        ("json", "bad_output"),
        ("bounds", "bad_output"),
        ("filter", "refused"),
        ("failed", "rate_limited"),
    ],
)
def test_unusable_answers_keep_usage(fake_openai, trouble, reason):
    {
        "refuse": fake_openai.refuse,
        "truncate": fake_openai.truncate,
        "empty": lambda: fake_openai.reply_text("  "),
        "json": lambda: fake_openai.reply_text("not JSON"),
        "bounds": lambda: fake_openai.reply({**ANSWER, "confidence": 1.7}),
        "filter": lambda: fake_openai.respond(
            status="incomplete", incomplete_details={"reason": "content_filter"}
        ),
        "failed": lambda: fake_openai.respond(
            status="failed", error={"code": "rate_limit_exceeded", "message": "private text"}
        ),
    }[trouble]()
    with pytest.raises(AiFailed) as caught:
        ask(fake_openai)
    error = caught.value
    assert error.reason == reason
    assert error.code == "ai_failed"
    assert error.status == 502
    assert error.message == "OpenAI couldn't answer right now. Try again later."
    assert (error.usage.input_tokens, error.usage.output_tokens) == (120, 40)
    assert error.usage.request_id == "req_openai_1"
    assert "private text" not in error.error_text


@pytest.mark.parametrize(
    "status,reason",
    [
        (400, "http_400"),
        (401, "bad_api_key"),
        (403, "http_403"),
        (404, "http_404"),
        (413, "http_413"),
        (429, "rate_limited"),
        (500, "http_500"),
    ],
)
def test_http_failures_are_safe(fake_openai, status, reason, caplog):
    fake_openai.fail(status, message="private prompt or credential")
    with pytest.raises(AiFailed) as caught:
        ask(fake_openai)
    error = caught.value
    assert error.reason == reason
    assert error.usage.provider == "openai"
    assert error.usage.request_id == "req_openai_error"
    assert error.usage.input_tokens == error.usage.output_tokens == 0
    assert "private prompt" not in caplog.text + error.error_text


@pytest.mark.parametrize(
    "error,reason", [(httpx2.ReadTimeout, "timeout"), (httpx2.ConnectError, "connection")]
)
def test_transport_failures(fake_openai, error, reason):
    fake_openai.transport_error(error)
    with pytest.raises(AiFailed) as caught:
        ask(fake_openai)
    assert caught.value.reason == reason


@pytest.mark.parametrize("retries", [0, 1])
def test_retries_respect_per_call_override(fake_openai, retries):
    fake_openai.fail(500, retryable=True)
    fake_openai.reply(ANSWER)
    if retries:
        assert ask(fake_openai, max_retries=retries).data.tag == "business"
    else:
        with pytest.raises(AiFailed):
            ask(fake_openai, max_retries=retries)
    assert len(fake_openai.calls) == retries + 1
    assert fake_openai.pending == 1 - retries
