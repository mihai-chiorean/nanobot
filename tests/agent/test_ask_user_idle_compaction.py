"""A waiting ``ask_user`` question survives idle compaction (MIT-2403).

``ask_user`` parks a turn for up to 24 hours. Idle compaction runs after a
configured idle threshold, much shorter than that; it used to summarize the
parked question out of the replay window, after which the question reported
``expired``/``archived`` and a late reply started a new turn instead of
answering it.

These tests use the real ``AgentLoop``, ``SessionManager``, ask ledger,
``AutoCompact`` and ``Consolidator``; only the provider is scripted, and time
passing is simulated by moving the stored timestamps back. All chats, ids,
questions and answers are invented.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest

from nanobot.agent.loop import AgentLoop
from nanobot.bus.events import InboundMessage
from nanobot.bus.queue import MessageBus
from nanobot.llm_usage.context import current_llm_usage_source
from nanobot.providers.base import GenerationSettings, LLMResponse, ToolCallRequest
from nanobot.session.ask_ledger import ask_state
from nanobot.session.summary import is_summary_checkpoint

IDLE_MINUTES = 15
KEY = "cli:direct"
QUESTION = "Install the optional invented package?"
SUMMARY = "Summary of the invented chat."


class ScriptedProvider:
    """Turn calls take the next scripted response; archive calls get a summary."""

    def __init__(self, *responses: LLMResponse) -> None:
        self.responses = list(responses)
        self.turn_requests: list[list[dict[str, Any]]] = []
        self.archive_calls = 0
        self.generation = GenerationSettings()
        self.mock = MagicMock()

    def get_default_model(self) -> str:
        return "test-model"

    def estimate_prompt_tokens(self, *args: Any, **kwargs: Any) -> tuple[int, str]:
        return 1_000, "test"

    async def chat_stream_with_retry(self, **kwargs: Any) -> LLMResponse:
        if current_llm_usage_source() == "dream":
            self.archive_calls += 1
            return LLMResponse(content=SUMMARY, finish_reason="stop")
        self.turn_requests.append([dict(message) for message in kwargs["messages"]])
        return self.responses.pop(0)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.mock, name)


def _ask(call_id: str = "call_ask") -> LLMResponse:
    return LLMResponse(
        content="",
        finish_reason="tool_calls",
        tool_calls=[
            ToolCallRequest(
                id=call_id,
                name="ask_user",
                arguments={"question": QUESTION, "options": ["Install", "Skip"]},
            )
        ],
    )


def _done(text: str) -> LLMResponse:
    return LLMResponse(content=text, finish_reason="stop")


def _make_loop(tmp_path, provider: ScriptedProvider) -> AgentLoop:
    return AgentLoop(
        bus=MessageBus(),
        provider=provider,  # type: ignore[arg-type]
        workspace=tmp_path,
        model="test-model",
        context_window_tokens=128_000,
        session_ttl_minutes=IDLE_MINUTES,
    )


def _inbound(text: str) -> InboundMessage:
    return InboundMessage(channel="cli", sender_id="user", chat_id="direct", content=text)


def _age_session(loop: AgentLoop, delta: timedelta) -> None:
    """Move every stored time of the chat back by *delta* (time passing)."""
    session = loop.sessions.get_or_create(KEY)
    for message in session.messages:
        stamp = message.get("timestamp")
        if isinstance(stamp, str):
            message["timestamp"] = (datetime.fromisoformat(stamp) - delta).isoformat()
    session.updated_at = session.updated_at - delta
    loop.sessions.save(session)


async def _drain(loop: AgentLoop) -> None:
    while loop._background_tasks:
        await asyncio.gather(*list(loop._background_tasks), return_exceptions=True)
    await asyncio.sleep(0)


async def _idle_scan(loop: AgentLoop) -> None:
    """One idle tick, and the archival it scheduled run to completion."""
    loop.auto_compact.check_expired(
        loop.schedule_background,
        loop.runtime_for_session,
        active_session_keys=(),
    )
    await _drain(loop)


def _state(loop: AgentLoop) -> dict[str, Any]:
    blob = ask_state(loop.sessions.current_ask_ledger(KEY), session_key=KEY)
    assert blob is not None
    return blob


def _compacted(loop: AgentLoop) -> bool:
    session = loop.sessions.get_or_create(KEY)
    return any(is_summary_checkpoint(message) for message in session.messages)


def _answered_with(provider: ScriptedProvider, loop: AgentLoop, text: str) -> bool:
    """The reply reached the model as the parked call's result, not a new request."""
    as_result = any(
        message.get("role") == "tool"
        and message.get("name") == "ask_user"
        and message.get("tool_call_id") == "call_ask"
        and message.get("content") == text
        for message in provider.turn_requests[-1]
    )
    stored = loop.sessions.get_or_create(KEY)
    stored_as_user = any(
        message.get("role") == "user" and message.get("content") == text
        for message in stored.messages
    )
    return as_result and not stored_as_user


