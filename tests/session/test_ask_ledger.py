"""The ask ledger: facts, states, storage and change notification (MIT-2368).

All sessions, ids, questions and answers are invented.
"""

from __future__ import annotations

import ast
import asyncio
import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from loguru import logger

from nanobot.agent.loop import AgentLoop
from nanobot.agent.tools.base import Tool
from nanobot.bus.events import InboundMessage
from nanobot.bus.queue import MessageBus
from nanobot.providers.base import GenerationSettings, LLMResponse, ToolCallRequest
from nanobot.session import ask_ledger
from nanobot.session.ask_ledger import (
    ASK_ANSWER_TURN_ID_KEY,
    ASK_LEDGER_MAX_ASKS,
    ASK_LEDGER_RECORD_FIELD,
    active_resume,
    ask_state,
    build_ask_ledger,
    compute_ask_facts,
    stored_ask_ledger,
)
from nanobot.session.manager import Session, SessionManager
from nanobot.session.recovery import RUNTIME_CHECKPOINT_KEY, restore_runtime_checkpoint

NOW = datetime(2030, 1, 2, 12, 0, tzinfo=timezone.utc)
QUESTION = "Which colour should the invented widget be?"


def _ts(hours_ago: float, base: datetime = NOW) -> str:
    return (base - timedelta(hours=hours_ago)).isoformat()


def _call(call_id: str, name: str = "ask_user", question: str = QUESTION) -> dict[str, Any]:
    args = {"question": question, "options": ["Blue", "Green"]} if name == "ask_user" else {}
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def _asked(call_id: str, hours_ago: float | None, *, turn_id: str | None = None, extra_calls: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    row: dict[str, Any] = {
        "role": "assistant",
        "content": "",
        "tool_calls": [*(extra_calls or []), _call(call_id)],
    }
    if hours_ago is not None:
        row["timestamp"] = _ts(hours_ago)
    if turn_id is not None:
        row["turn_id"] = turn_id
    return row


def _tool(call_id: str, content: str, hours_ago: float, **extra: Any) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "name": "ask_user", "content": content, "timestamp": _ts(hours_ago), **extra}


def _user(text: str, hours_ago: float) -> dict[str, Any]:
    return {"role": "user", "content": text, "timestamp": _ts(hours_ago)}


def _states(session: Session, now: datetime = NOW) -> dict[str, Any]:
    facts = compute_ask_facts(session)
    return ask_state(facts, session_key=session.key, now=now)


def _by_id(blob: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["call_id"]: item for item in blob["asks"]}


# -- facts and states ------------------------------------------------------


