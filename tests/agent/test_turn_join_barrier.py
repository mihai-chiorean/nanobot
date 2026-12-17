"""The join barrier: a message joins a running turn only under its authority (MIT-1827 step 4).

A message that arrives while a turn of the same session runs is drained into
that turn by ``_drain_pending``. It joins only when the authority admission
would give it (the session's stored value, up to date with its file, and the
message's own grant) equals the running turn's. Otherwise it waits, in FIFO
order, for its own turn and its own admission. Each turn here starts with a
model step that calls a tool, so a joined message reaches the running turn's
second request and a held one gets a request of its own.
"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from nanobot.agent.loop import AgentLoop
from nanobot.agent.tools.base import Tool
from nanobot.agent.turn_authority import (
    TURN_AUTHORITY_METADATA_KEY,
    TURN_GRANT_METADATA_KEY,
    TurnAuthority,
)
from nanobot.bus.events import InboundMessage
from nanobot.bus.queue import MessageBus
from nanobot.providers.base import GenerationSettings, LLMResponse, LLMUsage, ToolCallRequest
from nanobot.session.manager import JsonlSessionStore, SessionManager

SKILL = "fare-watch"
KEY = "websocket:work-chat"
CHAT = "work-chat"
SPY_READ_ONLY = TurnAuthority(tools=frozenset({"spy_read"})).to_stored()


class _Spy(Tool):
    def __init__(self, name: str, *, read_only: bool) -> None:
        self._name = name
        self._read_only = read_only

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"{self._name} spy"

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {"note": {"type": "string"}}}

    @property
    def read_only(self) -> bool:
        return self._read_only

    async def execute(self, **kwargs: Any) -> str:
        return "ok"


def _llm(content: str = "done", tool_calls: list[ToolCallRequest] | None = None) -> LLMResponse:
    return LLMResponse(
        content=content,
        tool_calls=tool_calls or [],
        usage=LLMUsage.reported(input_tokens=1, output_tokens=1),
    )


class _Model:
    """Every turn's first request calls ``spy_read``; the first one waits for ``release``."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.holding = asyncio.Event()
        self.release = asyncio.Event()
        self.hold_next = False

    async def __call__(self, **kwargs: Any) -> LLMResponse:
        self.calls.append(dict(kwargs))
        if self.hold_next:
            self.hold_next = False
            self.holding.set()
            await self.release.wait()
        messages = kwargs.get("messages") or []
        # A turn's first request (a user row not right after a tool result)
        # calls the tool; a request with a joined row after the tool result,
        # or with the result alone, answers.
        if (
            messages
            and messages[-1].get("role") == "user"
            and (len(messages) < 2 or messages[-2].get("role") != "tool")
        ):
            return _llm(
                "",
                [ToolCallRequest(id=f"call_{len(self.calls)}", name="spy_read", arguments={})],
            )
        return _llm(f"reply {len(self.calls)}")


def _loop(workspace: Path, model: _Model) -> AgentLoop:
    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.generation = GenerationSettings()
    provider.chat_stream_with_retry = model
    loop = AgentLoop(
        bus=MessageBus(),
        provider=provider,
        workspace=workspace,
        model="test-model",
        session_manager=SessionManager(workspace),
        memory_index_enabled=False,
    )
    loop.auto_compact.prepare_session = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda session, key: (session, None)
    )
    loop.runtime_resolver.model = "test-model"
    loop.runner.provider = provider
    for spy in (_Spy("spy_read", read_only=True), _Spy("spy_write", read_only=False)):
        loop.tools.register(spy)
    return loop


def _write_skill(workspace: Path, name: str = SKILL, allowed: str = "spy_read") -> None:
    folder = workspace / "skills" / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Watch fares.\nallowed-tools: {allowed}\n---\n\nWatch fares.\n",
        encoding="utf-8",
    )


def _offered(call: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for schema in call.get("tools") or []:
        function = schema.get("function") if isinstance(schema, dict) else None
        if isinstance(function, dict) and isinstance(function.get("name"), str):
            names.add(function["name"])
    return names


def _text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content if isinstance(part, dict))
    return ""


def _carries(call: dict[str, Any], text: str) -> bool:
    return any(
        message.get("role") == "user" and text in _text(message)
        for message in call.get("messages") or []
    )


def _stored(workspace: Path) -> Any:
    record = SessionManager(workspace).read_session_metadata(KEY)
    assert record is not None
    return record["metadata"].get(TURN_AUTHORITY_METADATA_KEY)


def _message(text: str, *, channel: str = "websocket", **metadata: Any) -> InboundMessage:
    return InboundMessage(
        channel=channel,
        sender_id="subagent" if channel == "system" else "owner",
        chat_id=CHAT,
        content=text,
        metadata=metadata,
        session_key_override=KEY,
    )


async def _until(predicate: Any, what: str) -> None:
    for _ in range(1000):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"timed out waiting for {what}")


