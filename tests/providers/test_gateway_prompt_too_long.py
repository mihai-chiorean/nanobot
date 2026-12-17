"""The gateway's 413 ``prompt_too_long`` and 503 ``model_unavailable`` bodies.

Bodies come from the gateway's own fixture file. Behind the
``inferenceGateway`` flag a 413 is parsed into ``LLMResponse.prompt_too_long``
and is final for the provider: no retry (not even the image-free one), no
fallback model. The runner owns the single trimmed retry. With the flag off a
413 is handled exactly as before.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from inference_gateway_capture import GATEWAY_BASE, ResponsePlan, capture_requests, make_provider

from nanobot.providers.base import LLMProvider, LLMResponse
from nanobot.providers.inference_gateway import (
    ModelUnavailable,
    PromptTooLong,
    parse_prompt_too_long,
    prompt_too_long_message,
)

GATEWAY_FIXTURES: dict[str, Any] = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "gateway" / "models_fixtures.json").read_text(
        encoding="utf-8"
    )
)["fixtures"]


@pytest.fixture(autouse=True)
def _no_langfuse(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)


def _plan(key: str) -> ResponsePlan:
    fixture = GATEWAY_FIXTURES[key]
    headers = {
        name: value for name, value in fixture["headers"].items() if name.lower() != "content-type"
    }
    return ResponsePlan(status=fixture["status"], headers=headers, json_body=fixture["response"])


IMAGE_MESSAGES = [
    {
        "role": "user",
        "content": [
            {"type": "text", "text": "what is this?"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ],
    }
]


@pytest.mark.parametrize("stream", [False, True], ids=["non-stream", "stream"])
async def test_413_is_parsed_and_final(stream: bool) -> None:
    provider = make_provider(spec_name="custom", api_base=GATEWAY_BASE, model="fast", gateway=True)
    call = provider.chat_stream if stream else provider.chat
    with capture_requests(_plan("errors.prompt_too_long")):
        response = await call(messages=[{"role": "user", "content": "hi"}], model="fast")
    assert response.finish_reason == "error"
    assert response.error_status_code == 413
    assert response.error_kind == "prompt_too_long"
    assert response.error_should_retry is False
    assert response.prompt_too_long == PromptTooLong(
        model="qwen4-35b-a3b",
        max_prompt_tokens=16384,
        prompt_tokens=18210,
    )
    assert LLMProvider.public_error_kind(response) == "prompt_too_long"
    assert not LLMProvider.is_transient_response(response)


async def test_413_is_sent_once_even_with_images(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_sleep(_delay: float) -> None:
        raise AssertionError("prompt_too_long must not wait for a retry")

    monkeypatch.setattr("nanobot.providers.base.asyncio.sleep", _no_sleep)
    provider = make_provider(spec_name="custom", api_base=GATEWAY_BASE, model="fast", gateway=True)
    with capture_requests(_plan("errors.prompt_too_long")) as captured:
        response = await provider.chat_stream_with_retry(messages=IMAGE_MESSAGES, model="fast")
    assert len(captured) == 1
    assert response.error_kind == "prompt_too_long"


async def test_413_does_not_go_to_fallback_models() -> None:
    from nanobot.providers.fallback_provider import FallbackProvider

    primary = make_provider(spec_name="custom", api_base=GATEWAY_BASE, model="fast", gateway=True)
    fallback = MagicMock(spec=LLMProvider)
    fallback.chat_stream = AsyncMock(return_value=LLMResponse(content="from fallback"))
    fallback.chat = AsyncMock(return_value=LLMResponse(content="from fallback"))
    factory = MagicMock(return_value=fallback)
    provider = FallbackProvider(primary, [object()], factory)
    with capture_requests(_plan("errors.prompt_too_long")) as captured:
        response = await provider.chat_stream_with_retry(
            messages=[{"role": "user", "content": "hi"}],
            model="fast",
        )
    assert len(captured) == 1
    assert response.error_kind == "prompt_too_long"
    assert factory.call_count == 0


async def test_gate_off_413_is_handled_as_before() -> None:
    provider = make_provider(spec_name="custom", api_base=GATEWAY_BASE, model="fast", gateway=False)
    with capture_requests(_plan("errors.prompt_too_long")):
        response = await provider.chat(messages=[{"role": "user", "content": "hi"}], model="fast")
    assert response.error_kind is None
    assert response.prompt_too_long is None
    assert LLMProvider.public_error_kind(response) == "unknown"


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        (
            "errors.model_unavailable_paused",
            ModelUnavailable(
                model="qwen4-35b-a3b",
                status="paused",
                status_reason="Paused for training",
                status_until="2026-12-17T03:00:00Z",
                status_code="training",
            ),
        ),
        (
            "errors.model_unavailable_down",
            ModelUnavailable(
                model="code",
                status="down",
                status_reason="Not responding right now",
                status_until=None,
                status_code="unreachable",
            ),
        ),
    ],
)
async def test_503_carries_the_status_code(key: str, expected: ModelUnavailable) -> None:
    provider = make_provider(spec_name="custom", api_base=GATEWAY_BASE, model="code", gateway=True)
    with capture_requests(_plan(key)) as captured:
        response = await provider.chat_stream_with_retry(
            messages=[{"role": "user", "content": "hi"}],
            model="code",
        )
    assert len(captured) == 1
    assert response.model_unavailable == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            GATEWAY_FIXTURES["errors.prompt_too_long"]["response"],
            PromptTooLong("qwen4-35b-a3b", 16384, 18210),
        ),
        ({"error": {"code": "prompt_too_long", "max_prompt_tokens": "16384"}}, PromptTooLong()),
        ({"error": {"code": "prompt_too_long", "max_prompt_tokens": True}}, PromptTooLong()),
        ({"error": "prompt_too_long"}, None),
        ({"error": {"code": "model_unavailable"}}, None),
    ],
)
def test_413_parsing_is_tolerant(payload: Any, expected: PromptTooLong | None) -> None:
    assert parse_prompt_too_long(payload) == expected


@pytest.mark.parametrize("info", [None, PromptTooLong(), PromptTooLong(model="*fast*")])
def test_the_413_sentence_is_total_and_literal(info: PromptTooLong | None) -> None:
    text = prompt_too_long_message(info)
    assert text.startswith("This conversation is too long for ")
    assert "*fast*" not in text