def test_ask_ledger_states_unit() -> None:
    """Every state and reason from one hand-built transcript, at a fixed clock."""
    session = Session(key="websocket:unit")
    session.messages = [
        _user("start", 40),
        _asked("call_archived", 39, turn_id="t-archived"),
        {"role": "user", "content": "[summary]", "_hidden_history": True, "timestamp": _ts(30)},
        _user("next", 10),
        _asked("call_answered", 9, turn_id="t-1"),
        _tool("call_answered", "Blue", 8, **{ASK_ANSWER_TURN_ID_KEY: "t-2"}),
        _asked("call_legacy", 7, turn_id="t-3"),
        _tool("call_legacy", "Green", 6),
        _asked("call_interrupted", 5, extra_calls=[_call("call_exec", "exec")]),
        {"role": "tool", "tool_call_id": "call_exec", "name": "exec", "content": "Error: Task interrupted before this tool finished.", "_recovery_interrupted": True, "timestamp": _ts(5)},
        _tool("call_interrupted", "Error: Task interrupted before this tool finished.", 5, _recovery_interrupted=True),
        _asked("call_error", 4),
        _tool("call_error", "Error: Tool 'ask_user' is unavailable in a scheduled run", 4),
        _user("again", 3),
        _asked("call_parked", 2, turn_id="t-4"),
        _asked("call_waiting", 1, turn_id="t-5"),
    ]
    session.last_archived = 2
    blob = _states(session)
    states = _by_id(blob)
    assert states["call_archived"]["state"] == "expired"
    assert states["call_archived"]["reason"] == "archived"
    assert states["call_answered"] == {
        "call_id": "call_answered",
        "turn_id": "t-1",
        "asked_at": _ts(9),
        "state": "answered",
        "answered_turn_id": "t-2",
        "answered_at": _ts(8),
    }
    assert states["call_legacy"]["state"] == "answered"
    assert states["call_legacy"]["answered_turn_id"] is None
    assert states["call_interrupted"]["state"] == "not_asked"
    assert states["call_interrupted"]["reason"] == "interrupted"
    assert states["call_error"]["state"] == "not_asked"
    assert states["call_error"]["reason"] == "error"
    assert states["call_parked"]["state"] == "parked"
    assert states["call_waiting"]["state"] == "waiting"
    assert blob["waiting"] == {
        "call_id": "call_waiting",
        "turn_id": "t-5",
        "question": QUESTION,
        "options": ["Blue", "Green"],
        "asked_at": _ts(1),
        "expires_at": (NOW - timedelta(hours=1) + timedelta(hours=24)).isoformat(),
    }
    # The question text is only ever carried for the waiting call.
    assert all("question" not in item for item in blob["asks"])
    assert blob["as_of"] == NOW.isoformat()


def test_expiry_age_and_superseded() -> None:
    session = Session(key="websocket:old")
    session.messages = [_user("go", 30), _asked("call_q1", 28), _asked("call_q2", 26)]
    blob = _states(session)
    assert blob["waiting"] is None
    states = _by_id(blob)
    assert (states["call_q2"]["state"], states["call_q2"]["reason"]) == ("expired", "age")
    assert (states["call_q1"]["state"], states["call_q1"]["reason"]) == ("expired", "superseded")


def test_expiry_boundary_is_strictly_after_24h() -> None:
    session = Session(key="websocket:edge")
    session.messages = [_user("go", 25), _asked("call_a", 24)]
    assert _states(session)["waiting"] is not None  # exactly 24 h: not yet
    assert _states(session, NOW + timedelta(seconds=1))["waiting"] is None


def test_missing_timestamp_never_expires() -> None:
    session = Session(key="websocket:nots")
    session.messages = [_user("go", 50), _asked("call_a", None)]
    blob = _states(session, NOW + timedelta(days=30))
    assert blob["waiting"]["call_id"] == "call_a"
    assert blob["waiting"]["expires_at"] is None


def test_naive_timestamps_are_local_time() -> None:
    local_now = datetime.now()
    session = Session(key="websocket:naive")
    session.messages = [
        {"role": "user", "content": "go", "timestamp": (local_now - timedelta(hours=2)).isoformat()},
        {**_asked("call_a", None), "timestamp": (local_now - timedelta(hours=23)).isoformat()},
    ]
    blob = ask_state(compute_ask_facts(session), session_key=session.key)
    assert blob["waiting"]["call_id"] == "call_a"
    # Emitted with an offset, never naive.
    assert datetime.fromisoformat(blob["waiting"]["asked_at"]).tzinfo is not None


def test_bound_keeps_the_open_call_a_reply_would_answer() -> None:
    messages: list[dict[str, Any]] = [_user("go", 20), _asked("call_open", 10)]
    for index in range(ASK_LEDGER_MAX_ASKS + 5):
        messages.append(_asked(f"call_{index}", 9))
        messages.append(_tool(f"call_{index}", "ok", 9))
    facts = build_ask_ledger(messages, messages)
    assert len(facts["asks"]) == ASK_LEDGER_MAX_ASKS
    assert facts["pending_call_id"] == "call_open"
    assert any(entry["call_id"] == "call_open" for entry in facts["asks"])
    assert ask_state(facts, session_key=None, now=NOW)["waiting"]["call_id"] == "call_open"