async def _run_with_followups(
    loop: AgentLoop,
    model: _Model,
    followups: list[InboundMessage],
    *,
    while_held: Any = None,
) -> list[str]:
    """Hold turn A's first request, queue *followups* behind it, then let it go.

    Returns the replies, in order, once the session is idle again.
    """
    model.hold_next = True
    runner = asyncio.create_task(loop.run())
    replies: list[str] = []
    try:
        await loop.bus.publish_inbound(_message("question A"))
        await asyncio.wait_for(model.holding.wait(), timeout=10)
        if while_held is not None:
            while_held()
        for followup in followups:
            await loop.bus.publish_inbound(followup)
        await _until(
            lambda: (
                (queue := loop._pending_queues.get(KEY)) is not None  # pyright: ignore[reportPrivateUsage]
                and queue.qsize() == len(followups)
            ),
            "the follow-ups to wait behind turn A",
        )
        model.release.set()
        await _until(
            lambda: KEY not in loop._pending_queues  # pyright: ignore[reportPrivateUsage]
            and loop.bus.inbound.qsize() == 0,
            "the session to go idle",
        )
        while not loop.bus.outbound.empty():
            out = loop.bus.outbound.get_nowait()
            if isinstance(out.content, str) and out.content:
                replies.append(out.content)
    finally:
        loop._running = False  # pyright: ignore[reportPrivateUsage]
        runner.cancel()
        with contextlib.suppress(BaseException):
            await runner
    return replies


async def _scope_session(loop: AgentLoop, model: _Model, grant: dict[str, Any]) -> None:
    """A first turn that stores *grant* with the session; its requests are dropped."""
    await loop.process_direct(
        "set up", session_key=KEY, channel="websocket", chat_id=CHAT,
        metadata={TURN_GRANT_METADATA_KEY: grant},
    )
    model.calls.clear()


# -- the barrier holds a message whose authority differs ---------------------------


@pytest.mark.asyncio
async def test_a_scoped_message_queued_during_an_unscoped_turn_runs_as_its_own_turn(
    tmp_path: Path,
) -> None:
    model = _Model()
    loop = _loop(tmp_path, model)
    grant = {TURN_GRANT_METADATA_KEY: {"allowed_tools": "spy_read"}}

    await _run_with_followups(loop, model, [_message("scoped B", **grant)])

    # A: its tool step, then its answer without B. B: a turn of its own.
    assert len(model.calls) == 4
    assert not any(_carries(call, "scoped B") for call in model.calls[:2])
    assert {"spy_read", "spy_write"} <= _offered(model.calls[1])
    assert _carries(model.calls[2], "scoped B")
    assert _offered(model.calls[2]) == {"spy_read"}
    assert _offered(model.calls[3]) == {"spy_read"}
    # B's own admission stored it: the session is scoped from now on.
    assert _stored(tmp_path) == SPY_READ_ONLY


@pytest.mark.parametrize("with_equal_grant", [False, True])
@pytest.mark.asyncio
async def test_an_equal_authority_still_joins(tmp_path: Path, with_equal_grant: bool) -> None:
    model = _Model()
    loop = _loop(tmp_path, model)
    await _scope_session(loop, model, {"allowed_tools": "spy_read"})
    metadata = (
        {TURN_GRANT_METADATA_KEY: {"allowed_tools": "spy_read spy_write"}}
        if with_equal_grant
        else {}
    )

    await _run_with_followups(loop, model, [_message("plain B", **metadata)])

    # One turn: B joins A's second request, under the same authority.
    assert len(model.calls) == 2
    assert _carries(model.calls[1], "plain B")
    assert _offered(model.calls[0]) == _offered(model.calls[1]) == {"spy_read"}


@pytest.mark.asyncio
async def test_an_unscoped_follow_up_still_joins_an_unscoped_turn(tmp_path: Path) -> None:
    model = _Model()
    loop = _loop(tmp_path, model)

    await _run_with_followups(loop, model, [_message("plain B")])

    assert len(model.calls) == 2
    assert _carries(model.calls[1], "plain B")
    assert _offered(model.calls[0]) == _offered(model.calls[1])
    assert _stored(tmp_path) is None


# -- the message's own authority is read fresh, for every kind of message -----------


def _narrow_on_disk(workspace: Path) -> None:
    """Another manager (another process on the same directory) scopes the session."""
    assert SessionManager(workspace).update_session_metadata(
        KEY, {TURN_AUTHORITY_METADATA_KEY: SPY_READ_ONLY}, fsync=True
    )


@pytest.mark.asyncio
async def test_a_follow_up_after_another_writer_narrowed_the_session_waits(
    tmp_path: Path,
) -> None:
    model = _Model()
    loop = _loop(tmp_path, model)
    await loop.process_direct("set up", session_key=KEY, channel="websocket", chat_id=CHAT)
    model.calls.clear()

    await _run_with_followups(
        loop, model, [_message("plain B")], while_held=lambda: _narrow_on_disk(tmp_path)
    )

    # A was admitted unscoped and keeps that; B gets the narrower stored value.
    assert len(model.calls) == 4
    assert not _carries(model.calls[1], "plain B")
    assert _offered(model.calls[2]) == {"spy_read"}
    assert _stored(tmp_path) == SPY_READ_ONLY


