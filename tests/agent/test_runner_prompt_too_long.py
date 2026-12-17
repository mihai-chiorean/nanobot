"""A gateway ``prompt_too_long`` refusal: one trimmed retry on the same model id.

The inference gateway answers 413 with the model's prompt limit and its own
count of the refused prompt. The runner trims the request to that limit (with
a margin, scaled to the backend's count) using the context governor's history
snip, sends the same model id once more, and ends the turn with a plain
sentence if the gateway refuses again. Nothing is summarized or persisted as
compaction, the stored transcript keeps every message, tool calls stay paired
with their results and the newest user message is always sent.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

from agent.chat_model_support import GatewayProvider
from agent.runner_helpers import make_run_spec
from nanobot.agent.context import TranscriptInput
from nanobot.agent.runner import AgentRunner
from nanobot.providers.base import LLMResponse
from nanobot.providers.inference_gateway import ModelUnavailable, PromptTooLong
from nanobot.utils.helpers import estimate_prompt_tokens_chain, find_legal_message_start

NEWEST = "And the newest question: what changed since yesterday?"
FILLER = "lorem ipsum dolor sit amet " * 80  # about 500 tokens


def _history() -> list[dict[str, Any]]:
    history: list[dict[str, Any]] = []
    for index in range(30):
        history.append({"role": "user", "content": f"question {index}: {FILLER}"})
        if index == 25:
            history.append(
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call-25",
                            "type": "function",
                            "function": {"name": "lookup", "arguments": "{}"},
                        }
                    ],
                }
            )
            history.append(
                {
                    "role": "tool",
                    "tool_call_id": "call-25",
                    "name": "lookup",
                    "content": f"result 25: {FILLER}",
                }
            )
        history.append({"role": "assistant", "content": f"answer {index}: {FILLER}"})
    return history


def _build(transcript: TranscriptInput) -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": "You are helpful."},
        *transcript.history,
        {"role": "user", "content": transcript.current_message},
    ]


def _too_long(prompt_tokens: int = 18_210) -> LLMResponse:
    return LLMResponse(
        content="Error: prompt too long",
        finish_reason="error",
        error_status_code=413,
        error_kind="prompt_too_long",
        error_should_retry=False,
        prompt_too_long=PromptTooLong(
            model="fast",
            max_prompt_tokens=16_384,
            prompt_tokens=prompt_tokens,
        ),
    )


def _tools() -> MagicMock:
    tools = MagicMock()
    tools.get_definitions.return_value = []
    return tools


async def _run(provider: GatewayProvider, *, consolidate: AsyncMock | None = None) -> Any:
    history = _history()
    return await AgentRunner().run(
        make_run_spec(
            provider,
            initial_messages=None,
            transcript_input=TranscriptInput(history=history, current_message=NEWEST),
            transcript_builder=_build,
            consolidate_history=consolidate,
            tools=_tools(),
            model="fast",
            context_window_tokens=200_000,
            max_iterations=3,
            max_tool_result_chars=10_000,
        )
    ), history


def _tokens(provider: GatewayProvider, messages: list[dict[str, Any]]) -> int:
    return estimate_prompt_tokens_chain(provider, "fast", messages, None)[0]


def _assert_legal(messages: list[dict[str, Any]]) -> None:
    non_system = [m for m in messages if m["role"] != "system"]
    assert find_legal_message_start(non_system) == 0
    assert non_system[0]["role"] == "user"
    call_ids = {
        call["id"]
        for m in non_system
        if m["role"] == "assistant"
        for call in m.get("tool_calls") or []
    }
    result_ids = {m["tool_call_id"] for m in non_system if m["role"] == "tool"}
    assert call_ids == result_ids


async def test_one_trimmed_retry_on_the_same_model_id() -> None:
    provider = GatewayProvider(None, script=[_too_long()])
    consolidate = AsyncMock(return_value="summary")

    (result, history) = await _run(provider, consolidate=consolidate)

    assert [call["model"] for call in provider.calls] == ["fast", "fast"]
    first, second = (call["messages"] for call in provider.calls)
    assert _tokens(provider, second) < _tokens(provider, first)
    # Within the limit minus the margin, scaled to the backend's own count.
    assert _tokens(provider, second) <= 16_384 * 0.9
    assert len(second) < len(first)
    assert second[0] == first[0]  # the system prompt stays
    assert second[-1] == {"role": "user", "content": NEWEST}
    _assert_legal(second)
    assert result.stop_reason == "completed"
    assert result.final_content == "reply from fast"
    # Nothing summarized or persisted as compaction; the transcript is whole.
    consolidate.assert_not_awaited()
    assert result.summary_checkpoint is None
    assert result.messages[1 : 1 + len(history)] == history


async def test_the_trim_keeps_a_tool_call_with_its_result() -> None:
    # A cut that lands inside the tool exchange moves to the next user turn.
    provider = GatewayProvider(None, script=[_too_long(prompt_tokens=60_000)])

    await _run(provider)

    second = provider.calls[1]["messages"]
    _assert_legal(second)
    assert second[-1]["content"] == NEWEST


async def test_a_second_refusal_ends_the_turn_with_plain_text() -> None:
    provider = GatewayProvider(None, script=[_too_long(), _too_long()])

    (result, _history_rows) = await _run(provider)

    assert len(provider.calls) == 2
    assert result.stop_reason == "error"
    assert result.failure_error_kind == "prompt_too_long"
    assert result.final_content == (
        'This conversation is too long for the model "fast", even after leaving out '
        "older messages. Start a new chat, or pick a model that accepts longer "
        "conversations."
    )
    assert result.failure_detail == {
        "model": "fast",
        "max_prompt_tokens": 16_384,
        "prompt_tokens": 18_210,
    }


async def test_model_unavailable_sends_no_second_request() -> None:
    provider = GatewayProvider(
        None,
        script=[
            LLMResponse(
                content="Error",
                finish_reason="error",
                error_status_code=503,
                error_kind="model_unavailable",
                error_should_retry=False,
                model_unavailable=ModelUnavailable(
                    model="code",
                    status="paused",
                    status_reason="Paused for training",
                    status_until="2030-01-01T03:00:00Z",
                    status_code="training",
                ),
            )
        ],
    )

    (result, _history_rows) = await _run(provider)

    assert len(provider.calls) == 1
    assert result.failure_error_kind == "model_unavailable"
    assert result.failure_detail == {
        "model": "code",
        "status": "paused",
        "status_code": "training",
        "status_reason": "Paused for training",
        "status_until": "2030-01-01T03:00:00Z",
    }


async def test_a_model_limit_below_the_window_trims_up_front() -> None:
    provider = GatewayProvider(None)
    history = _history()
    consolidate = AsyncMock(return_value="summary")

    result = await AgentRunner().run(
        make_run_spec(
            provider,
            initial_messages=None,
            transcript_input=TranscriptInput(history=history, current_message=NEWEST),
            transcript_builder=_build,
            consolidate_history=consolidate,
            tools=_tools(),
            model="fast",
            context_window_tokens=200_000,
            max_iterations=3,
            max_tool_result_chars=10_000,
            max_prompt_tokens=8_192,
        )
    )

    (call,) = provider.calls
    sent = call["messages"]
    assert _tokens(provider, sent) <= 8_192 * 0.9
    assert sent[-1] == {"role": "user", "content": NEWEST}
    _assert_legal(sent)
    consolidate.assert_not_awaited()
    assert result.summary_checkpoint is None


async def test_no_limit_sends_the_whole_history() -> None:
    provider = GatewayProvider(None)

    (_result, history) = await _run(provider)

    (call,) = provider.calls
    assert len(call["messages"]) == len(history) + 2
