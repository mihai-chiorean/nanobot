"""A chat's own model choice applied at turn entry (MIT-2378).

Turns run through a real ``AgentLoop``. The provider is recognised as an
inference gateway because it exposes a gateway model-list client, filled from
the gateway's own fixture file. Each test reads which model id and reasoning
effort the request carried.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from agent.chat_model_support import (
    GatewayProvider,
    loaded_models_client,
    unavailable_models_client,
)
from nanobot.agent.loop import AgentLoop
from nanobot.agent.turn_delivery import TurnDelivery
from nanobot.bus.queue import MessageBus
from nanobot.providers.base import LLMResponse
from nanobot.providers.inference_gateway import PromptTooLong
from nanobot.session.chat_model import CHAT_MODEL_METADATA_KEY, chat_model_from_metadata
from nanobot.utils.helpers import estimate_prompt_tokens_chain, find_legal_message_start

CHAT = "chat_a"
FILLER = "lorem ipsum dolor sit amet " * 80  # about 500 tokens


def _loop(tmp_path: Path, provider: Any, *, window: int = 200_000) -> AgentLoop:
    loop = AgentLoop(
        bus=MessageBus(),
        provider=provider,
        workspace=tmp_path,
        model="configured-model",
        context_window_tokens=window,
    )
    loop.schedule_background = lambda coro: coro.close()  # type: ignore[method-assign]
    return loop


def _choose(
    loop: AgentLoop,
    chat_id: str,
    model: str | None,
    thinking: bool | None = None,
    **metadata: Any,
) -> None:
    session = loop.sessions.get_or_create(f"websocket:{chat_id}")
    session.metadata[CHAT_MODEL_METADATA_KEY] = {"model": model, "thinking": thinking}
    session.metadata.update(metadata)
    loop.sessions.save(session)


async def _turn(
    loop: AgentLoop,
    chat_id: str = CHAT,
    content: str = "hello",
    **metadata: Any,
) -> Any:
    return await loop.process_direct(
        content,
        session_key=f"websocket:{chat_id}",
        channel="websocket",
        chat_id=chat_id,
        metadata=metadata,
    )


# -- Which model --------------------------------------------------------------


async def test_no_choice_runs_the_lists_default(tmp_path: Path) -> None:
    provider = GatewayProvider(await loaded_models_client())
    loop = _loop(tmp_path, provider)

    await _turn(loop)

    assert [call["model"] for call in provider.calls] == ["chat"]


async def test_no_list_runs_the_configured_model(tmp_path: Path) -> None:
    provider = GatewayProvider(unavailable_models_client())
    loop = _loop(tmp_path, provider)

    await _turn(loop)

    assert [call["model"] for call in provider.calls] == ["configured-model"]


async def test_no_list_sends_a_chosen_id_as_is(tmp_path: Path) -> None:
    provider = GatewayProvider(unavailable_models_client())
    loop = _loop(tmp_path, provider)
    _choose(loop, CHAT, "fast")

    await _turn(loop)

    assert [call["model"] for call in provider.calls] == ["fast"]


async def test_a_chosen_model_is_used(tmp_path: Path) -> None:
    provider = GatewayProvider(await loaded_models_client())
    loop = _loop(tmp_path, provider)
    _choose(loop, CHAT, "fast")

    await _turn(loop)

    assert [call["model"] for call in provider.calls] == ["fast"]
    assert loop.model == "configured-model"


@pytest.mark.parametrize(
    ("thinking", "frame_profile", "effort"),
    [
        (True, "auto", "high"),
        (True, "fast", "high"),
        (False, "auto", "none"),
        (False, "think", "none"),
        # No preference: the turn's own profile, exactly as without a choice
        # (``auto`` picks no thinking for a short greeting).
        (None, "auto", "none"),
        (None, None, None),
        (None, "think", "high"),
    ],
)
async def test_thinking_switch_maps_onto_the_profiles(
    tmp_path: Path,
    thinking: bool | None,
    frame_profile: str | None,
    effort: str | None,
) -> None:
    provider = GatewayProvider(await loaded_models_client())
    loop = _loop(tmp_path, provider)
    _choose(loop, CHAT, "fast", thinking)
    metadata = {"reasoning_profile": frame_profile} if frame_profile else {}

    await _turn(loop, **metadata)

    (call,) = provider.calls
    assert call["model"] == "fast"
    assert call["reasoning_effort"] == effort


async def test_thinking_alone_applies_to_the_default(tmp_path: Path) -> None:
    provider = GatewayProvider(await loaded_models_client())
    loop = _loop(tmp_path, provider)
    _choose(loop, CHAT, None, False)

    await _turn(loop, reasoning_profile="auto")

    (call,) = provider.calls
    assert (call["model"], call["reasoning_effort"]) == ("chat", "none")


async def test_thinking_is_dropped_for_a_model_that_cannot_think(tmp_path: Path) -> None:
    def no_thinking(body: dict[str, Any]) -> None:
        for entry in body["data"]:
            if entry["id"] == "fast":
                entry["thinking"] = {"supported": False, "default": False}

    provider = GatewayProvider(await loaded_models_client(edit=no_thinking))
    loop = _loop(tmp_path, provider)
    _choose(loop, CHAT, "fast", True)

    await _turn(loop, reasoning_profile="auto")

    (call,) = provider.calls
    # The stored switch is ignored; the turn keeps its own profile (the
    # provider then leaves the flag out for a model that cannot think).
    assert (call["model"], call["reasoning_effort"]) == ("fast", "none")


# -- Turns that ignore the choice ----------------------------------------------


@pytest.mark.parametrize(
    "metadata",
    [
        {"_cron_trigger": {"job_id": "job-1", "run_id": "run-1"}},
        {"_local_trigger": {"trigger_id": "trigger-1"}},
        {"work_task_id": "work_task-1"},
        {"work_mode": "background"},
    ],
    ids=["cron", "local-trigger", "work-task", "background"],
)
async def test_scheduled_and_work_turns_use_the_default(
    tmp_path: Path,
    metadata: dict[str, Any],
) -> None:
    provider = GatewayProvider(await loaded_models_client())
    loop = _loop(tmp_path, provider)
    _choose(loop, CHAT, "fast", True)

    await _turn(loop, **metadata)

    assert provider.calls[0]["model"] == "chat"


async def test_a_bound_cron_turn_uses_the_default(tmp_path: Path) -> None:
    provider = GatewayProvider(await loaded_models_client())
    loop = _loop(tmp_path, provider)
    _choose(loop, CHAT, "fast", True)

    await loop.process_direct(
        "reminder",
        session_key=f"websocket:{CHAT}",
        channel="websocket",
        chat_id=CHAT,
        sender_id="cron",
        metadata={"_cron_trigger": {"job_id": "job-1", "run_id": "run-1"}},
    )

    assert provider.calls[0]["model"] == "chat"


async def test_a_room_chat_runs_the_default(tmp_path: Path) -> None:
    provider = GatewayProvider(await loaded_models_client())
    loop = _loop(tmp_path, provider)
    # Even a stored choice (which the route never allows) is ignored.
    _choose(loop, CHAT, "fast", True, shared_room=True, room_id="room_" + "a" * 32)

    await _turn(loop, reasoning_profile="auto")

    assert provider.calls[0]["model"] == "chat"


# -- A removed model ------------------------------------------------------------


async def test_a_removed_model_keeps_the_choice_and_reports_it(tmp_path: Path) -> None:
    provider = GatewayProvider(await loaded_models_client())
    loop = _loop(tmp_path, provider)
    _choose(loop, CHAT, "retired-model", True)
    notes: list[Any] = []
    publisher = loop.runtime_event_publisher
    original = publisher.turn_runtime_admitted

    async def record(msg: Any, session_key: str, runtime: Any, **kwargs: Any) -> None:
        notes.append((runtime.model, kwargs.get("model_note")))
        await original(msg, session_key, runtime, **kwargs)

    publisher.turn_runtime_admitted = record  # type: ignore[method-assign]

    await _turn(loop)

    assert provider.calls[0]["model"] == "chat"
    # The thinking choice still applies on the default.
    assert provider.calls[0]["reasoning_effort"] == "high"
    assert notes == [
        (
            "chat",
            {
                "fallback": True,
                "requested_model": "retired-model",
                "fallback_reason": "model_removed",
            },
        )
    ]
    loop.sessions.invalidate(f"websocket:{CHAT}")
    stored = loop.sessions.get_or_create(f"websocket:{CHAT}").metadata
    assert chat_model_from_metadata(stored).model == "retired-model"  # type: ignore[union-attr]


async def test_a_usable_choice_reports_no_fallback(tmp_path: Path) -> None:
    provider = GatewayProvider(await loaded_models_client())
    loop = _loop(tmp_path, provider)
    _choose(loop, CHAT, "fast")
    notes: list[Any] = []
    publisher = loop.runtime_event_publisher
    original = publisher.turn_runtime_admitted

    async def record(msg: Any, session_key: str, runtime: Any, **kwargs: Any) -> None:
        notes.append((runtime.model, kwargs.get("model_note")))
        await original(msg, session_key, runtime, **kwargs)

    publisher.turn_runtime_admitted = record  # type: ignore[method-assign]

    await _turn(loop)

    assert notes == [("fast", None)]


# -- Restart and isolation ------------------------------------------------------


async def test_the_choice_survives_a_restart(tmp_path: Path) -> None:
    models = await loaded_models_client()
    first = _loop(tmp_path, GatewayProvider(models))
    assert first.sessions.update_session_metadata(f"websocket:{CHAT}", {}) is False  # no chat yet
    await _turn(first)
    assert first.sessions.update_session_metadata(
        f"websocket:{CHAT}",
        {CHAT_MODEL_METADATA_KEY: {"model": "code", "thinking": False}},
        fsync=True,
    )

    provider = GatewayProvider(models)
    restarted = _loop(tmp_path, provider)
    await _turn(restarted, reasoning_profile="auto")

    (call,) = provider.calls
    assert (call["model"], call["reasoning_effort"]) == ("code", "none")


async def test_concurrent_chats_keep_their_own_models(tmp_path: Path) -> None:
    provider = GatewayProvider(await loaded_models_client(), delay=0.05)
    loop = _loop(tmp_path, provider)
    _choose(loop, "chat_fast", "fast", False)
    _choose(loop, "chat_code", "code", True)

    await asyncio.gather(
        _turn(loop, "chat_fast", "fast question", reasoning_profile="auto"),
        _turn(loop, "chat_code", "code question", reasoning_profile="auto"),
        _turn(loop, "chat_plain", "plain question", reasoning_profile="auto"),
    )

    by_question = {
        call["messages"][-1]["content"]
        if isinstance(call["messages"][-1]["content"], str)
        else json.dumps(call["messages"][-1]["content"]): (call["model"], call["reasoning_effort"])
        for call in provider.calls
    }
    seen = {
        next(q for q in ("fast question", "code question", "plain question") if q in text): value
        for text, value in by_question.items()
    }
    assert seen["fast question"] == ("fast", "none")
    assert seen["code question"] == ("code", "high")
    assert seen["plain question"][0] == "chat"
    assert loop.model == "configured-model"
    assert loop.llm_runtime().model == "configured-model"


# -- Prompt limit -----------------------------------------------------------------


def _long_chat(loop: AgentLoop, chat_id: str = CHAT) -> int:
    session = loop.sessions.get_or_create(f"websocket:{chat_id}")
    for index in range(40):
        session.add_message("user", f"question {index}: {FILLER}")
        session.add_message("assistant", f"answer {index}: {FILLER}")
    loop.sessions.save(session)
    return len(session.messages)


def _tokens(provider: GatewayProvider, messages: list[dict[str, Any]]) -> int:
    return estimate_prompt_tokens_chain(provider, "chat", messages, None)[0]


def _assert_nothing_compacted(loop: AgentLoop, stored_before: int) -> None:
    loop.sessions.invalidate(f"websocket:{CHAT}")
    session = loop.sessions.get_or_create(f"websocket:{CHAT}")
    assert "_last_summary" not in session.metadata
    # Every stored message is still there, plus this turn's question and answer.
    assert len(session.messages) == stored_before + 2


async def test_the_models_prompt_limit_trims_up_front(tmp_path: Path) -> None:
    # GLM is down: ``chat`` runs on Qwen4 and reports its 16k prompt limit.
    provider = GatewayProvider(await loaded_models_client("models.default_down"))
    loop = _loop(tmp_path, provider)
    stored = _long_chat(loop)
    summarize = loop.consolidator.summarize_transcript
    called: list[Any] = []

    async def spy(*args: Any, **kwargs: Any) -> Any:
        called.append(args)
        return await summarize(*args, **kwargs)

    loop.consolidator.summarize_transcript = spy  # type: ignore[method-assign]

    await _turn(loop, content="the newest question")

    (call,) = provider.calls
    assert call["model"] == "chat"
    tools = call["tools"]
    assert (
        estimate_prompt_tokens_chain(provider, "chat", call["messages"], tools)[0] <= 16_384 * 0.9
    )
    assert "the newest question" in json.dumps(call["messages"][-1]["content"])
    non_system = [m for m in call["messages"] if m["role"] != "system"]
    assert find_legal_message_start(non_system) == 0
    assert called == []
    _assert_nothing_compacted(loop, stored)


async def test_a_large_limit_sends_the_whole_chat(tmp_path: Path) -> None:
    provider = GatewayProvider(await loaded_models_client("models.all_online"))
    loop = _loop(tmp_path, provider)
    stored = _long_chat(loop)

    await _turn(loop)

    (call,) = provider.calls
    assert len([m for m in call["messages"] if m["role"] != "system"]) >= stored + 1


async def test_413_retries_once_trimmed_and_persists_nothing_extra(tmp_path: Path) -> None:
    refusal = LLMResponse(
        content="Error",
        finish_reason="error",
        error_status_code=413,
        error_kind="prompt_too_long",
        error_should_retry=False,
        prompt_too_long=PromptTooLong(model="chat", max_prompt_tokens=8_192, prompt_tokens=30_000),
    )
    provider = GatewayProvider(await loaded_models_client(), script=[refusal])
    loop = _loop(tmp_path, provider)
    stored = _long_chat(loop)

    reply = await _turn(loop, content="the newest question")

    assert [call["model"] for call in provider.calls] == ["chat", "chat"]
    first, second = (call["messages"] for call in provider.calls)
    assert _tokens(provider, second) < _tokens(provider, first)
    assert "the newest question" in json.dumps(second[-1]["content"])
    assert find_legal_message_start([m for m in second if m["role"] != "system"]) == 0
    assert reply is not None and reply.content == "reply from chat"
    _assert_nothing_compacted(loop, stored)


async def test_a_second_413_ends_the_turn_with_its_details(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refusal = LLMResponse(
        content="Error",
        finish_reason="error",
        error_status_code=413,
        error_kind="prompt_too_long",
        error_should_retry=False,
        prompt_too_long=PromptTooLong(model="fast", max_prompt_tokens=16_384, prompt_tokens=18_210),
    )
    provider = GatewayProvider(await loaded_models_client(), script=[refusal, refusal])
    loop = _loop(tmp_path, provider)
    _choose(loop, CHAT, "fast")
    recorded: list[tuple[str, dict[str, Any]]] = []
    original = TurnDelivery.record_stop_reason

    def record(self: TurnDelivery, stop_reason: str, **kwargs: Any) -> None:
        recorded.append((stop_reason, kwargs))
        original(self, stop_reason, **kwargs)

    monkeypatch.setattr(TurnDelivery, "record_stop_reason", record)

    reply = await _turn(loop)

    assert [call["model"] for call in provider.calls] == ["fast", "fast"]
    assert reply is not None and "too long" in reply.content
    ((stop_reason, kwargs),) = recorded
    assert stop_reason == "error"
    assert kwargs["failure_error_kind"] == "prompt_too_long"
    assert kwargs["failure_detail"] == {
        "model": "fast",
        "display_name": "Fast",
        "max_prompt_tokens": 16_384,
        "prompt_tokens": 18_210,
    }


# -- Flag off -------------------------------------------------------------------------


async def test_flag_off_turns_never_read_the_choice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden(_metadata: object) -> None:
        raise AssertionError("the chat's choice must not be read without a gateway")

    monkeypatch.setattr("nanobot.agent.loop.chat_model_from_metadata", forbidden)
    provider = GatewayProvider(None)  # no gateway model list: the flag is off
    loop = _loop(tmp_path, provider)
    _choose(loop, CHAT, "fast", True)

    await _turn(loop, reasoning_profile="auto")

    (call,) = provider.calls
    assert call["model"] == "configured-model"


async def test_flag_off_request_bytes_ignore_a_stored_choice(tmp_path: Path) -> None:
    """The real provider with the flag off: a chat with a stored choice sends
    exactly the bytes a chat without one sends."""
    from providers.inference_gateway_capture import capture_requests, make_provider

    bodies: list[bytes] = []
    for name, choose in (("plain", False), ("chosen", True)):
        provider = make_provider(
            spec_name="custom",
            api_base="http://gateway.example.test/v1",
            model="configured-model",
            gateway=False,
        )
        loop = _loop(tmp_path / name, provider)
        if choose:
            _choose(loop, CHAT, "fast", True)
        with capture_requests() as captured:
            await _turn(loop, reasoning_profile="auto")
        (request,) = captured
        bodies.append(request.body)

    plain, chosen = bodies
    assert json.loads(chosen)["model"] == "configured-model"
    assert "chat_template_kwargs" not in chosen.decode()
    assert b"hello" in plain
    assert chosen == plain