@pytest.mark.asyncio
async def test_a_subagent_result_after_another_writer_narrowed_the_session_waits(
    tmp_path: Path,
) -> None:
    """Not only user input: a system message passes the same barrier."""
    model = _Model()
    loop = _loop(tmp_path, model)
    await loop.process_direct("set up", session_key=KEY, channel="websocket", chat_id=CHAT)
    model.calls.clear()
    result = _message(
        "subagent result R",
        channel="system",
        injected_event="subagent_result",
        subagent_task_id="sub-1",
    )

    await _run_with_followups(
        loop, model, [result], while_held=lambda: _narrow_on_disk(tmp_path)
    )

    assert len(model.calls) >= 3
    assert not _carries(model.calls[1], "subagent result R")
    held = [call for call in model.calls[2:] if _carries(call, "subagent result R")]
    assert held and all(_offered(call) == {"spy_read"} for call in held)


# -- a refused authority holds the message without dropping what came before ---------


@pytest.mark.asyncio
async def test_a_follow_up_that_refuses_waits_and_the_one_before_it_still_joins(
    tmp_path: Path,
) -> None:
    model = _Model()
    loop = _loop(tmp_path, model)
    refused = _message("refused C", **{TURN_GRANT_METADATA_KEY: {"skill": "no-such-skill"}})

    replies = await _run_with_followups(loop, model, [_message("plain B"), refused])

    # B joins A; C waits for its own turn, which is refused before any request.
    assert len(model.calls) == 2
    assert _carries(model.calls[1], "plain B")
    assert not any(_carries(call, "refused C") for call in model.calls)
    assert any("could not be confirmed" in reply for reply in replies), replies
    assert _stored(tmp_path) is None


@pytest.mark.asyncio
async def test_a_follow_up_in_a_session_whose_skill_went_away_waits_and_is_refused(
    tmp_path: Path,
) -> None:
    _write_skill(tmp_path)
    model = _Model()
    loop = _loop(tmp_path, model)
    await _scope_session(loop, model, {"skill": SKILL})

    replies = await _run_with_followups(
        loop,
        model,
        [_message("plain B")],
        while_held=lambda: shutil.rmtree(tmp_path / "skills" / SKILL),
    )

    # A was admitted while the skill existed; B resolves now, and refuses.
    assert len(model.calls) == 2
    assert not any(_carries(call, "plain B") for call in model.calls)
    assert any("could not be confirmed" in reply for reply in replies), replies


# -- the unrestricted path: no added session-file read, same writes ------------------


def _count_reads() -> tuple[list[str], Any]:
    reads: list[str] = []
    real_read = JsonlSessionStore._read_metadata_unlocked  # pyright: ignore[reportPrivateUsage]
    real_load = JsonlSessionStore._load_unlocked  # pyright: ignore[reportPrivateUsage]

    def read(self: Any, key: str) -> Any:
        reads.append(key)
        return real_read(self, key)

    def load(self: Any, key: str) -> Any:
        reads.append(key)
        return real_load(self, key)

    JsonlSessionStore._read_metadata_unlocked = read  # type: ignore[method-assign]
    JsonlSessionStore._load_unlocked = load  # type: ignore[method-assign]

    def restore() -> None:
        JsonlSessionStore._read_metadata_unlocked = real_read  # type: ignore[method-assign]
        JsonlSessionStore._load_unlocked = real_load  # type: ignore[method-assign]

    return reads, restore


@pytest.mark.asyncio
async def test_an_unscoped_join_reads_no_session_file_and_writes_as_before(
    tmp_path: Path,
) -> None:
    model = _Model()
    loop = _loop(tmp_path, model)
    await loop.process_direct("set up", session_key=KEY, channel="websocket", chat_id=CHAT)
    saves: list[bool] = []
    updates: list[dict[str, Any]] = []
    real_save = loop.sessions.save
    real_update = loop.sessions.update_session_metadata

    def save(session: Any, *, fsync: bool = False) -> None:
        saves.append(fsync)
        real_save(session, fsync=fsync)

    def update(key: str, values: dict[str, Any], **kwargs: Any) -> bool:
        updates.append(values)
        return real_update(key, values, **kwargs)

    loop.sessions.save = save  # type: ignore[method-assign]
    loop.sessions.update_session_metadata = update  # type: ignore[method-assign]
    reads, restore = _count_reads()
    try:
        await _run_with_followups(loop, model, [_message("plain B")])
    finally:
        restore()

    assert _carries(model.calls[-1], "plain B")
    assert reads == BASE_JOIN_READS
    assert (len(saves), saves.count(True), len(updates)) == BASE_JOIN_WRITES
    assert all(TURN_AUTHORITY_METADATA_KEY not in values for values in updates)


# Measured on ziggy-main before step 4 (a15e55e4) with this test's turn: A, a
# tool step, B joined into A's second request.
BASE_JOIN_READS: list[str] = []
BASE_JOIN_WRITES = (3, 0, 3)