def test_shared_room_session_reports_no_open_question() -> None:
    session = Session(key="websocket:room", metadata={"shared_room": True})
    session.messages = [_user("go", 2), _asked("call_a", 1)]
    assert compute_ask_facts(session) is None


# -- resume path and ledger agree -------------------------------------------


def test_resume_detection_matches_ledger() -> None:
    """The recorded table, read through the ledger: same decision on every row.

    Rows whose turn-level gates refuse the reply (system turn, blank text,
    room, continuation, ephemeral, unsaved session) still have a session-level
    answer; for every other row the ledger's ``waiting`` must be exactly what
    the runtime resumed.
    """
    from agent.test_ask_user_resume_table import ROWS, _context, detect

    gated = {
        "blank_reply",
        "system_turn",
        "shared_room_turn",
        "internal_continuation",
        "ephemeral",
        "not_persisted",
    }
    for row in ROWS:
        assert detect(row) == row.expected, row.name
        if row.name in gated:
            continue
        ctx = _context(row)
        facts = build_ask_ledger(ctx.session.messages, ctx.history)
        waiting = ask_state(facts, session_key=None)["waiting"]
        assert (waiting["call_id"] if waiting else None) == row.expected, row.name


# -- storage -----------------------------------------------------------------


def _first_line(manager: SessionManager, key: str) -> dict[str, Any]:
    path = manager._get_session_path(key)  # pyright: ignore[reportPrivateUsage]
    return json.loads(path.read_text(encoding="utf-8").splitlines()[0])


def _assert_in_step(manager: SessionManager, key: str) -> dict[str, Any]:
    """The stored ledger equals a fresh computation from the stored transcript."""
    stored = stored_ask_ledger(_first_line(manager, key).get(ASK_LEDGER_RECORD_FIELD))
    assert stored is not None, "a full write left no ask ledger"
    loaded = SessionManager(manager.workspace).read_session_snapshot(key)
    assert loaded is not None
    fresh = compute_ask_facts(loaded) or build_ask_ledger([], [])
    assert {k: stored[k] for k in ("v", "pending_call_id", "resuming", "asks")} == {
        k: fresh[k] for k in ("v", "pending_call_id", "resuming", "asks")
    }
    return stored


def test_ledger_is_recomputed_on_every_full_write(tmp_path: Path) -> None:
    manager = SessionManager(tmp_path)
    session = manager.get_or_create("websocket:store")
    session.add_message("user", "go")
    session.messages.append(_asked("call_a", 0.1))
    manager.save(session)
    first = _assert_in_step(manager, session.key)
    assert first["pending_call_id"] == "call_a"
    session.messages.append({**_tool("call_a", "Blue", 0), ASK_ANSWER_TURN_ID_KEY: "t-9"})
    manager.save(session)
    second = _assert_in_step(manager, session.key)
    assert second["pending_call_id"] is None
    assert second["rev"] > first["rev"]


def test_metadata_only_writes_keep_the_ledger(tmp_path: Path) -> None:
    manager = SessionManager(tmp_path)
    session = manager.get_or_create("websocket:meta")
    session.add_message("user", "go")
    session.messages.append(_asked("call_a", 0.1))
    manager.save(session)
    before = _first_line(manager, session.key)[ASK_LEDGER_RECORD_FIELD]
    # Every metadata-only writer goes through update_session_metadata
    # (title, handles, idempotency scope, build-stage scope write).
    assert manager.update_session_metadata(session.key, {"title": "Renamed"}, touch_updated_at=True)
    assert manager.update_session_metadata(session.key, {"_turn_idempotency_scope": "s-1"})
    assert manager.set_session_title(session.key, "Explicit") == "updated"
    assert _first_line(manager, session.key)[ASK_LEDGER_RECORD_FIELD] == before
    _assert_in_step(manager, session.key)