@pytest.mark.asyncio
@pytest.mark.parametrize("waited", [timedelta(minutes=16), timedelta(hours=23)], ids=["16min", "23h"])
async def test_waiting_question_survives_idle_compaction(tmp_path, waited: timedelta) -> None:
    provider = ScriptedProvider(_ask(), _done("Skipped the install."))
    loop = _make_loop(tmp_path, provider)

    first = await loop._process_message(_inbound("set it up"))
    assert first is not None and QUESTION in first.content
    assert _state(loop)["waiting"]["call_id"] == "call_ask"

    _age_session(loop, waited)
    await _idle_scan(loop)

    states = {item["call_id"]: item for item in _state(loop)["asks"]}
    assert states["call_ask"]["state"] == "waiting", states["call_ask"]
    assert _state(loop)["waiting"]["call_id"] == "call_ask"
    assert not _compacted(loop)
    assert provider.archive_calls == 0

    second = await loop._process_message(_inbound("Skip"))
    assert second is not None
    assert second.content == "Skipped the install."
    assert _answered_with(provider, loop, "Skip")
    states = {item["call_id"]: item for item in _state(loop)["asks"]}
    assert states["call_ask"]["state"] == "answered"
    await loop.aclose()


@pytest.mark.asyncio
async def test_question_past_its_own_expiry_is_compacted_and_reports_age(tmp_path) -> None:
    provider = ScriptedProvider(_ask(), _done("New request handled."))
    loop = _make_loop(tmp_path, provider)
    await loop._process_message(_inbound("set it up"))

    _age_session(loop, timedelta(hours=25))
    await _idle_scan(loop)

    assert _compacted(loop)
    assert provider.archive_calls == 1
    blob = _state(loop)
    assert blob["waiting"] is None
    states = {item["call_id"]: item for item in blob["asks"]}
    assert (states["call_ask"]["state"], states["call_ask"]["reason"]) == ("expired", "age")

    # A reply now is a new request, as for any question past 24 hours.
    second = await loop._process_message(_inbound("Skip"))
    assert second is not None and second.content == "New request handled."
    assert not _answered_with(provider, loop, "Skip")
    await loop.aclose()


@pytest.mark.asyncio
async def test_answered_question_no_longer_holds_compaction(tmp_path) -> None:
    provider = ScriptedProvider(_ask(), _done("Skipped the install."))
    loop = _make_loop(tmp_path, provider)
    await loop._process_message(_inbound("set it up"))
    await loop._process_message(_inbound("Skip"))
    assert _answered_with(provider, loop, "Skip")

    _age_session(loop, timedelta(minutes=16))
    await _idle_scan(loop)

    assert _compacted(loop)
    assert provider.archive_calls == 1
    states = {item["call_id"]: item for item in _state(loop)["asks"]}
    assert states["call_ask"]["state"] == "answered"
    await loop.aclose()


@pytest.mark.asyncio
async def test_chat_without_a_question_compacts_as_before(tmp_path) -> None:
    provider = ScriptedProvider(_done("Hello."))
    loop = _make_loop(tmp_path, provider)
    await loop._process_message(_inbound("hi"))

    # Not idle long enough yet: nothing happens.
    _age_session(loop, timedelta(minutes=IDLE_MINUTES - 1))
    await _idle_scan(loop)
    assert not _compacted(loop)

    _age_session(loop, timedelta(minutes=2))
    await _idle_scan(loop)

    session = loop.sessions.get_or_create(KEY)
    assert _compacted(loop)
    assert provider.archive_calls == 1
    assert session.get_history() == []
    assert session.metadata["_last_summary"]["text"] == SUMMARY
    await loop.aclose()


@pytest.mark.asyncio
async def test_question_asked_after_the_scan_is_checked_again_before_the_rewrite(tmp_path) -> None:
    provider = ScriptedProvider(_done("Hello."))
    loop = _make_loop(tmp_path, provider)
    await loop._process_message(_inbound("hi"))
    _age_session(loop, timedelta(minutes=20))

    scheduled: list[Coroutine[Any, Any, None]] = []
    loop.auto_compact.check_expired(
        scheduled.append,
        loop.runtime_for_session,
        active_session_keys=(),
    )
    assert len(scheduled) == 1

    # Before the queued archival runs, a turn parks a question. Turn rows are
    # appended the way ``_save_turn`` appends them: the idle clock
    # (``updated_at``) does not move, so the idle re-check alone passes.
    session = loop.sessions.get_or_create(KEY)
    session.messages.append({
        "role": "assistant",
        "content": "",
        "tool_calls": [{
            "id": "call_late",
            "type": "function",
            "function": {"name": "ask_user", "arguments": '{"question": "Which one?", "options": []}'},
        }],
        "timestamp": datetime.now().isoformat(),
    })
    loop.sessions.save(session)
    assert _state(loop)["waiting"]["call_id"] == "call_late"

    await scheduled[0]

    assert not _compacted(loop)
    assert provider.archive_calls == 0
    assert _state(loop)["waiting"]["call_id"] == "call_late"
    assert KEY not in loop.auto_compact._archiving
    await loop.aclose()


@pytest.mark.asyncio
async def test_idle_scan_does_not_load_the_transcript_of_a_waiting_chat(tmp_path, monkeypatch) -> None:
    provider = ScriptedProvider(_ask())
    loop = _make_loop(tmp_path, provider)
    await loop._process_message(_inbound("set it up"))
    _age_session(loop, timedelta(minutes=16))
    loop.sessions.invalidate(KEY)

    loads: list[str] = []
    real_load = loop.sessions._load

    def counting_load(key: str):
        loads.append(key)
        return real_load(key)

    monkeypatch.setattr(loop.sessions, "_load", counting_load)
    scheduled: list[Coroutine[Any, Any, None]] = []
    for _ in range(3):
        loop.auto_compact.check_expired(scheduled.append, loop.runtime_for_session)

    assert loads == []
    assert scheduled == []
    await loop.aclose()

