"""A gateway model_unavailable refusal ends the turn with plain text."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from agent.runner_helpers import make_run_spec
from nanobot.agent.runner import AgentRunner
from nanobot.providers.base import LLMProvider, LLMResponse
from nanobot.providers.inference_gateway import ModelUnavailable


async def test_runner_ends_the_turn_with_plain_text() -> None:
    provider = MagicMock(spec=LLMProvider)
    provider.chat_stream_with_retry = AsyncMock(return_value=LLMResponse(
        content="Error: {'code': 'model_unavailable'}",
        finish_reason="error",
        error_status_code=503,
        error_kind="model_unavailable",
        error_should_retry=False,
        model_unavailable=ModelUnavailable("code", "paused", "Training run", None),
    ))
    tools = MagicMock()
    tools.get_definitions.return_value = []

    result = await AgentRunner().run(make_run_spec(
        provider,
        initial_messages=[{"role": "user", "content": "hello"}],
        tools=tools,
        model="code",
        max_iterations=3,
        max_tool_result_chars=10_000,
    ))

    assert provider.chat_stream_with_retry.await_count == 1
    assert result.stop_reason == "error"
    assert result.final_content == (
        'The model "code" is paused for now: Training run. Please try again later.'
    )
    assert result.failure_error_kind == "model_unavailable"


async def test_an_out_of_range_return_time_still_ends_with_plain_text() -> None:
    provider = MagicMock(spec=LLMProvider)
    provider.chat_stream_with_retry = AsyncMock(return_value=LLMResponse(
        content="Error",
        finish_reason="error",
        error_status_code=503,
        error_kind="model_unavailable",
        error_should_retry=False,
        model_unavailable=ModelUnavailable("code", "paused", None, "9999-12-31T23:59:59-01:00"),
    ))
    tools = MagicMock()
    tools.get_definitions.return_value = []

    result = await AgentRunner().run(make_run_spec(
        provider,
        initial_messages=[{"role": "user", "content": "hello"}],
        tools=tools,
        model="code",
        max_iterations=3,
        max_tool_result_chars=10_000,
    ))

    assert result.final_content == 'The model "code" is paused for now. Please try again later.'
    assert result.failure_error_kind == "model_unavailable"