def test_only_the_store_writes_session_records() -> None:
    """A new writer of the record's first line would bypass the ledger.

    Every full write goes through ``JsonlSessionStore._save_unlocked`` (which
    recomputes it); the two partial rewriters copy the first line's other
    fields. If this fails, route the new writer through the store.
    """
    root = Path(__file__).resolve().parents[2] / "nanobot"
    writers: list[str] = []
    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Dict):
                continue
            for key, value in zip(node.keys, node.values):
                if (
                    isinstance(key, ast.Constant)
                    and key.value == "_type"
                    and isinstance(value, ast.Constant)
                    and value.value == "metadata"
                ):
                    writers.append(path.relative_to(root.parent).as_posix())
    assert writers == ["nanobot/session/manager.py"]


# -- the save paths a running gateway takes --------------------------------


def _ask(call_id: str, question: str = QUESTION) -> LLMResponse:
    return LLMResponse(
        content="",
        finish_reason="tool_calls",
        tool_calls=[ToolCallRequest(id=call_id, name="ask_user", arguments={"question": question, "options": ["Blue", "Green"]})],
    )


def _loop(tmp_path: Path, responses: list[Any]) -> AgentLoop:
    queue = iter(responses)

    async def chat(**_: Any) -> Any:
        return next(queue)

    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.generation = GenerationSettings()
    provider.chat_stream_with_retry = chat
    return AgentLoop(bus=MessageBus(), provider=provider, workspace=tmp_path, model="test-model")


class _HeldTool(Tool):
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    @property
    def name(self) -> str:
        return "held"

    @property
    def description(self) -> str:
        return "waits until released"

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}}

    async def execute(self, **_: Any) -> str:
        self.started.set()
        await self.release.wait()
        return "done"


@pytest.mark.asyncio
async def test_save_paths_keep_the_ledger_in_step(tmp_path: Path) -> None:
    """Park, command, system turn, resume, stop-restore, archive, title."""
    held = _HeldTool()
    loop = _loop(
        tmp_path,
        [
            _ask("call_q1"),
            _ask("call_q2"),
            LLMResponse(content="", finish_reason="tool_calls", tool_calls=[ToolCallRequest(id="call_held", name="held", arguments={})]),
            LLMResponse(content="thanks", finish_reason="stop"),
        ],
    )
    loop.tools.register(held)
    key = "cli:paths"
    await loop._process_message(InboundMessage(channel="cli", sender_id="user", chat_id="paths", content="go"))
    assert _assert_in_step(loop.sessions, key)["pending_call_id"] == "call_q1"  # turn save

    await loop._process_message(InboundMessage(channel="cli", sender_id="user", chat_id="paths", content="/help"))
    assert _assert_in_step(loop.sessions, key)["pending_call_id"] == "call_q1"  # command save

    await loop._process_message(InboundMessage(channel="system", sender_id="subagent", chat_id="cli:paths", content="subagent done"))
    assert _assert_in_step(loop.sessions, key)["pending_call_id"] == "call_q2"  # system turn save

    task = asyncio.create_task(
        loop._dispatch_one(InboundMessage(channel="cli", sender_id="user", chat_id="paths", content="Blue"), asyncio.Queue())
    )
    await asyncio.wait_for(held.started.wait(), timeout=5)
    during = _assert_in_step(loop.sessions, key)  # build-stage ledger write
    assert during["resuming"]["call_id"] == "call_q2"
    session = loop.sessions.get_or_create(key)
    in_flight = ask_state(during, session_key=key)
    assert in_flight["waiting"] is None
    assert _by_id(in_flight)["call_q2"]["state"] == "answered"
    assert _by_id(in_flight)["call_q1"]["state"] == "parked"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    held.release.set()
    after_stop = _assert_in_step(loop.sessions, key)  # checkpoint restore + save
    assert after_stop["resuming"] is None
    assert active_resume(key) is None
    assert after_stop["rev"] > during["rev"]

    session.commit_summary_checkpoint("summary")  # compaction / idle archive
    loop.sessions.save(session)
    archived = _assert_in_step(loop.sessions, key)
    assert archived["pending_call_id"] is None
    assert {e["in_window"] for e in archived["asks"]} == {False}

    assert loop.sessions.update_session_metadata(key, {"title": "t"}, touch_updated_at=True)  # title
    assert _assert_in_step(loop.sessions, key) == archived


