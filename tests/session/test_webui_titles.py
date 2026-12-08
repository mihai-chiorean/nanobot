"""Subject-first WebUI chat title generation (MIT-2255)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from agent.session_helpers import run_session

from nanobot.agent import memory_embed
from nanobot.agent.loop import AgentLoop
from nanobot.bus.events import InboundMessage
from nanobot.bus.outbound_events import SessionUpdatedEvent
from nanobot.bus.queue import MessageBus
from nanobot.providers.base import LLMResponse
from nanobot.session.manager import SessionManager
from nanobot.session.webui_turns import (
    TITLE_GENERATION_MAX_TOKENS,
    TITLE_GENERATION_REASONING_EFFORT,
    TITLE_MAX_CHARS,
    WebuiTurnCoordinator,
    clean_generated_title,
    maybe_generate_webui_title,
    maybe_generate_webui_title_after_turn,
)


@pytest.fixture(autouse=True)
def _disable_memory_embeddings(monkeypatch: pytest.MonkeyPatch) -> None:
    """The embedder singleton is process-wide and needs model weights offline."""
    monkeypatch.delenv(memory_embed.DOWNLOAD_ENV, raising=False)
    memory_embed.set_embedder(None)
    yield
    memory_embed.reset_embedder()


class _FakeTitleProvider:
    """Records chat calls and returns a fixed title content."""

    def __init__(self, content: str) -> None:
        self.content = content
        self.calls: list[list[dict[str, Any]]] = []
        self.kwargs: list[dict[str, Any]] = []

    async def chat_stream_with_retry(
        self, messages: list[dict[str, Any]], **kwargs: Any
    ) -> LLMResponse:
        self.calls.append(messages)
        self.kwargs.append(kwargs)
        return LLMResponse(content=self.content, tool_calls=[], finish_reason="stop")


def _session_with_exchange(
    sessions: SessionManager, key: str, *, metadata: dict[str, Any] | None = None
):
    session = sessions.get_or_create(key)
    if metadata:
        session.metadata.update(metadata)
    session.add_message("user", "can you help me work through the ATR deal diligence")
    session.add_message("assistant", "Sure, here is the diligence checklist.")
    sessions.save(session)
    return session


# clean_generated_title guards -------------------------------------------------


_REQUEST_SHAPED = [
    "Can you help me with ATR",
    "can you help me work through the ATR deal diligence",
    "Could you look at this?",
    "Help me write a parser",
    "Help with Berkeley permit lookup",
    "Please review the diff",
    "I need a new keyboard",
    "I want to debug ziggy",
    "How do I deploy wendy",
    "How to cross-compile Swift",
    "Question about the ATR deal",
    "Request for quarterly numbers",
    "Working through the diligence checklist for the ATR acquisition deal together",
]

_SUBJECT_SHAPED = [
    ("ATR acquisition diligence.", "ATR acquisition diligence"),
    ("\"ATR acquisition diligence.\"", "ATR acquisition diligence"),
    ("Title: Jetson flash pipeline", "Jetson flash pipeline"),
    # Whole-word matching: these start with a guarded prefix but are subjects.
    ("Helpdesk migration plan", "Helpdesk migration plan"),
    ("Requests library upgrade", "Requests library upgrade"),
    ("Questionnaire design for testers", "Questionnaire design for testers"),
    ("Pleasanton listing comps", "Pleasanton listing comps"),
    ("Diligência da aquisição ATR", "Diligência da aquisição ATR"),
]


async def _generate(tmp_path, content: str, key: str = "websocket:abc"):
    sessions = SessionManager(tmp_path)
    provider = _FakeTitleProvider(content)
    session = _session_with_exchange(sessions, key)
    generated = await maybe_generate_webui_title(
        sessions=sessions,
        session_key=key,
        provider=provider,  # type: ignore[arg-type]
        model="test-model",
    )
    return generated, session, provider, sessions


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", _REQUEST_SHAPED)
async def test_request_shaped_model_output_is_not_stored(tmp_path, raw: str) -> None:
    generated, session, provider, _ = await _generate(tmp_path, raw)

    assert len(provider.calls) == 1
    assert generated is False
    assert "title" not in session.metadata


@pytest.mark.asyncio
@pytest.mark.parametrize(("raw", "expected"), _SUBJECT_SHAPED)
async def test_subject_shaped_model_output_is_stored(tmp_path, raw: str, expected: str) -> None:
    generated, session, _, _ = await _generate(tmp_path, raw)

    assert generated is True
    assert session.metadata["title"] == expected


def test_clean_generated_title_only_sanitizes() -> None:
    """The request guard applies to model output, not to this shared sanitizer:
    forking reuses it for a title the user already had."""
    assert clean_generated_title("How to bake sourdough.") == "How to bake sourdough"


@pytest.mark.asyncio
async def test_existing_request_shaped_title_is_kept_without_a_model_call(tmp_path) -> None:
    sessions = SessionManager(tmp_path)
    provider = _FakeTitleProvider("ATR acquisition diligence")
    session = _session_with_exchange(
        sessions, "websocket:legacy", metadata={"title": "How to bake sourdough"}
    )

    generated = await maybe_generate_webui_title(
        sessions=sessions,
        session_key="websocket:legacy",
        provider=provider,  # type: ignore[arg-type]
        model="test-model",
    )

    assert generated is False
    assert provider.calls == []
    assert session.metadata["title"] == "How to bake sourdough"


@pytest.mark.asyncio
async def test_rejected_titles_stop_costing_a_call_after_three_turns(tmp_path) -> None:
    sessions = SessionManager(tmp_path)
    provider = _FakeTitleProvider("Can you help me with ATR")
    session = _session_with_exchange(sessions, "websocket:abc")

    for _ in range(6):
        generated = await maybe_generate_webui_title(
            sessions=sessions,
            session_key="websocket:abc",
            provider=provider,  # type: ignore[arg-type]
            model="test-model",
        )
        assert generated is False

    assert len(provider.calls) == 3
    assert "title" not in session.metadata


@pytest.mark.asyncio
async def test_usable_title_after_a_rejection_is_stored(tmp_path) -> None:
    generated, session, provider, sessions = await _generate(tmp_path, "Help me with ATR")
    assert generated is False

    provider.content = "ATR acquisition diligence"
    generated = await maybe_generate_webui_title(
        sessions=sessions,
        session_key="websocket:abc",
        provider=provider,  # type: ignore[arg-type]
        model="test-model",
    )

    assert generated is True
    assert session.metadata["title"] == "ATR acquisition diligence"
    assert "title_generation_attempts" not in session.metadata


@pytest.mark.asyncio
async def test_rename_during_generation_is_not_overwritten(tmp_path) -> None:
    sessions = SessionManager(tmp_path)
    session = _session_with_exchange(sessions, "websocket:abc")

    class _RenamedMeanwhile(_FakeTitleProvider):
        async def chat_stream_with_retry(self, messages, **kwargs):  # type: ignore[override]
            # The owner renames the chat while the title call is in flight.
            assert sessions.set_session_title("websocket:abc", "Board agenda") == "updated"
            return await super().chat_stream_with_retry(messages, **kwargs)

    provider = _RenamedMeanwhile("ATR acquisition diligence")
    generated = await maybe_generate_webui_title(
        sessions=sessions,
        session_key="websocket:abc",
        provider=provider,  # type: ignore[arg-type]
        model="test-model",
    )

    assert generated is False
    assert len(provider.calls) == 1
    assert sessions.get_or_create("websocket:abc").metadata["title"] == "Board agenda"
    assert session.metadata.get("title_user_defined") is True


@pytest.mark.asyncio
async def test_delete_during_generation_does_not_recreate_the_chat(tmp_path) -> None:
    sessions = SessionManager(tmp_path)
    _session_with_exchange(sessions, "websocket:abc")

    class _DeletedMeanwhile(_FakeTitleProvider):
        async def chat_stream_with_retry(self, messages, **kwargs):  # type: ignore[override]
            assert sessions.delete_session("websocket:abc") is True
            return await super().chat_stream_with_retry(messages, **kwargs)

    for content in ("ATR acquisition diligence", "Can you help me with ATR"):
        _session_with_exchange(sessions, "websocket:abc")
        await maybe_generate_webui_title(
            sessions=sessions,
            session_key="websocket:abc",
            provider=_DeletedMeanwhile(content),  # type: ignore[arg-type]
            model="test-model",
        )
        assert sessions.read_session_file("websocket:abc") is None


@pytest.mark.asyncio
async def test_overlapping_rejections_add_up(tmp_path) -> None:
    sessions = SessionManager(tmp_path)
    session = _session_with_exchange(sessions, "websocket:abc")
    release = asyncio.Event()

    class _Held(_FakeTitleProvider):
        async def chat_stream_with_retry(self, messages, **kwargs):  # type: ignore[override]
            await release.wait()
            return await super().chat_stream_with_retry(messages, **kwargs)

    provider = _Held("Can you help me with ATR")
    calls = [
        asyncio.create_task(
            maybe_generate_webui_title(
                sessions=sessions,
                session_key="websocket:abc",
                provider=provider,  # type: ignore[arg-type]
                model="test-model",
            )
        )
        for _ in range(2)
    ]
    await asyncio.sleep(0)
    release.set()
    assert await asyncio.gather(*calls) == [False, False]

    assert session.metadata["title_generation_attempts"] == 2


@pytest.mark.asyncio
async def test_reload_then_rename_during_generation_is_not_overwritten(tmp_path) -> None:
    sessions = SessionManager(tmp_path)
    _session_with_exchange(sessions, "websocket:abc")

    class _ReloadedAndRenamed(_FakeTitleProvider):
        async def chat_stream_with_retry(self, messages, **kwargs):  # type: ignore[override]
            # Compaction drops the cached object; the rename lands on a new one.
            sessions.invalidate("websocket:abc")
            assert sessions.set_session_title("websocket:abc", "Board agenda") == "updated"
            return await super().chat_stream_with_retry(messages, **kwargs)

    generated = await maybe_generate_webui_title(
        sessions=sessions,
        session_key="websocket:abc",
        provider=_ReloadedAndRenamed("ATR acquisition diligence"),  # type: ignore[arg-type]
        model="test-model",
    )

    assert generated is False
    sessions.invalidate("websocket:abc")
    assert sessions.get_or_create("websocket:abc").metadata["title"] == "Board agenda"


@pytest.mark.asyncio
async def test_fork_of_a_renamed_chat_gets_its_own_generated_title(tmp_path) -> None:
    sessions = SessionManager(tmp_path)
    _session_with_exchange(sessions, "websocket:abc")
    assert sessions.set_session_title("websocket:abc", "Board agenda") == "updated"
    forked = sessions.fork_session_before_user_index("websocket:abc", "websocket:fork", 1)
    assert forked is not None
    assert "title" not in forked.metadata
    forked.add_message("user", "now the Meridian term sheet")
    sessions.save(forked)

    generated = await maybe_generate_webui_title(
        sessions=sessions,
        session_key="websocket:fork",
        provider=_FakeTitleProvider("Meridian term sheet"),  # type: ignore[arg-type]
        model="test-model",
    )

    assert generated is True
    assert sessions.get_or_create("websocket:fork").metadata["title"] == "Meridian term sheet"


@pytest.mark.asyncio
async def test_provider_outage_does_not_count_as_an_attempt(tmp_path) -> None:
    sessions = SessionManager(tmp_path)
    session = _session_with_exchange(sessions, "websocket:abc")

    class _Down(_FakeTitleProvider):
        async def chat_stream_with_retry(self, messages, **kwargs):  # type: ignore[override]
            self.calls.append(messages)
            return LLMResponse(content="Error: connection refused", finish_reason="error")

    class _Raises(_FakeTitleProvider):
        async def chat_stream_with_retry(self, messages, **kwargs):  # type: ignore[override]
            raise RuntimeError("boom")

    for provider in (_Down(""), _Raises("")):
        generated = await maybe_generate_webui_title(
            sessions=sessions,
            session_key="websocket:abc",
            provider=provider,  # type: ignore[arg-type]
            model="test-model",
        )
        assert generated is False

    assert "title" not in session.metadata
    assert "title_generation_attempts" not in session.metadata


def test_title_max_chars_is_48() -> None:
    assert TITLE_MAX_CHARS == 48


@pytest.mark.asyncio
async def test_overlong_title_is_truncated_to_max_chars(tmp_path) -> None:
    sessions = SessionManager(tmp_path)
    provider = _FakeTitleProvider("Meridian Robotics acquisition diligence and regulatory review")
    session = _session_with_exchange(sessions, "websocket:abc")

    generated = await maybe_generate_webui_title(
        sessions=sessions,
        session_key="websocket:abc",
        provider=provider,  # type: ignore[arg-type]
        model="test-model",
    )

    assert generated is True
    title = session.metadata["title"]
    assert len(title) <= TITLE_MAX_CHARS


# maybe_generate_webui_title trigger -------------------------------------------


@pytest.mark.asyncio
async def test_title_generated_without_webui_flag(tmp_path) -> None:
    sessions = SessionManager(tmp_path)
    provider = _FakeTitleProvider('"ATR acquisition diligence."')
    session = _session_with_exchange(sessions, "websocket:abc")

    generated = await maybe_generate_webui_title(
        sessions=sessions,
        session_key="websocket:abc",
        provider=provider,  # type: ignore[arg-type]
        model="test-model",
    )

    assert generated is True
    assert session.metadata["title"] == "ATR acquisition diligence"
    assert provider.kwargs[0]["max_tokens"] == TITLE_GENERATION_MAX_TOKENS
    assert provider.kwargs[0]["reasoning_effort"] == TITLE_GENERATION_REASONING_EFFORT


@pytest.mark.asyncio
async def test_shared_room_sessions_get_no_title(tmp_path) -> None:
    sessions = SessionManager(tmp_path)
    provider = _FakeTitleProvider("ATR acquisition diligence")
    _session_with_exchange(
        sessions, "websocket:room1", metadata={"shared_room": True}
    )

    generated = await maybe_generate_webui_title(
        sessions=sessions,
        session_key="websocket:room1",
        provider=provider,  # type: ignore[arg-type]
        model="test-model",
    )

    assert generated is False
    assert provider.calls == []
    assert "title" not in sessions.get_or_create("websocket:room1").metadata


@pytest.mark.asyncio
async def test_non_webui_session_keys_get_no_title(tmp_path) -> None:
    sessions = SessionManager(tmp_path)
    provider = _FakeTitleProvider("ATR acquisition diligence")
    _session_with_exchange(sessions, "telegram:12345")

    generated = await maybe_generate_webui_title(
        sessions=sessions,
        session_key="telegram:12345",
        provider=provider,  # type: ignore[arg-type]
        model="test-model",
    )

    assert generated is False
    assert provider.calls == []


@pytest.mark.asyncio
async def test_user_defined_title_blocks_generation(tmp_path) -> None:
    sessions = SessionManager(tmp_path)
    provider = _FakeTitleProvider("ATR acquisition diligence")
    _session_with_exchange(
        sessions, "websocket:renamed", metadata={"title_user_defined": True}
    )

    generated = await maybe_generate_webui_title(
        sessions=sessions,
        session_key="websocket:renamed",
        provider=provider,  # type: ignore[arg-type]
        model="test-model",
    )

    assert generated is False
    assert provider.calls == []


@pytest.mark.asyncio
async def test_user_edited_title_blocks_generation(tmp_path) -> None:
    sessions = SessionManager(tmp_path)
    provider = _FakeTitleProvider("ATR acquisition diligence")
    _session_with_exchange(
        sessions, "websocket:edited", metadata={"title_user_edited": True}
    )

    generated = await maybe_generate_webui_title(
        sessions=sessions,
        session_key="websocket:edited",
        provider=provider,  # type: ignore[arg-type]
        model="test-model",
    )

    assert generated is False
    assert provider.calls == []


@pytest.mark.asyncio
async def test_existing_generated_title_is_not_regenerated(tmp_path) -> None:
    sessions = SessionManager(tmp_path)
    provider = _FakeTitleProvider("ATR acquisition diligence")
    _session_with_exchange(
        sessions, "websocket:titled", metadata={"title": "Existing subject"}
    )

    generated = await maybe_generate_webui_title(
        sessions=sessions,
        session_key="websocket:titled",
        provider=provider,  # type: ignore[arg-type]
        model="test-model",
    )

    assert generated is False
    assert provider.calls == []


# after-turn wrapper ------------------------------------------------------------


@pytest.mark.asyncio
async def test_after_turn_relaxes_webui_requirement(tmp_path) -> None:
    sessions = SessionManager(tmp_path)
    provider = _FakeTitleProvider('"ATR acquisition diligence."')
    _session_with_exchange(sessions, "websocket:abc")

    generated = await maybe_generate_webui_title_after_turn(
        channel="websocket",
        chat_id="abc",
        metadata={},  # no "webui" flag: the 2.0 app never sends one
        sessions=sessions,
        session_key="websocket:abc",
        provider=provider,  # type: ignore[arg-type]
        model="test-model",
    )

    assert generated is True
    assert sessions.get_or_create("websocket:abc").metadata["title"] == (
        "ATR acquisition diligence"
    )


@pytest.mark.asyncio
async def test_after_turn_ignores_non_websocket_channels(tmp_path) -> None:
    sessions = SessionManager(tmp_path)
    provider = _FakeTitleProvider("ATR acquisition diligence")
    _session_with_exchange(sessions, "websocket:abc")

    generated = await maybe_generate_webui_title_after_turn(
        channel="telegram",
        chat_id="abc",
        metadata={},
        sessions=sessions,
        session_key="websocket:abc",
        provider=provider,  # type: ignore[arg-type]
        model="test-model",
    )

    assert generated is False
    assert provider.calls == []


@pytest.mark.asyncio
async def test_after_turn_ignores_shared_rooms(tmp_path) -> None:
    sessions = SessionManager(tmp_path)
    provider = _FakeTitleProvider("ATR acquisition diligence")
    _session_with_exchange(sessions, "websocket:room1", metadata={"shared_room": True})

    generated = await maybe_generate_webui_title_after_turn(
        channel="websocket",
        chat_id="room1",
        metadata={},
        sessions=sessions,
        session_key="websocket:room1",
        provider=provider,  # type: ignore[arg-type]
        model="test-model",
    )

    assert generated is False
    assert provider.calls == []


# prompt ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prompt_asks_for_subject_first_titles(tmp_path) -> None:
    sessions = SessionManager(tmp_path)
    provider = _FakeTitleProvider("ATR acquisition diligence")
    _session_with_exchange(sessions, "websocket:abc")

    await maybe_generate_webui_title(
        sessions=sessions,
        session_key="websocket:abc",
        provider=provider,  # type: ignore[arg-type]
        model="test-model",
    )

    prompt = provider.calls[0][1]["content"]
    assert "most specific term first" in prompt
    system = provider.calls[0][0]["content"]
    assert "chat titles" in system


# coordinator scheduling ---------------------------------------------------------


class _LoopingProvider(_FakeTitleProvider):
    """Returns a turn body first and the title on the second call."""

    def __init__(self, title: str) -> None:
        super().__init__(title)
        self._turn_done = False

    async def chat_stream_with_retry(
        self, messages: list[dict[str, Any]], **kwargs: Any
    ) -> LLMResponse:
        self.calls.append(messages)
        self.kwargs.append(kwargs)
        if not self._turn_done:
            self._turn_done = True
            return LLMResponse(content="Done", tool_calls=[], finish_reason="stop")
        return LLMResponse(content=self.content, tool_calls=[], finish_reason="stop")


def _attach_coordinator(loop: AgentLoop, bus: MessageBus) -> None:
    coordinator = WebuiTurnCoordinator(
        bus=bus,
        sessions=loop.sessions,
        schedule_background=loop.schedule_background,
    )
    coordinator.subscribe()


async def _run_and_drain_background(loop: AgentLoop, msg: InboundMessage) -> None:
    await run_session(loop, msg)
    # Title generation is scheduled as a background task right after the turn;
    # let those tracked tasks finish before asserting on their side effects.
    pending = [task for task in loop._background_tasks if not task.done()]
    if pending:
        await asyncio.gather(*pending)


@pytest.mark.asyncio
async def test_turn_without_webui_flag_still_schedules_title(tmp_path) -> None:
    bus = MessageBus()
    provider = _LoopingProvider('"ATR acquisition diligence."')
    loop = AgentLoop(
        bus=bus, provider=provider, workspace=tmp_path, model="test-model"
    )
    _attach_coordinator(loop, bus)
    loop.tools.get_definitions = lambda: []

    await _run_and_drain_background(
        loop,
        InboundMessage(
            channel="websocket",
            sender_id="u1",
            chat_id="abc",
            content="can you help me work through the ATR deal diligence",
            metadata={},  # no "webui" flag: the 2.0 app never sends one
        ),
    )

    assert provider.calls, "title provider call never happened"
    assert len(provider.calls) == 2
    session = loop.sessions.get_or_create("websocket:abc")
    assert session.metadata["title"] == "ATR acquisition diligence"
    published: list[Any] = []
    while bus.outbound_size > 0:
        published.append(await bus.consume_outbound())
    assert any(
        isinstance(message.event, SessionUpdatedEvent) for message in published
    )


@pytest.mark.asyncio
async def test_shared_room_turn_does_not_schedule_title(tmp_path) -> None:
    bus = MessageBus()
    provider = _LoopingProvider('"ATR acquisition diligence."')
    loop = AgentLoop(
        bus=bus, provider=provider, workspace=tmp_path, model="test-model"
    )
    _attach_coordinator(loop, bus)
    loop.tools.get_definitions = lambda: []
    session = loop.sessions.get_or_create("websocket:room2")
    session.metadata["shared_room"] = True
    loop.sessions.save(session)

    await _run_and_drain_background(
        loop,
        InboundMessage(
            channel="websocket",
            sender_id="u1",
            chat_id="room2",
            content="hello",
            metadata={},
        ),
    )

    assert len(provider.calls) == 1, "only the turn itself should call the provider"
    assert "title" not in session.metadata


@pytest.mark.asyncio
async def test_generated_request_shaped_title_is_not_stored(tmp_path) -> None:
    bus = MessageBus()
    provider = _LoopingProvider("Can you help me with ATR")
    loop = AgentLoop(
        bus=bus, provider=provider, workspace=tmp_path, model="test-model"
    )
    _attach_coordinator(loop, bus)
    loop.tools.get_definitions = lambda: []

    await _run_and_drain_background(
        loop,
        InboundMessage(
            channel="websocket",
            sender_id="u1",
            chat_id="abc",
            content="can you help me work through the ATR deal diligence",
            metadata={},
        ),
    )

    assert len(provider.calls) == 2
    session = loop.sessions.get_or_create("websocket:abc")
    assert "title" not in session.metadata


@pytest.mark.asyncio
async def test_command_turn_does_not_generate_title(tmp_path) -> None:
    bus = MessageBus()
    provider = _LoopingProvider('"ATR acquisition diligence."')
    loop = AgentLoop(
        bus=bus, provider=provider, workspace=tmp_path, model="test-model"
    )
    _attach_coordinator(loop, bus)
    loop.tools.get_definitions = lambda: []

    await _run_and_drain_background(
        loop,
        InboundMessage(
            channel="websocket",
            sender_id="u1",
            chat_id="abc",
            content="/model",
            metadata={},
        ),
    )

    session = loop.sessions.get_or_create("websocket:abc")
    # A command-only turn persists just _command messages, so there is no
    # user exchange to name: the command reply needs no model call and no
    # title call may happen at all.
    assert provider.calls == []
    assert "title" not in session.metadata
