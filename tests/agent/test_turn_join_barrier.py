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
from nanobot.session.keys import UNIFIED_SESSION_KEY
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


def _loop(workspace: Path, model: Any, *, unified: bool = False) -> AgentLoop:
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
        unified_session=unified,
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


def _stored(workspace: Path, key: str = KEY) -> Any:
    record = SessionManager(workspace).read_session_metadata(key)
    assert record is not None
    return record["metadata"].get(TURN_AUTHORITY_METADATA_KEY)


def _message(
    text: str,
    *,
    channel: str = "websocket",
    sender_id: str | None = None,
    input_role: str | None = None,
    routed: bool = True,
    **metadata: Any,
) -> InboundMessage:
    """A message into ``KEY``; ``routed=False`` leaves the key to unified routing."""
    return InboundMessage(
        channel=channel,
        sender_id=sender_id or ("subagent" if channel == "system" else "owner"),
        chat_id=CHAT,
        content=text,
        metadata=metadata,
        session_key_override=KEY if routed else None,
        input_role=input_role,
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
    first: InboundMessage | None = None,
    key: str = KEY,
) -> list[str]:
    """Hold turn A's first request, queue *followups* behind it, then let it go.

    Returns the replies, in order, once the session is idle again.
    """
    model.hold_next = True
    runner = asyncio.create_task(loop.run())
    replies: list[str] = []
    try:
        await loop.bus.publish_inbound(first or _message("question A"))
        await asyncio.wait_for(model.holding.wait(), timeout=10)
        if while_held is not None:
            while_held()
        for followup in followups:
            await loop.bus.publish_inbound(followup)
        await _until(
            lambda: (
                (queue := loop._pending_queues.get(key)) is not None  # pyright: ignore[reportPrivateUsage]
                and queue.qsize() == len(followups)
            ),
            "the follow-ups to wait behind turn A",
        )
        model.release.set()
        await _until(
            lambda: key not in loop._pending_queues  # pyright: ignore[reportPrivateUsage]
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


def _narrow_on_disk(workspace: Path, key: str = KEY) -> None:
    """Another manager (another process on the same directory) scopes the session."""
    assert SessionManager(workspace).update_session_metadata(
        key, {TURN_AUTHORITY_METADATA_KEY: SPY_READ_ONLY}, fsync=True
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


SYSTEM_MESSAGES = {
    "subagent result": {
        "sender_id": "subagent",
        "injected_event": "subagent_result",
        "subagent_task_id": "sub-1",
    },
    # ``send_session_message`` and its reply timeout: system channel, user role.
    "session message": {"sender_id": "session", "input_role": "user"},
    "session reply timeout": {"sender_id": "session_timeout", "input_role": "user"},
}


@pytest.mark.parametrize("kind", list(SYSTEM_MESSAGES))
@pytest.mark.asyncio
async def test_a_system_message_after_another_writer_narrowed_the_session_waits(
    tmp_path: Path, kind: str
) -> None:
    """Not only WebSocket input: system messages pass the same barrier."""
    model = _Model()
    loop = _loop(tmp_path, model)
    await loop.process_direct("set up", session_key=KEY, channel="websocket", chat_id=CHAT)
    model.calls.clear()
    result = _message("system message R", channel="system", **SYSTEM_MESSAGES[kind])
    # A user-role system message behind a WebSocket turn is already held by the
    # workspace-scope check (scope is per channel); behind a turn that a session
    # message started, only the authority barrier decides.
    first = (
        _message("question A", channel="system", sender_id="session", input_role="user")
        if SYSTEM_MESSAGES[kind].get("input_role") == "user"
        else None
    )

    await _run_with_followups(
        loop, model, [result], while_held=lambda: _narrow_on_disk(tmp_path), first=first
    )

    assert len(model.calls) >= 3
    assert not _carries(model.calls[1], "system message R")
    held = [call for call in model.calls[2:] if _carries(call, "system message R")]
    assert held and all(_offered(call) == {"spy_read"} for call in held)


def _other_chat(text: str) -> InboundMessage:
    # Same channel as turn A, so the workspace-scope barrier (per channel)
    # does not decide it; another chat, routed to the shared key.
    return InboundMessage(channel="telegram", sender_id="owner", chat_id="4712", content=text)


@pytest.mark.asyncio
async def test_unified_routing_holds_a_message_from_another_channel_after_a_narrowing(
    tmp_path: Path,
) -> None:
    """One shared key: a message from another chat behind a running turn meets the barrier."""
    model = _Model()
    loop = _loop(tmp_path, model, unified=True)
    await loop.process_direct(
        "set up", session_key=UNIFIED_SESSION_KEY, channel="telegram", chat_id="4711"
    )
    model.calls.clear()
    telegram = InboundMessage(
        channel="telegram", sender_id="owner", chat_id="4711", content="question A"
    )

    await _run_with_followups(
        loop,
        model,
        [_other_chat("other chat B")],
        while_held=lambda: _narrow_on_disk(tmp_path, UNIFIED_SESSION_KEY),
        first=telegram,
        key=UNIFIED_SESSION_KEY,
    )

    assert len(model.calls) == 4
    assert not _carries(model.calls[1], "other chat B")
    assert _carries(model.calls[2], "other chat B")
    assert _offered(model.calls[2]) == {"spy_read"}


@pytest.mark.asyncio
async def test_under_unified_routing_an_equal_message_from_another_channel_joins(
    tmp_path: Path,
) -> None:
    model = _Model()
    loop = _loop(tmp_path, model, unified=True)
    telegram = InboundMessage(
        channel="telegram", sender_id="owner", chat_id="4711", content="question A"
    )

    await _run_with_followups(
        loop, model, [_other_chat("other chat B")], first=telegram,
        key=UNIFIED_SESSION_KEY,
    )

    assert len(model.calls) == 2
    assert _carries(model.calls[1], "other chat B")


# -- FIFO: a held message is never overtaken -----------------------------------------


@pytest.mark.asyncio
async def test_a_joinable_message_behind_a_held_one_does_not_overtake_it(
    tmp_path: Path,
) -> None:
    model = _Model()
    loop = _loop(tmp_path, model)
    held = _message("held H", **{TURN_GRANT_METADATA_KEY: {"allowed_tools": "spy_read"}})

    await _run_with_followups(loop, model, [held, _message("joinable J")])

    # Neither reaches turn A; H runs first, J after it (it joins H's turn,
    # whose authority is now its own), each delivered once.
    assert not any(_carries(call, "held H") or _carries(call, "joinable J") for call in model.calls[:2])
    first_h = next(i for i, call in enumerate(model.calls) if _carries(call, "held H"))
    first_j = next(i for i, call in enumerate(model.calls) if _carries(call, "joinable J"))
    assert first_h <= first_j
    # In the request that carries both, H comes first.
    user_text = "\n".join(
        _text(m) for m in model.calls[first_j].get("messages") or [] if m.get("role") == "user"
    )
    assert user_text.index("held H") < user_text.index("joinable J")
    assert all(_offered(call) == {"spy_read"} for call in model.calls[first_h:])
    loop.sessions.invalidate(KEY)
    users = [
        _text(row)
        for row in loop.sessions.get_or_create(KEY).messages
        if row.get("role") == "user"
    ]
    assert [u for u in users if u.startswith(("question A", "held H", "joinable J"))] == [
        "question A",
        "held H",
        "joinable J",
    ]


# -- a restricted parent: its real child's announcement joins at the terminal wait ----


@pytest.mark.asyncio
async def test_a_real_childs_announcement_joins_its_restricted_parent(tmp_path: Path) -> None:
    child_may_finish = asyncio.Event()
    calls: list[dict[str, Any]] = []

    async def model(**kwargs: Any) -> LLMResponse:
        calls.append(dict(kwargs))
        messages = kwargs.get("messages") or []
        if "spawn" not in _offered(kwargs):
            # The child: its registry has no ``spawn``.
            await child_may_finish.wait()
            return _llm("child found three fares")
        last = messages[-1] if messages else {}
        if last.get("role") == "tool":
            # The parent has the spawn result and is about to end its step:
            # the runner waits at the terminal wait for the running child.
            child_may_finish.set()
            return _llm("waiting for the child")
        if "child found three fares" in _text(last):
            return _llm("parent done")
        return _llm(
            "",
            [ToolCallRequest(id="call_spawn", name="spawn", arguments={"task": "find fares"})],
        )

    loop = _loop(tmp_path, model)
    authority = TurnAuthority(tools=frozenset({"spy_read", "spawn"}))
    session = loop.sessions.get_or_create(KEY)
    session.metadata[TURN_AUTHORITY_METADATA_KEY] = authority.to_stored()
    loop.sessions.save(session)
    roots: list[str] = []
    real_process = loop._process_message  # pyright: ignore[reportPrivateUsage]

    async def process(msg: InboundMessage, *args: Any, **kwargs: Any) -> Any:
        roots.append(msg.content)
        return await real_process(msg, *args, **kwargs)

    loop._process_message = process  # type: ignore[method-assign]
    runner = asyncio.create_task(loop.run())
    try:
        await loop.bus.publish_inbound(_message("question A"))
        await _until(
            lambda: any(
                "child found three fares" in _text((c.get("messages") or [{}])[-1])
                and "spawn" in _offered(c)
                for c in calls
            ),
            "the announcement to reach the parent",
        )
        await _until(
            lambda: KEY not in loop._pending_queues  # pyright: ignore[reportPrivateUsage]
            and loop.subagents.get_running_count_by_session(KEY) == 0,
            "the session to go idle",
        )
    finally:
        loop._running = False  # pyright: ignore[reportPrivateUsage]
        runner.cancel()
        with contextlib.suppress(BaseException):
            await runner

    parent = [call for call in calls if "spawn" in _offered(call)]
    assert len(parent) == 3
    # One turn: the announcement joined the parent's turn at the terminal wait.
    assert roots == ["question A"]
    assert _carries(parent[2], "child found three fares")
    assert _offered(parent[2]) == {"spy_read", "spawn"}
    child = [call for call in calls if "spawn" not in _offered(call)]
    assert child and all(_offered(call) <= {"spy_read"} for call in child)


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


# -- why an ephemeral turn is never restricted (see the Temporary Chat ingress test) ---


def test_the_grant_senders_use_their_own_session_keys(tmp_path: Path) -> None:
    """The only senders of a grant or ``read_only`` key today run in their own
    sessions (``work:`` and ``cron:``), never in a Temporary Chat's key, which is
    the one ephemeral session with a pending queue."""
    from nanobot.cron.types import CronJob
    from nanobot.cron.work_runner import work_session_key
    from nanobot.work.store import WorkStore

    store = WorkStore(tmp_path)
    task = store.create_task(chat_id="chat-1", content="watch fares", read_only=True)
    assert task["session_key"].startswith("work:")
    assert work_session_key(CronJob(id="job-1", name="fares")).startswith("cron:")