@pytest.mark.asyncio
async def test_answer_row_is_stamped_with_the_answering_turn(tmp_path: Path) -> None:
    loop = _loop(tmp_path, [_ask("call_a"), LLMResponse(content="done", finish_reason="stop")])
    await loop._process_message(InboundMessage(channel="cli", sender_id="user", chat_id="stamp", content="go"))
    await loop._process_message(
        InboundMessage(channel="cli", sender_id="user", chat_id="stamp", content="Blue", metadata={"webui_turn_id": "turn-answer"})
    )
    session = loop.sessions.get_or_create("cli:stamp")
    row = next(m for m in session.messages if m.get("role") == "tool" and m.get("tool_call_id") == "call_a")
    assert isinstance(row[ASK_ANSWER_TURN_ID_KEY], str) and row[ASK_ANSWER_TURN_ID_KEY]
    blob = ask_state(session.ask_ledger, session_key=session.key)
    entry = _by_id(blob)["call_a"]
    assert entry["state"] == "answered"
    assert entry["answered_turn_id"] == row[ASK_ANSWER_TURN_ID_KEY]
    assert blob["waiting"] is None


# -- rev -------------------------------------------------------------------


def test_rev_is_monotonic_across_restarts(tmp_path: Path) -> None:
    manager = SessionManager(tmp_path)
    session = manager.get_or_create("websocket:rev")
    session.add_message("user", "go")
    session.messages.append(_asked("call_a", 0.1))
    manager.save(session)
    rev_one = _first_line(manager, session.key)[ASK_LEDGER_RECORD_FIELD]["rev"]

    restarted = SessionManager(tmp_path)
    reloaded = restarted.get_or_create(session.key)
    assert reloaded.ask_ledger is not None and reloaded.ask_ledger["rev"] == rev_one
    restarted.save(reloaded)  # nothing changed: same rev
    assert _first_line(restarted, session.key)[ASK_LEDGER_RECORD_FIELD]["rev"] == rev_one
    reloaded.messages.append(_tool("call_a", "Blue", 0))
    restarted.save(reloaded)
    assert _first_line(restarted, session.key)[ASK_LEDGER_RECORD_FIELD]["rev"] > rev_one


def test_rev_does_not_go_backwards_after_checkpoint_restore(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A clock that went backwards must not pull rev down either.
    manager = SessionManager(tmp_path)
    session = manager.get_or_create("websocket:restore")
    session.add_message("user", "go")
    manager.save(session)
    session.metadata[RUNTIME_CHECKPOINT_KEY] = {
        "phase": "awaiting_tools",
        "assistant_message": {"role": "assistant", "content": "", "tool_calls": [_call("call_a")]},
        "completed_tool_results": [],
        "pending_tool_calls": [_call("call_a")],
    }
    manager.save(session)
    before = session.ask_ledger["rev"]
    monkeypatch.setattr(ask_ledger, "_now_ms", lambda: 1)
    assert restore_runtime_checkpoint(session)
    manager.save(session)
    after = _first_line(manager, session.key)[ASK_LEDGER_RECORD_FIELD]
    assert after["rev"] == before + 1
    assert after["asks"][0]["status"] == "not_asked"


# -- change notification ---------------------------------------------------


def test_observer_runs_only_when_rev_changes(tmp_path: Path) -> None:
    manager = SessionManager(tmp_path)
    calls: list[str] = []
    manager.add_ask_state_observer(calls.append)
    session = manager.get_or_create("websocket:burst")
    session.add_message("user", "go")
    session.messages.append(_asked("call_a", 0.1))
    manager.save(session)
    assert calls == ["websocket:burst"]
    for _ in range(3):
        session.add_message("assistant", "chatter")
        manager.save(session)
    assert calls == ["websocket:burst"]


def test_observer_failure_does_not_fail_the_save(tmp_path: Path) -> None:
    manager = SessionManager(tmp_path)
    logged: list[str] = []
    sink = logger.add(lambda message: logged.append(str(message)), level="DEBUG")

    def broken(_: str) -> None:
        raise RuntimeError("observer exploded")

    manager.add_ask_state_observer(broken)
    try:
        session = manager.get_or_create("websocket:broken")
        session.add_message("user", "go")
        session.messages.append(_asked("call_a", 0.1))
        manager.save(session)
    finally:
        logger.remove(sink)
    assert _first_line(manager, session.key)[ASK_LEDGER_RECORD_FIELD]["pending_call_id"] == "call_a"
    assert any("ask_state observer failed" in line for line in logged)
    assert not any(QUESTION in line for line in logged)


@pytest.mark.asyncio
async def test_observer_hands_off_to_the_event_loop(tmp_path: Path) -> None:
    """A save on a worker thread never sends: the frame is built on the loop."""
    from nanobot.bus.outbound_events import AskStateSyncEvent
    from nanobot.session.webui_turns import WebuiTurnCoordinator

    manager = SessionManager(tmp_path)
    bus = MessageBus()
    loop_thread = threading.get_ident()
    scheduled: list[int] = []

    def schedule(awaitable: Any) -> None:
        scheduled.append(threading.get_ident())
        asyncio.get_running_loop().create_task(awaitable)

    coordinator = WebuiTurnCoordinator(bus=bus, sessions=manager, schedule_background=schedule)
    coordinator.bind_event_loop(asyncio.get_running_loop())
    observer_threads: list[int] = []
    publish_threads: list[int] = []
    manager.add_ask_state_observer(lambda _key: observer_threads.append(threading.get_ident()))
    original_publish = bus.publish_outbound

    async def recording_publish(message: Any) -> None:
        publish_threads.append(threading.get_ident())
        await original_publish(message)

    bus.publish_outbound = recording_publish  # type: ignore[method-assign]
    unsubscribe = coordinator.subscribe()
    try:
        session = manager.get_or_create("websocket:handoff")
        session.add_message("user", "go")
        session.messages.append(_asked("call_a", 0.1))

        def save_twice() -> None:
            manager.save(session)
            session.add_message("assistant", "unrelated")
            manager.save(session)  # same rev: no second notification

        await asyncio.to_thread(save_twice)
        for _ in range(20):
            await asyncio.sleep(0)
        assert len(observer_threads) == 1 and observer_threads[0] != loop_thread
        assert scheduled == [loop_thread]
        assert publish_threads == [loop_thread]
        message = await bus.consume_outbound()
        assert isinstance(message.event, AskStateSyncEvent)
        assert message.chat_id == "handoff"
        assert message.event.ask_state["waiting"]["call_id"] == "call_a"
        # A second publish of an already-sent rev is dropped (coalescing).
        await coordinator._publish_ask_state("websocket:handoff")  # pyright: ignore[reportPrivateUsage]
        assert bus.outbound_size == 0
    finally:
        unsubscribe()


# -- characterization of the bugs found while designing (MIT-2368) ---------


@pytest.mark.asyncio
@pytest.mark.xfail(strict=True, reason="MIT-2368 B1: a session-bound cron turn answers a parked question")
async def test_b1_cron_turn_does_not_answer_a_parked_question(tmp_path: Path) -> None:
    loop = _loop(tmp_path, [_ask("call_a"), LLMResponse(content="reminded", finish_reason="stop")])
    await loop._process_message(InboundMessage(channel="cli", sender_id="user", chat_id="b1", content="go"))
    await loop._process_message(
        InboundMessage(
            channel="cli",
            sender_id="cron",
            chat_id="b1",
            content="Reminder: water the invented plants",
            metadata={"_cron_trigger": {"job_id": "job_1", "run_id": "run_1"}},
        )
    )
    session = loop.sessions.get_or_create("cli:b1")
    assert ask_state(session.ask_ledger, session_key=session.key)["waiting"]["call_id"] == "call_a"


@pytest.mark.asyncio
@pytest.mark.xfail(strict=True, reason="MIT-2368 B2: Stop during a resumed turn loses the answer")
async def test_b2_stop_during_a_resumed_turn_keeps_the_answer(tmp_path: Path) -> None:
    held = _HeldTool()
    loop = _loop(
        tmp_path,
        [
            _ask("call_a"),
            LLMResponse(content="", finish_reason="tool_calls", tool_calls=[ToolCallRequest(id="call_held", name="held", arguments={})]),
        ],
    )
    loop.tools.register(held)
    await loop._process_message(InboundMessage(channel="cli", sender_id="user", chat_id="b2", content="go"))
    task = asyncio.create_task(
        loop._dispatch_one(InboundMessage(channel="cli", sender_id="user", chat_id="b2", content="Blue"), asyncio.Queue())
    )
    await asyncio.wait_for(held.started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    held.release.set()
    session = loop.sessions.get_or_create("cli:b2")
    assert any(m.get("role") == "tool" and m.get("tool_call_id") == "call_a" for m in session.messages)


@pytest.mark.asyncio
@pytest.mark.xfail(strict=True, reason="MIT-2368 B4: a question asked in a system turn has no buttons")
async def test_b4_system_turn_question_carries_its_options(tmp_path: Path) -> None:
    loop = _loop(tmp_path, [_ask("call_a"), _ask("call_b")])
    await loop._process_message(InboundMessage(channel="websocket", sender_id="user", chat_id="b4", content="go"))
    out = await loop._process_message(
        InboundMessage(channel="system", sender_id="subagent", chat_id="websocket:b4", content="subagent done")
    )
    assert out is not None
    assert out.buttons == [["Blue", "Green"]]


def test_clearing_a_chat_empties_the_ledger_at_a_higher_rev(tmp_path: Path) -> None:
    """``/new`` clears the session in place and saves it: the app sees ``asks: []``."""
    manager = SessionManager(tmp_path)
    calls: list[str] = []
    session = manager.get_or_create("websocket:cleared")
    session.add_message("user", "go")
    session.messages.append(_asked("call_a", 0.1))
    manager.save(session)
    before = session.ask_ledger["rev"]
    manager.add_ask_state_observer(calls.append)
    session.clear()
    manager.save(session)
    after = _first_line(manager, session.key)[ASK_LEDGER_RECORD_FIELD]
    assert after["asks"] == [] and after["pending_call_id"] is None
    assert after["rev"] > before
    assert calls == ["websocket:cleared"]


@pytest.mark.asyncio
async def test_a_failing_ledger_write_does_not_fail_the_answering_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = _loop(tmp_path, [_ask("call_a"), LLMResponse(content="done", finish_reason="stop")])
    await loop._process_message(InboundMessage(channel="cli", sender_id="user", chat_id="fail", content="go"))

    def broken(_session: Any) -> bool:
        raise OSError("disk full")

    monkeypatch.setattr(loop.sessions, "refresh_ask_ledger", broken)
    out = await loop._process_message(InboundMessage(channel="cli", sender_id="user", chat_id="fail", content="Blue"))
    assert out is not None and out.content == "done"
    assert active_resume("cli:fail") is None
    session = loop.sessions.get_or_create("cli:fail")
    assert any(m.get("role") == "tool" and m.get("tool_call_id") == "call_a" for m in session.messages)
