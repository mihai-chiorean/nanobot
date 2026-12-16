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
from agent.test_context_governance import assert_strict_tool_pairing, model_request_copy
from loguru import logger

from nanobot.agent.context_governance import ASK_USER_WAITING_CONTENT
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
    ASK_USER_CALL_ID_OUTBOUND_META,
    ask_answer_target,
    ask_state,
    build_ask_ledger,
    compute_ask_facts,
    open_ask_call,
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
    blob = ask_state(compute_ask_facts(session), session_key=session.key, now=local_now.astimezone(timezone.utc))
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
    room, continuation, ephemeral, unsaved session, a turn nobody typed)
    still have a session-level
    answer; for every other row the ledger's ``waiting`` must be exactly what
    the runtime resumed.
    """
    from agent.test_ask_user_resume_table import (
        RAISES_VALUE_ERROR,
        ROWS,
        _context,
        detect,
        local_timezone,
        table_clock,
    )

    gated = {
        "blank_reply",
        "system_turn",
        "shared_room_turn",
        "internal_continuation",
        "ephemeral",
        "not_persisted",
        # MIT-2369: turns nobody typed never answer.
        "cron_turn_consumes_b1",
        "producer_local_trigger",
        "producer_scheduled_work",
        "producer_session_message",
        "producer_session_reply_timeout",
        "producer_heartbeat",
        # MIT-2369: decided by the state at arrival, which the ledger
        # reported then (test_after_a_crash_... and the recovery-state tests).
        "reply_arrived_while_answer_held",
    }
    for row in ROWS:
        assert detect(row) == row.expected, row.name
        if row.name in gated or row.expected == RAISES_VALUE_ERROR:
            # RAISES rows: the runtime itself fails on the reply (MIT-2368 B5,
            # test_b5_naive_edge_of_range_timestamp_is_answerable).
            continue
        with table_clock(), local_timezone(row.tz):
            ctx = _context(row)
            facts = build_ask_ledger(
                ctx.session.messages,
                ctx.history,
                answer_held=ask_ledger.answer_held(ctx.session.metadata),
            )
            blob = ask_state(facts, session_key=None)
        assert blob is not None, row.name
        waiting = blob["waiting"]
        assert (waiting["call_id"] if waiting else None) == row.expected, row.name
        if waiting is not None:
            # The waiting entry is the one call it names, and the call id is
            # unique in ``asks`` (a reused id keeps only its latest ask).
            ids = [item["call_id"] for item in blob["asks"]]
            assert len(ids) == len(set(ids)), row.name
            assert _by_id(blob)[waiting["call_id"]]["state"] == "waiting", row.name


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
    assert {k: stored[k] for k in ("v", "pending_call_id", "asks")} == {
        k: fresh[k] for k in ("v", "pending_call_id", "asks")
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

    before_answer = _first_line(loop.sessions, key)
    task = asyncio.create_task(
        loop._dispatch_one(InboundMessage(channel="cli", sender_id="user", chat_id="paths", content="Blue"), asyncio.Queue())
    )
    await asyncio.wait_for(held.started.wait(), timeout=5)
    # MIT-2369: accepting the answer is a full save (answer row + ledger).
    during = _assert_in_step(loop.sessions, key)
    assert during["rev"] > before_answer[ASK_LEDGER_RECORD_FIELD]["rev"]
    session = loop.sessions.get_or_create(key)
    accepted = ask_state(during, session_key=key)
    assert _by_id(accepted)["call_q2"]["state"] == "answered"
    # The older question is the newest open one, but the turn is pending:
    # a reply now is a follow-up, so nothing is waiting until the turn ends.
    assert accepted["waiting"] is None
    assert _by_id(accepted)["call_q1"]["state"] == "parked"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    held.release.set()
    after_stop = _assert_in_step(loop.sessions, key)  # checkpoint restore + save
    stopped = ask_state(after_stop, session_key=key)
    assert _by_id(stopped)["call_q2"]["state"] == "answered"
    # The save that ends the turn releases the older question (one frame).
    assert stopped["waiting"]["call_id"] == "call_q1"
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
    assert row[ASK_ANSWER_TURN_ID_KEY] == "turn-answer"
    blob = ask_state(session.ask_ledger, session_key=session.key)
    assert blob is not None
    entry = _by_id(blob)["call_a"]
    assert entry["state"] == "answered"
    assert entry["answered_turn_id"] == "turn-answer"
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


def _recording_loop(tmp_path: Path, responses: list[Any]) -> tuple[AgentLoop, list[list[dict[str, Any]]]]:
    """``_loop`` that also keeps the messages of every model request."""
    queue = iter(responses)
    requests: list[list[dict[str, Any]]] = []

    async def chat(**kwargs: Any) -> Any:
        requests.append([dict(m) for m in kwargs.get("messages") or []])
        return next(queue)

    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.generation = GenerationSettings()
    provider.chat_stream_with_retry = chat
    return AgentLoop(bus=MessageBus(), provider=provider, workspace=tmp_path, model="test-model"), requests


def _ask_results(session: Session, call_id: str) -> list[Any]:
    return [
        m.get("content")
        for m in session.messages
        if m.get("role") == "tool" and m.get("tool_call_id") == call_id
    ]


def _text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(part.get("text", "")) for part in content if isinstance(part, dict)
        )
    return ""


# MIT-2369: every producer that is not the user, as it reaches the loop.
_NOT_TYPED_BY_USER: dict[str, dict[str, Any]] = {
    "reminder": {
        "channel": "cli",
        "sender_id": "cron",
        "content": "Reminder: water the invented plants",
        "metadata": {"_cron_trigger": {"job_id": "job_1", "run_id": "run_1"}},
    },
    "local_trigger": {
        "channel": "cli",
        "sender_id": "trigger-sender",
        "content": "Invented trigger payload",
        "metadata": {"_local_trigger": {"trigger_id": "trg_1", "delivery_id": "dlv_1"}},
    },
    "session_message": {
        "channel": "system",
        "sender_id": "session",
        "content": "Invented note from another session",
        "input_role": "user",
        "metadata": {
            "_session_message": {
                "message_id": "msg_1",
                "created_at_ms": 1,
                "expect_reply": False,
                "source_handle": "other",
                "source_session_key": "cli:other",
                "target_session_key": "cli:mit2369",
            }
        },
    },
}


@pytest.mark.asyncio
@pytest.mark.parametrize("producer", sorted(_NOT_TYPED_BY_USER))
async def test_a_turn_nobody_typed_leaves_the_question_waiting(tmp_path: Path, producer: str) -> None:
    """MIT-2369: the automated turn runs as an ordinary turn; the next reply answers."""
    loop, requests = _recording_loop(
        tmp_path,
        [
            _ask("call_a"),
            LLMResponse(content="handled", finish_reason="stop"),
            LLMResponse(content="done", finish_reason="stop"),
        ],
    )
    key = "cli:mit2369"
    await loop._process_message(InboundMessage(channel="cli", sender_id="user", chat_id="mit2369", content="go"))
    spec = _NOT_TYPED_BY_USER[producer]
    out = await loop._process_message(
        InboundMessage(chat_id="mit2369", session_key_override=key, **spec)
    )
    session = loop.sessions.get_or_create(key)
    assert ask_state(session.ask_ledger, session_key=key)["waiting"]["call_id"] == "call_a"
    assert _ask_results(session, "call_a") == []
    # It ran as an ordinary turn: its own text reached the model as user
    # input, not as the question's tool result (the request builder fills
    # the open call with its usual placeholder, which is never persisted).
    assert out is not None and out.content == "handled"
    turn_request = requests[1]
    assert all(
        spec["content"] not in _text(m)
        for m in turn_request
        if m.get("role") == "tool" and m.get("tool_call_id") == "call_a"
    )
    assert turn_request[-1].get("role") == "user"
    assert spec["content"] in _text(turn_request[-1])

    # A plain reply afterwards still answers the question.
    out = await loop._process_message(InboundMessage(channel="cli", sender_id="user", chat_id="mit2369", content="Blue"))
    assert out is not None and out.content == "done"
    session = loop.sessions.get_or_create(key)
    assert _ask_results(session, "call_a") == ["Blue"]
    assert ask_state(session.ask_ledger, session_key=key)["waiting"] is None


def _heartbeat_loop(tmp_path: Path, responses: list[Any]) -> tuple[AgentLoop, list[dict[str, Any]]]:
    """``_loop`` that keeps each model request's messages and tool names."""
    queue = iter(responses)
    requests: list[dict[str, Any]] = []

    async def chat(**kwargs: Any) -> Any:
        tools = kwargs.get("tools") or []
        requests.append(
            {
                "messages": [dict(m) for m in kwargs.get("messages") or []],
                "tools": {(t.get("function") or t).get("name") for t in tools},
            }
        )
        return next(queue)

    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.generation = GenerationSettings()
    provider.chat_stream_with_retry = chat
    return AgentLoop(bus=MessageBus(), provider=provider, workspace=tmp_path, model="test-model"), requests


HEARTBEAT_PROMPT = "You are executing periodic heartbeat tasks. Invented task list."


@pytest.mark.asyncio
async def test_a_heartbeat_turn_is_refused_ask_user(tmp_path: Path) -> None:
    """MIT-2369: nobody can answer in the heartbeat session, so asking is refused."""
    from nanobot.agent.tools.ask import HEARTBEAT_TURN_META, ask_user_unavailable_message

    loop, requests = _heartbeat_loop(
        tmp_path, [_ask("call_h"), LLMResponse(content="assumed", finish_reason="stop")]
    )
    out = await loop.process_direct(
        HEARTBEAT_PROMPT,
        session_key="heartbeat",
        channel="telegram",
        chat_id="invented",
        metadata={HEARTBEAT_TURN_META: True},
    )
    assert out is not None and out.content == "assumed"
    assert "ask_user" not in requests[0]["tools"]
    refusal = [
        m for m in requests[1]["messages"] if m.get("role") == "tool" and m.get("tool_call_id") == "call_h"
    ]
    assert len(refusal) == 1
    assert str(refusal[0].get("content")).startswith(ask_user_unavailable_message())
    session = loop.sessions.get_or_create("heartbeat")
    assert ask_state(session.ask_ledger, session_key="heartbeat")["waiting"] is None


@pytest.mark.asyncio
async def test_a_heartbeat_turn_never_answers_an_older_parked_question(tmp_path: Path) -> None:
    """MIT-2369: a question an older heartbeat record parked is not answered by the next run."""
    from nanobot.agent.tools.ask import HEARTBEAT_TURN_META

    loop, requests = _heartbeat_loop(tmp_path, [LLMResponse(content="checked", finish_reason="stop")])
    session = loop.sessions.get_or_create("heartbeat")
    session.add_message("user", "earlier heartbeat")
    session.messages.append(_asked("call_old", 0.1))
    loop.sessions.save(session)
    out = await loop.process_direct(
        HEARTBEAT_PROMPT,
        session_key="heartbeat",
        channel="telegram",
        chat_id="invented",
        metadata={HEARTBEAT_TURN_META: True},
    )
    assert out is not None and out.content == "checked"
    session = loop.sessions.get_or_create("heartbeat")
    assert _ask_results(session, "call_old") == []
    last = requests[0]["messages"][-1]
    assert last.get("role") == "user" and HEARTBEAT_PROMPT in _text(last)


@pytest.mark.asyncio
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
    # What the model sees next for the question: the user's answer, not an
    # interruption placeholder.
    results = [
        m.get("content")
        for m in session.get_history()
        if m.get("role") == "tool" and m.get("tool_call_id") == "call_a"
    ]
    assert results == ["Blue"]


# -- the accepted answer is durable before the model runs (MIT-2369) ------

HOLD = "hold"
ANSWER = "Blue-invented-answer"


class _Model:
    """Scripted model; a ``HOLD`` step streams a delta (when streaming) and waits.

    A ``(HOLD, step)`` pair waits for the release, then plays ``step``.
    """

    def __init__(self, steps: list[Any]) -> None:
        self.steps = list(steps)
        self.requests: list[list[dict[str, Any]]] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.streamed = False

    async def chat(self, **kwargs: Any) -> Any:
        self.requests.append([dict(m) for m in kwargs.get("messages") or []])
        step = self.steps.pop(0)
        if step == HOLD:
            on_delta = kwargs.get("on_content_delta")
            if on_delta is not None:
                await on_delta("partial")
                self.streamed = True
            self.started.set()
            await self.release.wait()
            return LLMResponse(content="late", finish_reason="stop")
        if isinstance(step, tuple) and step[0] == HOLD:
            self.started.set()
            await self.release.wait()
            step = step[1]
        if isinstance(step, BaseException):
            raise step
        return step


class _QuickTool(Tool):
    @property
    def name(self) -> str:
        return "quick"

    @property
    def description(self) -> str:
        return "returns at once"

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}}

    async def execute(self, **_: Any) -> str:
        return "quick-result"


def _model_loop(tmp_path: Path, model: _Model) -> AgentLoop:
    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.generation = GenerationSettings()
    provider.chat_stream_with_retry = model.chat
    loop = AgentLoop(bus=MessageBus(), provider=provider, workspace=tmp_path, model="test-model")
    loop.tools.register(_QuickTool())
    return loop


def _tool_step(call_id: str, name: str) -> LLMResponse:
    return LLMResponse(content="", finish_reason="tool_calls", tool_calls=[ToolCallRequest(id=call_id, name=name, arguments={})])


def _states_seen(loop: AgentLoop, key: str) -> list[dict[str, Any] | None]:
    seen: list[dict[str, Any] | None] = []
    loop.sessions.add_ask_state_observer(
        lambda changed: seen.append(ask_state(loop.sessions.current_ask_ledger(changed), session_key=changed))
        if changed == key
        else None
    )
    return seen


async def _ask_then(loop: AgentLoop, chat_id: str, *, gap: list[dict[str, Any]] | None = None) -> None:
    await loop._process_message(InboundMessage(channel="cli", sender_id="user", chat_id=chat_id, content="go"))
    if gap:
        session = loop.sessions.get_or_create(f"cli:{chat_id}")
        session.messages.extend(dict(m) for m in gap)
        loop.sessions.save(session)


async def _answer_and_stop(loop: AgentLoop, model: _Model, chat_id: str, *, metadata: dict[str, Any] | None = None) -> None:
    held = next((t for t in [loop.tools.get("held")] if t is not None), None)
    task = asyncio.create_task(
        loop._dispatch_one(
            InboundMessage(channel="cli", sender_id="user", chat_id=chat_id, content=ANSWER, metadata=metadata or {}),
            asyncio.Queue(),
        )
    )
    started = held.started if isinstance(held, _HeldTool) else model.started
    await asyncio.wait_for(started.wait(), timeout=5)
    loop._stopping_sessions.add(f"cli:{chat_id}")  # pyright: ignore[reportPrivateUsage]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    loop._stopping_sessions.discard(f"cli:{chat_id}")  # pyright: ignore[reportPrivateUsage]
    model.release.set()
    if isinstance(held, _HeldTool):
        held.release.set()


def _own_logs(lines: list[str]) -> list[str]:
    """Log lines minus the loop's existing per-message preview (``log_content``)."""
    return [line for line in lines if "Processing message from" not in line]


def _assert_answer_kept(loop: AgentLoop, key: str) -> Session:
    loop.sessions.invalidate(key)
    session = loop.sessions.get_or_create(key)  # from disk
    assert _ask_results(session, "call_a") == [ANSWER]
    blob = ask_state(session.ask_ledger, session_key=key)
    assert blob["waiting"] is None
    assert _by_id(blob)["call_a"]["state"] == "answered"
    assert "pending_user_turn" not in session.metadata
    # Stored history is never reordered; what a provider receives is well formed.
    assert_strict_tool_pairing(model_request_copy(session.get_history()))
    return session


@pytest.mark.asyncio
async def test_stop_before_the_model_answers_keeps_the_answer(tmp_path: Path) -> None:
    model = _Model([_ask("call_a"), HOLD, LLMResponse(content="next", finish_reason="stop")])
    loop = _model_loop(tmp_path, model)
    key = "cli:early"
    seen = _states_seen(loop, key)
    await _ask_then(loop, "early")
    await _answer_and_stop(loop, model, "early")
    session = _assert_answer_kept(loop, key)
    assert session.messages[-1]["role"] == "tool"  # nothing after the answer
    # Clients: waiting, then answered at accept; never waiting again.
    waiting_ids = [(b["waiting"] or {}).get("call_id") if b else None for b in seen]
    answered = [i for i, b in enumerate(seen) if b and _by_id(b).get("call_a", {}).get("state") == "answered"]
    assert "call_a" in waiting_ids and answered
    assert "call_a" not in waiting_ids[answered[0]:]
    # The model later reads the answer at its call.
    await loop._process_message(InboundMessage(channel="cli", sender_id="user", chat_id="early", content="and then?"))
    request = model.requests[-1]
    assert_strict_tool_pairing(request[1:])
    assert [m.get("content") for m in request if m.get("tool_call_id") == "call_a"] == [ANSWER]


@pytest.mark.asyncio
async def test_stop_mid_stream_keeps_the_answer(tmp_path: Path) -> None:
    model = _Model([_ask("call_a"), HOLD])
    loop = _model_loop(tmp_path, model)
    await _ask_then(loop, "stream")
    await _answer_and_stop(loop, model, "stream", metadata={"_wants_stream": True})
    assert model.streamed
    _assert_answer_kept(loop, "cli:stream")


@pytest.mark.asyncio
async def test_stop_after_a_tool_ran_keeps_the_answer_before_the_restored_step(tmp_path: Path) -> None:
    held = _HeldTool()
    model = _Model([_ask("call_a"), _tool_step("call_q", "quick"), _tool_step("call_held", "held")])
    loop = _model_loop(tmp_path, model)
    loop.tools.register(held)
    await _ask_then(loop, "tool")
    await _answer_and_stop(loop, model, "tool")
    session = _assert_answer_kept(loop, "cli:tool")
    roles = [(m.get("role"), m.get("tool_call_id")) for m in session.messages]
    assert roles.index(("tool", "call_a")) < roles.index(("tool", "call_held"))


@pytest.mark.asyncio
async def test_a_failed_model_call_keeps_the_answer(tmp_path: Path) -> None:
    model = _Model([_ask("call_a"), RuntimeError("invented provider failure")])
    loop = _model_loop(tmp_path, model)
    await _ask_then(loop, "fail")
    await loop._dispatch_one(InboundMessage(channel="cli", sender_id="user", chat_id="fail", content=ANSWER), asyncio.Queue())
    session = loop.sessions.get_or_create("cli:fail")
    assert _ask_results(session, "call_a") == [ANSWER]
    assert ask_state(session.ask_ledger, session_key=session.key)["waiting"] is None


@pytest.mark.asyncio
async def test_a_finished_answering_turn_stores_the_answer_once(tmp_path: Path) -> None:
    model = _Model([_ask("call_a"), _tool_step("call_q", "quick"), LLMResponse(content="done", finish_reason="stop")])
    loop = _model_loop(tmp_path, model)
    await _ask_then(loop, "once")
    out = await loop._process_message(
        InboundMessage(channel="cli", sender_id="user", chat_id="once", content=ANSWER, metadata={"webui_turn_id": "turn-answer"})
    )
    assert out is not None and out.content == "done"
    loop.sessions.invalidate("cli:once")
    session = loop.sessions.get_or_create("cli:once")
    rows = [m for m in session.messages if m.get("role") == "tool" and m.get("tool_call_id") == "call_a"]
    assert [r["content"] for r in rows] == [ANSWER]
    assert rows[0][ASK_ANSWER_TURN_ID_KEY] == "turn-answer"
    assert "pending_user_turn" not in session.metadata
    assert_strict_tool_pairing(model_request_copy(session.get_history()))
    # The answering request carried the answer once, as the newest input.
    assert [m.get("content") for m in model.requests[1] if m.get("tool_call_id") == "call_a"] == [ANSWER]
    assert model.requests[1][-1].get("tool_call_id") == "call_a"


@pytest.mark.asyncio
async def test_a_second_reply_queued_behind_the_answer_is_not_a_second_answer(tmp_path: Path) -> None:
    model = _Model(
        [
            _ask("call_a"),
            LLMResponse(content="ok", finish_reason="stop"),
            LLMResponse(content="done", finish_reason="stop"),
        ]
    )
    loop = _model_loop(tmp_path, model)
    await _ask_then(loop, "queued")
    pending: asyncio.Queue[InboundMessage] = asyncio.Queue()
    pending.put_nowait(InboundMessage(channel="cli", sender_id="user", chat_id="queued", content="Green-invented-followup"))
    await loop._dispatch_one(InboundMessage(channel="cli", sender_id="user", chat_id="queued", content=ANSWER), pending)
    while not pending.empty():
        await loop._dispatch_one(pending.get_nowait(), asyncio.Queue())
    session = loop.sessions.get_or_create("cli:queued")
    assert _ask_results(session, "call_a") == [ANSWER]
    followups = [i for i, m in enumerate(session.messages) if m.get("role") == "user" and "Green-invented-followup" in _text(m)]
    answer_at = next(i for i, m in enumerate(session.messages) if m.get("tool_call_id") == "call_a")
    assert followups and followups[0] > answer_at
    assert_strict_tool_pairing(model_request_copy(session.get_history()))


_LOOP_GAPS: dict[str, list[dict[str, Any]]] = {
    "plain_answer": [],
    "reminder_between": [
        {"role": "user", "content": "Scheduled cron job triggered: invented reminder", "_automation_turn": {"kind": "cron"}},
        {"role": "assistant", "content": "Reminder handled."},
    ],
    "captionless_image_between": [
        {"role": "user", "content": "", "media": ["/invented/picture.png"]},
        {"role": "assistant", "content": "Nice picture."},
    ],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", sorted(_LOOP_GAPS))
async def test_requests_carry_the_answer_at_its_call(tmp_path: Path, shape: str) -> None:
    """MIT-2369: well formed for strict providers, answering turn and the next."""
    model = _Model(
        [_ask("call_a"), LLMResponse(content="done", finish_reason="stop"), LLMResponse(content="more", finish_reason="stop")]
    )
    loop = _model_loop(tmp_path, model)
    await _ask_then(loop, "shape", gap=_LOOP_GAPS[shape])
    await loop._process_message(InboundMessage(channel="cli", sender_id="user", chat_id="shape", content=ANSWER))
    await loop._process_message(InboundMessage(channel="cli", sender_id="user", chat_id="shape", content="thanks"))
    for request in model.requests[1:]:
        assert_strict_tool_pairing(request[1:])
        assert [m.get("content") for m in request if m.get("tool_call_id") == "call_a"] == [ANSWER]
    assert model.requests[1][-1].get("tool_call_id") == "call_a"


@pytest.mark.asyncio
async def test_a_reminder_then_the_answer_then_stop(tmp_path: Path) -> None:
    held = _HeldTool()
    model = _Model([_ask("call_a"), LLMResponse(content="reminded", finish_reason="stop"), _tool_step("call_held", "held")])
    loop = _model_loop(tmp_path, model)
    loop.tools.register(held)
    await _ask_then(loop, "rem")
    await loop._process_message(
        InboundMessage(
            channel="cli",
            sender_id="cron",
            chat_id="rem",
            content="Reminder: invented plants",
            metadata={"_cron_trigger": {"job_id": "job_1", "run_id": "run_1"}},
        )
    )
    await _answer_and_stop(loop, model, "rem")
    _assert_answer_kept(loop, "cli:rem")


@pytest.mark.asyncio
async def test_a_failed_answer_save_leaves_the_question_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MIT-2369: disk error at accept: the turn fails, nothing half-applied."""
    model = _Model([_ask("call_a"), LLMResponse(content="done", finish_reason="stop")])
    loop = _model_loop(tmp_path, model)
    key = "cli:diskfull"
    await _ask_then(loop, "diskfull")
    real_save = loop.sessions.save
    failures: list[str] = []

    def save(session: Session, **kwargs: Any) -> None:
        tail = session.messages[-1] if session.messages else {}
        if tail.get("tool_call_id") == "call_a" and not failures:
            failures.append(session.key)
            raise OSError("invented disk full")
        real_save(session, **kwargs)

    monkeypatch.setattr(loop.sessions, "save", save)
    logged: list[str] = []
    sink = logger.add(lambda message: logged.append(str(message)), level="DEBUG")
    try:
        await loop._dispatch_one(InboundMessage(channel="cli", sender_id="user", chat_id="diskfull", content=ANSWER), asyncio.Queue())
    finally:
        logger.remove(sink)
    assert failures == [key]
    assert len(model.requests) == 1  # the model never ran on the lost answer
    assert not any(ANSWER in line for line in _own_logs(logged))
    assert any("answer not stored" in line for line in logged)
    session = loop.sessions.get_or_create(key)
    assert _ask_results(session, "call_a") == []
    assert "pending_user_turn" not in session.metadata
    assert ask_state(session.ask_ledger, session_key=key)["waiting"]["call_id"] == "call_a"
    # A second reply answers it.
    out = await loop._process_message(InboundMessage(channel="cli", sender_id="user", chat_id="diskfull", content="Green"))
    assert out is not None and out.content == "done"
    assert _ask_results(loop.sessions.get_or_create(key), "call_a") == ["Green"]


@pytest.mark.asyncio
async def test_the_answer_text_is_never_logged_on_accept_or_stop(tmp_path: Path) -> None:
    model = _Model([_ask("call_a"), HOLD])
    loop = _model_loop(tmp_path, model)
    await _ask_then(loop, "logs")
    logged: list[str] = []
    sink = logger.add(lambda message: logged.append(str(message)), level="DEBUG")
    try:
        await _answer_and_stop(loop, model, "logs")
    finally:
        logger.remove(sink)
    assert logged
    assert not any(ANSWER in line for line in _own_logs(logged))


# -- no question is waiting while a turn is pending (MIT-2369) --------------
#
# ``waiting`` means a plain reply now answers the question. While a turn is
# pending (its marker on disk) a reply is not an answer: it joins the running
# turn as a follow-up, or, after a crash, closes the interrupted turn.


def _now_asked(call_id: str) -> dict[str, Any]:
    return {"role": "assistant", "content": "", "tool_calls": [_call(call_id)], "timestamp": datetime.now().isoformat()}


async def _parked_behind(loop: AgentLoop, chat_id: str) -> str:
    """``call_b`` asked by the model, then a newer ``call_a``: a reply answers ``call_a``."""
    await loop._process_message(InboundMessage(channel="websocket", sender_id="user", chat_id=chat_id, content="go"))
    key = f"websocket:{chat_id}"
    session = loop.sessions.get_or_create(key)
    session.messages.append(_now_asked("call_a"))
    loop.sessions.save(session)
    blob = ask_state(_first_line(loop.sessions, key)[ASK_LEDGER_RECORD_FIELD], session_key=key)
    assert blob["waiting"]["call_id"] == "call_a"
    assert _by_id(blob)["call_b"]["state"] == "parked"
    return key


def _on_disk(loop: AgentLoop, key: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """``ask_state`` of the stored record, and the list row's ``pending_ask``."""
    from nanobot.webui.session_list_index import ASK_PENDING_INDEX_FIELD, list_webui_sessions

    stored = _first_line(loop.sessions, key)[ASK_LEDGER_RECORD_FIELD]
    blob = ask_state(stored, session_key=key)
    rows = [row for row in list_webui_sessions(SessionManager(loop.sessions.workspace)) if row.get("key") == key]
    assert len(rows) == 1
    pending_ask = ask_ledger.pending_ask_summary(rows[0].get(ASK_PENDING_INDEX_FIELD), session_key=key)
    return blob, pending_ask


def _assert_held(loop: AgentLoop, key: str, call_id: str = "call_b") -> dict[str, Any]:
    blob, pending_ask = _on_disk(loop, key)
    assert blob["waiting"] is None
    assert _by_id(blob)[call_id]["state"] == "parked"
    assert pending_ask is None
    return blob


def _assert_waiting(loop: AgentLoop, key: str, call_id: str = "call_b") -> dict[str, Any]:
    blob, pending_ask = _on_disk(loop, key)
    assert blob["waiting"] is not None and blob["waiting"]["call_id"] == call_id
    assert _by_id(blob)[call_id]["state"] == "waiting"
    assert pending_ask is not None and pending_ask["call_id"] == call_id
    return blob


def _answer(chat_id: str, content: str = ANSWER) -> InboundMessage:
    return InboundMessage(channel="websocket", sender_id="user", chat_id=chat_id, content=content)


@pytest.mark.asyncio
async def test_while_the_answering_turn_runs_the_older_question_is_parked(tmp_path: Path) -> None:
    model = _Model([_ask("call_b"), HOLD])
    loop = _model_loop(tmp_path, model)
    key = await _parked_behind(loop, "held")
    task = asyncio.create_task(loop._dispatch_one(_answer("held"), asyncio.Queue()))
    await asyncio.wait_for(model.started.wait(), timeout=5)
    blob = _assert_held(loop, key)
    assert _by_id(blob)["call_a"]["state"] == "answered"
    model.release.set()
    await task


@pytest.mark.asyncio
async def test_after_the_answering_turn_ends_the_older_question_is_waiting(tmp_path: Path) -> None:
    model = _Model([_ask("call_b"), HOLD])
    loop = _model_loop(tmp_path, model)
    key = await _parked_behind(loop, "finish")
    seen = _states_seen(loop, key)
    task = asyncio.create_task(loop._dispatch_one(_answer("finish"), asyncio.Queue()))
    await asyncio.wait_for(model.started.wait(), timeout=5)
    during = _assert_held(loop, key)
    frames_during = len(seen)
    model.release.set()
    await task
    after = _assert_waiting(loop, key)
    assert after["rev"] > during["rev"]
    # One frame for the change, carrying the question now waiting.
    assert len(seen) == frames_during + 1
    last = seen[-1]
    assert last is not None and last["waiting"]["call_id"] == "call_b" and last["rev"] == after["rev"]


@pytest.mark.asyncio
async def test_after_stop_the_older_question_is_waiting(tmp_path: Path) -> None:
    model = _Model([_ask("call_b"), HOLD])
    loop = _model_loop(tmp_path, model)
    key = await _parked_behind(loop, "stop")
    task = asyncio.create_task(loop._dispatch_one(_answer("stop"), asyncio.Queue()))
    await asyncio.wait_for(model.started.wait(), timeout=5)
    during = _assert_held(loop, key)
    loop._stopping_sessions.add(key)  # pyright: ignore[reportPrivateUsage]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    loop._stopping_sessions.discard(key)  # pyright: ignore[reportPrivateUsage]
    model.release.set()
    after = _assert_waiting(loop, key)
    assert after["rev"] > during["rev"]
    assert _by_id(after)["call_a"]["state"] == "answered"


@pytest.mark.asyncio
async def test_after_a_failed_answering_turn_the_older_question_is_waiting(tmp_path: Path) -> None:
    model = _Model([_ask("call_b"), (HOLD, RuntimeError("invented provider failure"))])
    loop = _model_loop(tmp_path, model)
    key = await _parked_behind(loop, "failed")
    task = asyncio.create_task(loop._dispatch_one(_answer("failed"), asyncio.Queue()))
    await asyncio.wait_for(model.started.wait(), timeout=5)
    during = _assert_held(loop, key)
    model.release.set()
    await task  # the turn raised; the loop reported it failed
    after = _assert_waiting(loop, key)
    assert after["rev"] > during["rev"]
    assert _by_id(after)["call_a"]["state"] == "answered"
    assert "pending_user_turn" not in _first_line(loop.sessions, key)["metadata"]


@pytest.mark.asyncio
async def test_a_question_asked_in_the_answering_turn_is_the_one_waiting(tmp_path: Path) -> None:
    model = _Model([_ask("call_b"), (HOLD, _ask("call_c"))])
    loop = _model_loop(tmp_path, model)
    key = await _parked_behind(loop, "again")
    task = asyncio.create_task(loop._dispatch_one(_answer("again"), asyncio.Queue()))
    await asyncio.wait_for(model.started.wait(), timeout=5)
    _assert_held(loop, key)
    model.release.set()
    await task
    after = _assert_waiting(loop, key, "call_c")
    states = _by_id(after)
    assert states["call_b"]["state"] == "parked"
    assert states["call_a"]["state"] == "answered"


@pytest.mark.asyncio
async def test_an_ordinary_pending_turn_holds_the_open_question(tmp_path: Path) -> None:
    """A reminder turn running while a question is open: the question is parked until it ends."""
    model = _Model([_ask("call_b"), HOLD])
    loop = _model_loop(tmp_path, model)
    await loop._process_message(InboundMessage(channel="websocket", sender_id="user", chat_id="cron", content="go"))
    key = "websocket:cron"
    before = _assert_waiting(loop, key)
    task = asyncio.create_task(
        loop._dispatch_one(
            InboundMessage(
                channel="websocket",
                sender_id="cron",
                chat_id="cron",
                content="Reminder: invented plants",
                metadata={"_cron_trigger": {"job_id": "job_1", "run_id": "run_1"}},
            ),
            asyncio.Queue(),
        )
    )
    await asyncio.wait_for(model.started.wait(), timeout=5)
    during = _assert_held(loop, key)
    assert during["rev"] > before["rev"]
    model.release.set()
    await task
    after = _assert_waiting(loop, key)
    assert after["rev"] > during["rev"]
    assert _ask_results(loop.sessions.get_or_create(key), "call_b") == []


async def _crash_mid_answer(tmp_path: Path, chat_id: str) -> tuple[str, _Model]:
    """The answering turn is cut off by a shutdown: its marker stays on disk."""
    model = _Model([_ask("call_b"), HOLD])
    loop = _model_loop(tmp_path, model)
    key = await _parked_behind(loop, chat_id)
    task = asyncio.create_task(loop._dispatch_one(_answer(chat_id), asyncio.Queue()))
    await asyncio.wait_for(model.started.wait(), timeout=5)
    loop.preserve_inflight_turns_on_shutdown()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    model.release.set()
    record = _first_line(loop.sessions, key)
    assert record["metadata"].get("pending_user_turn") is True
    return key, model


@pytest.mark.asyncio
async def test_after_a_crash_the_older_question_stays_parked_and_a_reply_is_no_answer(tmp_path: Path) -> None:
    key, _ = await _crash_mid_answer(tmp_path, "crash")
    model = _Model([LLMResponse(content="fresh", finish_reason="stop")])
    loop = _model_loop(tmp_path, model)  # the restarted process
    _assert_held(loop, key)
    await loop._dispatch_one(_answer("crash", "Green-invented-reply"), asyncio.Queue())
    session = loop.sessions.get_or_create(key)
    # The reply closed the interrupted turn and ran as an ordinary message.
    assert _ask_results(session, "call_b") == []
    assert _ask_results(session, "call_a") == [ANSWER]
    assert any(m.get("role") == "user" and "Green-invented-reply" in _text(m) for m in session.messages)
    _assert_waiting(loop, key)


@pytest.mark.asyncio
async def test_a_reply_that_supersedes_a_crashed_turn_is_no_answer(tmp_path: Path) -> None:
    """The WebUI path: the reply first supersedes the recovery offer."""
    from nanobot.session.recovery import RecoveryCoordinator

    key, _ = await _crash_mid_answer(tmp_path, "offer")
    model = _Model([LLMResponse(content="fresh", finish_reason="stop")])
    loop = _model_loop(tmp_path, model)
    coordinator = RecoveryCoordinator(loop.sessions, loop.bus)
    await coordinator.scan()
    assert loop.sessions.get_or_create(key).metadata["webui_recovery"]["status"] == "awaiting_user"
    _assert_held(loop, key)
    reply = _answer("offer", "Green-invented-reply")
    assert await coordinator.admit(reply) is True
    await loop._dispatch_one(reply, asyncio.Queue())
    session = loop.sessions.get_or_create(key)
    assert _ask_results(session, "call_b") == []
    assert any(m.get("role") == "user" and "Green-invented-reply" in _text(m) for m in session.messages)
    _assert_waiting(loop, key)


# -- one place closes a turn that ended without its save (MIT-2369, S1) -----


def _answer_steps(stage: str) -> list[Any]:
    """Model steps for: the older ask, the failing answering turn, a later reply."""
    during = {"build_after_accept": [], "run": [RuntimeError("invented provider failure")], "save": [LLMResponse(content="done", finish_reason="stop")]}[stage]
    return [_ask("call_b"), *during, LLMResponse(content="thanks", finish_reason="stop")]


async def _send(loop: AgentLoop, entry: str, chat_id: str, content: str, *, raises: bool = False) -> None:
    if entry == "dispatch_one":
        await loop._dispatch_one(_answer(chat_id, content), asyncio.Queue())
        return
    call = loop.process_direct(content, session_key=f"websocket:{chat_id}", channel="websocket", chat_id=chat_id)
    if raises:
        with pytest.raises(RuntimeError):
            await call
    else:
        await call


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["dispatch_one", "process_direct"])
@pytest.mark.parametrize("stage", ["build_after_accept", "run", "save"])
async def test_a_raise_after_accept_closes_the_turn_on_every_entry_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str, stage: str
) -> None:
    model = _Model(_answer_steps(stage))
    loop = _model_loop(tmp_path, model)
    chat_id = f"raise-{entry}-{stage}"
    key = await _parked_behind(loop, chat_id)
    with monkeypatch.context() as patch:
        if stage == "build_after_accept":
            def boom(*_: Any, **__: Any) -> Any:
                raise RuntimeError("invented build failure")

            patch.setattr(loop.context, "build_system_prompt", boom)
        elif stage == "save":
            async def failing_save(_ctx: Any) -> None:
                raise RuntimeError("invented save failure")

            patch.setattr(loop, "_persist_turn", failing_save)
        await _send(loop, entry, chat_id, ANSWER, raises=True)
    record = _first_line(loop.sessions, key)
    assert "pending_user_turn" not in record["metadata"]
    after = _assert_waiting(loop, key)
    assert _by_id(after)["call_a"]["state"] == "answered"
    # A typed reply now answers the older question.
    await _send(loop, entry, chat_id, "Green-invented-reply")
    assert _ask_results(loop.sessions.get_or_create(key), "call_b") == ["Green-invented-reply"]


@pytest.mark.asyncio
async def test_a_cancelled_direct_turn_closes_the_turn(tmp_path: Path) -> None:
    """A caller giving up on ``process_direct`` (a heartbeat or Work timeout)."""
    model = _Model([_ask("call_b"), HOLD])
    loop = _model_loop(tmp_path, model)
    key = await _parked_behind(loop, "direct-cancel")
    task = asyncio.create_task(
        loop.process_direct(ANSWER, session_key=key, channel="websocket", chat_id="direct-cancel")
    )
    await asyncio.wait_for(model.started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    model.release.set()
    assert "pending_user_turn" not in _first_line(loop.sessions, key)["metadata"]
    _assert_waiting(loop, key)


# -- the accept save holds what a restart needs (MIT-2369, review 2) --------


def _responses_state() -> Any:
    from nanobot.providers.base import ProviderConversationState

    return ProviderConversationState(
        kind="openai_responses", provider="openai:test", model="test-model", version=1, payload={"items": ["invented"]}
    )


def _sent_loop(tmp_path: Path, model: _Model, *, responses_style: bool, sent: list[list[dict[str, Any]]]) -> AgentLoop:
    """A loop whose provider records what it would put on the wire.

    A Responses-style provider resumes its stored state: it sends only the
    state's pending messages. A chat-completions one sends every message.
    """
    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.generation = GenerationSettings()
    provider.can_resume_conversation_state = lambda state, model_name: responses_style

    async def chat(**kwargs: Any) -> Any:
        context = kwargs.get("provider_context")
        state = getattr(context, "conversation_state", None)
        sent.append([dict(m) for m in (state.pending_messages if state is not None else kwargs["messages"])])
        return await model.chat(**kwargs)

    provider.chat_stream_with_retry = chat
    return AgentLoop(bus=MessageBus(), provider=provider, workspace=tmp_path, model="test-model")


@pytest.mark.asyncio
@pytest.mark.parametrize("responses_style", [False, True], ids=["chat_completions", "responses"])
async def test_continue_after_a_crash_before_the_first_checkpoint_sends_the_answer_once(
    tmp_path: Path, responses_style: bool
) -> None:
    from nanobot.session.recovery import RecoveryCoordinator

    asking = LLMResponse(
        content="",
        finish_reason="tool_calls",
        tool_calls=[ToolCallRequest(id="call_a", name="ask_user", arguments={"question": QUESTION, "options": ["Blue", "Green"]})],
        provider_state=_responses_state() if responses_style else None,
    )
    model = _Model([asking, HOLD])
    loop = _sent_loop(tmp_path, model, responses_style=responses_style, sent=[])
    await loop._process_message(InboundMessage(channel="websocket", sender_id="user", chat_id="cont", content="go"))
    key = "websocket:cont"
    if responses_style:
        assert loop.sessions.get_or_create(key).provider_state is not None
    task = asyncio.create_task(loop._dispatch_one(_answer("cont"), asyncio.Queue()))
    await asyncio.wait_for(model.started.wait(), timeout=5)
    loop.preserve_inflight_turns_on_shutdown()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    model.release.set()

    sent: list[list[dict[str, Any]]] = []
    model2 = _Model([LLMResponse(content="continued", finish_reason="stop")])
    restarted = _sent_loop(tmp_path, model2, responses_style=responses_style, sent=sent)
    on_disk = restarted.sessions.get_or_create(key)
    assert RUNTIME_CHECKPOINT_KEY not in on_disk.metadata  # crashed before the first checkpoint
    coordinator = RecoveryCoordinator(restarted.sessions, restarted.bus)
    restarted._recovery_admission = coordinator  # pyright: ignore[reportPrivateUsage]
    await coordinator.scan()
    state = on_disk.metadata["webui_recovery"]
    await coordinator.handle_action("continue", {"chat_id": "cont", "recovery_id": state["recovery_id"]})
    continuation = await asyncio.wait_for(restarted.bus.consume_inbound(), timeout=5)
    await restarted._dispatch_one(continuation, asyncio.Queue())
    assert len(sent) == 1
    answers = [m for m in sent[0] if m.get("role") == "tool" and m.get("tool_call_id") == "call_a"]
    assert [m.get("content") for m in answers] == [ANSWER]


# -- a redelivered answer is consumed once (MIT-2369, review 3) -------------


async def _answer_then_fail(loop: AgentLoop, chat_id: str, metadata: dict[str, Any]) -> InboundMessage:
    """Answer the newer question; the turn raises before its first checkpoint."""
    reply = InboundMessage(channel="websocket", sender_id="user", chat_id=chat_id, content=ANSWER, metadata=dict(metadata))
    await loop._dispatch_one(reply, asyncio.Queue())
    key = f"websocket:{chat_id}"
    _assert_waiting(loop, key)  # the cleanup released the older question
    assert _ask_results(loop.sessions.get_or_create(key), "call_a") == [ANSWER]
    return reply


def _fail_then_thanks() -> list[Any]:
    return [_ask("call_b"), RuntimeError("invented provider failure"), LLMResponse(content="thanks", finish_reason="stop")]


@pytest.mark.asyncio
async def test_startup_replay_of_an_accepted_answer_is_dropped(tmp_path: Path) -> None:
    from nanobot.channels.websocket.chat_inbox import ChatInboxStore

    model = _Model(_fail_then_thanks())
    loop = _model_loop(tmp_path, model)
    key = await _parked_behind(loop, "replay")
    inbox = ChatInboxStore(loop.sessions.workspace)
    reply = InboundMessage(channel="websocket", sender_id="user", chat_id="replay", content=ANSWER, metadata={"client_message_id": "cm-invented-1"})
    assert (await inbox.accept(reply, "cm-invented-1"))[0] == "inserted"
    assert await inbox.claim_for_enqueue("replay", "cm-invented-1")
    await _answer_then_fail(loop, "replay", reply.metadata)
    assert [r.client_message_id for r in await inbox.recoverable()] == ["cm-invented-1"]

    # The restarted gateway replays the receipt through the bus.
    model2 = _Model([LLMResponse(content="should not run", finish_reason="stop")])
    restarted = _model_loop(tmp_path, model2)
    for record in await inbox.recoverable():
        await restarted.bus.publish_inbound(record.message)
    runner = asyncio.create_task(restarted.run())
    try:
        for _ in range(200):
            if not await inbox.recoverable():
                break
            await asyncio.sleep(0.05)
    finally:
        restarted._running = False  # pyright: ignore[reportPrivateUsage]
        await asyncio.wait_for(runner, timeout=10)
    assert await inbox.recoverable() == []  # marked processed
    assert model2.requests == []  # no turn
    session = restarted.sessions.get_or_create(key)
    assert _ask_results(session, "call_b") == []
    assert _ask_results(session, "call_a") == [ANSWER]
    _assert_waiting(restarted, key)


@pytest.mark.asyncio
async def test_a_client_resend_of_an_accepted_answer_is_dropped(tmp_path: Path) -> None:
    model = _Model(_fail_then_thanks())
    loop = _model_loop(tmp_path, model)
    key = await _parked_behind(loop, "resend")
    await _answer_then_fail(loop, "resend", {"client_message_id": "cm-invented-2"})
    requests_before = len(model.requests)
    resend = InboundMessage(channel="websocket", sender_id="user", chat_id="resend", content=ANSWER, metadata={"client_message_id": "cm-invented-2"})
    await loop._dispatch_one(resend, asyncio.Queue())
    assert len(model.requests) == requests_before
    assert _ask_results(loop.sessions.get_or_create(key), "call_b") == []
    _assert_waiting(loop, key)
    # A different message still answers the older question.
    await loop._dispatch_one(_answer("resend", "Green-invented-reply"), asyncio.Queue())
    assert _ask_results(loop.sessions.get_or_create(key), "call_b") == ["Green-invented-reply"]


@pytest.mark.asyncio
async def test_the_same_client_message_id_from_another_chat_in_a_shared_session_is_not_dropped(
    tmp_path: Path,
) -> None:
    """A unified session holds several chats; inbox receipts are per chat.

    ``ChatInboxStore`` keys a receipt by (chat_id, client_message_id), so a
    second chat may reuse an id the first one already used. Only a message
    from the chat that sent the stored answer is a redelivery.
    """
    from nanobot.session.keys import UNIFIED_SESSION_KEY

    model = _Model(_fail_then_thanks())
    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.generation = GenerationSettings()
    provider.chat_stream_with_retry = model.chat
    loop = AgentLoop(
        bus=MessageBus(), provider=provider, workspace=tmp_path, model="test-model", unified_session=True
    )
    def _in(chat_id: str, content: str, **metadata: Any) -> InboundMessage:
        # The session worker stamps the unified key on every message
        # (``_enqueue_session_message``); do the same here.
        return InboundMessage(
            channel="websocket", sender_id="user", chat_id=chat_id, content=content,
            metadata=dict(metadata), session_key_override=UNIFIED_SESSION_KEY,
        )

    await loop._process_message(_in("shared-one", "go"))
    session = loop.sessions.get_or_create(UNIFIED_SESSION_KEY)
    session.messages.append(_now_asked("call_a"))
    loop.sessions.save(session)
    await loop._dispatch_one(_in("shared-one", ANSWER, client_message_id="cm-invented-shared"), asyncio.Queue())
    assert _ask_results(loop.sessions.get_or_create(UNIFIED_SESSION_KEY), "call_a") == [ANSWER]
    # The first chat's resend is a redelivery: dropped.
    requests_before = len(model.requests)
    await loop._dispatch_one(_in("shared-one", ANSWER, client_message_id="cm-invented-shared"), asyncio.Queue())
    assert len(model.requests) == requests_before
    # The other chat's message with the same id is a new message: it runs
    # and answers the older question.
    await loop._dispatch_one(
        _in("shared-two", "Green-invented-reply", client_message_id="cm-invented-shared"), asyncio.Queue()
    )
    assert len(model.requests) == requests_before + 1
    assert _ask_results(loop.sessions.get_or_create(UNIFIED_SESSION_KEY), "call_b") == ["Green-invented-reply"]


@pytest.mark.asyncio
async def test_a_requeued_follow_up_that_was_accepted_as_the_answer_is_dropped(tmp_path: Path) -> None:
    from nanobot.session.recovery import (
        PENDING_FOLLOWUP_ID_KEY,
        pending_followups,
        record_pending_followup,
    )

    model = _Model(_fail_then_thanks())
    loop = _model_loop(tmp_path, model)
    key = await _parked_behind(loop, "requeue")
    session = loop.sessions.get_or_create(key)
    journaled = InboundMessage(channel="websocket", sender_id="user", chat_id="requeue", content=ANSWER)
    followup_id = record_pending_followup(session, journaled)
    loop.sessions.save(session)
    assert followup_id is not None
    await _answer_then_fail(loop, "requeue", {PENDING_FOLLOWUP_ID_KEY: followup_id})
    # Acknowledged in the accept save: a restart has nothing to requeue.
    restarted = _model_loop(tmp_path, _Model([]))
    assert pending_followups(restarted.sessions.get_or_create(key)) == []
    # And a requeue that raced the accept is still recognised.
    requests_before = len(model.requests)
    again = InboundMessage(channel="websocket", sender_id="user", chat_id="requeue", content=ANSWER, metadata={PENDING_FOLLOWUP_ID_KEY: followup_id})
    await loop._dispatch_one(again, asyncio.Queue())
    assert len(model.requests) == requests_before
    assert _ask_results(loop.sessions.get_or_create(key), "call_b") == []


# -- report and routing agree from crash to recovery decision (review 4) ----


async def _crash_with_checkpoint(tmp_path: Path, chat_id: str) -> str:
    """The answering turn ran a tool and was cut off while another one ran."""
    held = _HeldTool()
    model = _Model([_ask("call_b"), _tool_step("call_q", "quick"), _tool_step("call_held", "held")])
    loop = _model_loop(tmp_path, model)
    loop.tools.register(held)
    key = await _parked_behind(loop, chat_id)
    task = asyncio.create_task(loop._dispatch_one(_answer(chat_id), asyncio.Queue()))
    await asyncio.wait_for(held.started.wait(), timeout=5)
    loop.preserve_inflight_turns_on_shutdown()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    held.release.set()
    return key


async def _restart_with_recovery(tmp_path: Path, steps: list[Any]) -> tuple[AgentLoop, _Model, Any]:
    from nanobot.session.recovery import RecoveryCoordinator

    model = _Model(steps)
    loop = _model_loop(tmp_path, model)
    loop.tools.register(_HeldTool())
    coordinator = RecoveryCoordinator(loop.sessions, loop.bus)
    loop._recovery_admission = coordinator  # pyright: ignore[reportPrivateUsage]
    await coordinator.scan()
    return loop, model, coordinator


def _recovery(loop: AgentLoop, key: str) -> dict[str, Any]:
    return loop.sessions.get_or_create(key).metadata["webui_recovery"]


@pytest.mark.asyncio
async def test_crash_after_a_tool_checkpoint_keeps_the_older_question_parked(tmp_path: Path) -> None:
    key = await _crash_with_checkpoint(tmp_path, "ckpt")
    loop, _, _ = await _restart_with_recovery(tmp_path, [LLMResponse(content="fresh", finish_reason="stop")])
    session = loop.sessions.get_or_create(key)
    # Startup recovery materialised the checkpoint, which ends the marker;
    # the pending decision still holds the reply back.
    assert "pending_user_turn" not in session.metadata
    assert _recovery(loop, key)["status"] == "awaiting_user"
    _assert_held(loop, key)
    await loop._dispatch_one(_answer("ckpt", "Green-invented-reply"), asyncio.Queue())
    assert _ask_results(loop.sessions.get_or_create(key), "call_b") == []
    assert _recovery(loop, key)["status"] == "recovered"
    _assert_waiting(loop, key)


@pytest.mark.asyncio
async def test_during_a_continue_run_a_reply_supersedes_it_and_is_no_answer(tmp_path: Path) -> None:
    await _crash_mid_answer(tmp_path, "cont-run")
    key = "websocket:cont-run"
    loop, model, coordinator = await _restart_with_recovery(tmp_path, [HOLD, LLMResponse(content="fresh", finish_reason="stop")])
    await coordinator.handle_action("continue", {"chat_id": "cont-run", "recovery_id": _recovery(loop, key)["recovery_id"]})
    assert _recovery(loop, key)["status"] == "resuming"
    _assert_held(loop, key)
    continuation = await asyncio.wait_for(loop.bus.consume_inbound(), timeout=5)
    running = asyncio.create_task(loop._dispatch_one(continuation, asyncio.Queue()))
    await asyncio.wait_for(model.started.wait(), timeout=5)
    _assert_held(loop, key)
    await loop._dispatch_one(_answer("cont-run", "Green-invented-reply"), asyncio.Queue())
    model.release.set()
    await asyncio.gather(running, return_exceptions=True)
    assert _ask_results(loop.sessions.get_or_create(key), "call_b") == []
    _assert_waiting(loop, key)


@pytest.mark.asyncio
async def test_after_a_continue_run_completes_the_older_question_is_waiting(tmp_path: Path) -> None:
    await _crash_mid_answer(tmp_path, "cont-done")
    key = "websocket:cont-done"
    loop, _, coordinator = await _restart_with_recovery(
        tmp_path, [LLMResponse(content="continued", finish_reason="stop"), LLMResponse(content="thanks", finish_reason="stop")]
    )
    await coordinator.handle_action("continue", {"chat_id": "cont-done", "recovery_id": _recovery(loop, key)["recovery_id"]})
    continuation = await asyncio.wait_for(loop.bus.consume_inbound(), timeout=5)
    await loop._dispatch_one(continuation, asyncio.Queue())
    _assert_held(loop, key)  # still resuming until the run is reported committed
    await coordinator.turn_completed(key)
    assert _recovery(loop, key)["status"] == "recovered"
    _assert_waiting(loop, key)
    await loop._dispatch_one(_answer("cont-done", "Green-invented-reply"), asyncio.Queue())
    assert _ask_results(loop.sessions.get_or_create(key), "call_b") == ["Green-invented-reply"]


@pytest.mark.asyncio
async def test_after_dismiss_the_older_question_is_waiting_and_a_reply_answers_it(tmp_path: Path) -> None:
    await _crash_mid_answer(tmp_path, "dismiss")
    key = "websocket:dismiss"
    loop, _, coordinator = await _restart_with_recovery(tmp_path, [LLMResponse(content="thanks", finish_reason="stop")])
    _assert_held(loop, key)
    await coordinator.handle_action("dismiss", {"chat_id": "dismiss", "recovery_id": _recovery(loop, key)["recovery_id"]})
    _assert_waiting(loop, key)
    await loop._dispatch_one(_answer("dismiss", "Green-invented-reply"), asyncio.Queue())
    assert _ask_results(loop.sessions.get_or_create(key), "call_b") == ["Green-invented-reply"]


@pytest.mark.asyncio
async def test_a_reply_queued_behind_a_held_turn_is_no_answer_when_it_runs(tmp_path: Path) -> None:
    """Typed while the answering turn ran (report: parked), run after it ended."""
    model = _Model([_ask("call_b"), HOLD, LLMResponse(content="fresh", finish_reason="stop")])
    loop = _model_loop(tmp_path, model)
    key = await _parked_behind(loop, "queued-held")
    pending: asyncio.Queue[InboundMessage] = asyncio.Queue()
    loop._pending_queues[key] = pending  # pyright: ignore[reportPrivateUsage]
    try:
        task = asyncio.create_task(loop._dispatch_one(_answer("queued-held"), pending))
        await asyncio.wait_for(model.started.wait(), timeout=5)
        _assert_held(loop, key)
        loop._enqueue_session_message(_answer("queued-held", "Green-invented-reply"))  # pyright: ignore[reportPrivateUsage]
        queued = pending.get_nowait()
        model.release.set()
        await task
    finally:
        loop._pending_queues.pop(key, None)  # pyright: ignore[reportPrivateUsage]
    _assert_waiting(loop, key)
    await loop._dispatch_one(queued, asyncio.Queue())
    assert _ask_results(loop.sessions.get_or_create(key), "call_b") == []


@pytest.mark.asyncio
async def test_b4_system_turn_question_carries_its_options(tmp_path: Path) -> None:
    loop = _loop(tmp_path, [_ask("call_a"), _ask("call_b")])
    await loop._process_message(InboundMessage(channel="websocket", sender_id="user", chat_id="b4", content="go"))
    out = await loop._process_message(
        InboundMessage(channel="system", sender_id="subagent", chat_id="websocket:b4", content="subagent done")
    )
    assert out is not None
    assert out.buttons == [["Blue", "Green"]]
    assert out.metadata[ASK_USER_CALL_ID_OUTBOUND_META] == "call_b"


@pytest.mark.asyncio
async def test_b4_system_turn_question_lists_its_options_off_button_channels(tmp_path: Path) -> None:
    """MIT-2370: the system-turn path renders for its channel, as the user path does."""
    loop = _loop(tmp_path, [_ask("call_a"), _ask("call_b")])
    await loop._process_message(InboundMessage(channel="cli", sender_id="user", chat_id="b4", content="go"))
    out = await loop._process_message(
        InboundMessage(channel="system", sender_id="subagent", chat_id="cli:b4", content="subagent done")
    )
    assert out is not None
    assert out.buttons == []
    assert out.content == f"{QUESTION}\n\n1. Blue\n2. Green"


def _ask_without_options(call_id: str, question: str = "Which invented hostname should I use?") -> LLMResponse:
    return LLMResponse(
        content="",
        finish_reason="tool_calls",
        tool_calls=[ToolCallRequest(id=call_id, name="ask_user", arguments={"question": question})],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["system", "user"])
async def test_a_question_without_options_never_inherits_an_earlier_questions_options(
    tmp_path: Path, kind: str
) -> None:
    """MIT-2370 review: B (no options) asked after A (Blue/Green) goes out without A's buttons."""
    loop = _loop(tmp_path, [_ask("call_a"), _ask_without_options("call_b")])
    await loop._process_message(InboundMessage(channel="websocket", sender_id="user", chat_id="inherit", content="go"))
    second = (
        InboundMessage(channel="system", sender_id="subagent", chat_id="websocket:inherit", content="subagent done")
        if kind == "system"
        # The user answers A with a button; the answering turn asks B.
        else InboundMessage(channel="websocket", sender_id="user", chat_id="inherit", content="Blue")
    )
    out = await loop._process_message(second)
    assert out is not None
    assert out.metadata[ASK_USER_CALL_ID_OUTBOUND_META] == "call_b"
    assert out.buttons == []
    session = loop.sessions.get_or_create("websocket:inherit")
    waiting = ask_state(session.ask_ledger, session_key=session.key)["waiting"]
    assert waiting["call_id"] == "call_b" and waiting["options"] == []


@pytest.mark.asyncio
async def test_b3_a_turn_run_while_the_question_is_open_shows_it_waiting(tmp_path: Path) -> None:
    """MIT-2370 bug 3: the model request says the open question waits for the user."""
    model = _Model([_ask("call_a"), LLMResponse(content="reminded", finish_reason="stop")])
    loop = _model_loop(tmp_path, model)
    await _ask_then(loop, "b3")
    await loop._process_message(
        InboundMessage(
            channel="cli",
            sender_id="cron",
            chat_id="b3",
            content="Reminder: invented plants",
            metadata={"_cron_trigger": {"job_id": "job_1", "run_id": "run_1"}},
        )
    )
    request = model.requests[-1]
    assert_strict_tool_pairing(request[1:])
    assert [m.get("content") for m in request if m.get("tool_call_id") == "call_a"] == [ASK_USER_WAITING_CONTENT]
    session = loop.sessions.get_or_create("cli:b3")
    assert _ask_results(session, "call_a") == []  # nothing stored: the reply still answers it
    assert ask_state(session.ask_ledger, session_key=session.key)["waiting"]["call_id"] == "call_a"


def _local_ago(hours: float) -> str:
    # The session writer stamps naive local time; the loop reads the real clock.
    return (datetime.now() - timedelta(hours=hours)).isoformat()


def _stamped(message: dict[str, Any], hours_ago: float) -> dict[str, Any]:
    return {**message, "timestamp": _local_ago(hours_ago)}


_AGREEMENT_CASES: dict[str, tuple[list[dict[str, Any]], str | None]] = {
    "open": (
        [_stamped(_user("go", 0), 2), _stamped(_asked("call_a", None), 1)],
        "call_a",
    ),
    "answered": (
        [
            _stamped(_user("go", 0), 2),
            _stamped(_asked("call_a", None), 1),
            _stamped(_tool("call_a", "Blue", 0, **{ASK_ANSWER_TURN_ID_KEY: "turn-1"}), 1),
            _stamped({"role": "assistant", "content": "Blue it is."}, 1),
        ],
        None,
    ),
    "superseded": (
        [
            _stamped(_user("go", 0), 3),
            _stamped(_asked("call_old", None), 3),
            _stamped(_user("something else", 0), 2),
            _stamped(_asked("call_a", None), 1),
        ],
        "call_a",
    ),
    "expired": (
        [_stamped(_user("go", 0), 30), _stamped(_asked("call_a", None), 25)],
        None,
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(_AGREEMENT_CASES))
async def test_routing_ask_state_and_the_placeholder_agree(tmp_path: Path, case: str) -> None:
    """MIT-2370 review: one rule (``open_ask_call``), three consumers.

    Reply routing, the ``waiting`` clients are told, and the call the model
    is shown as waiting for the user name the same question, or none.
    """
    rows, expected = _AGREEMENT_CASES[case]
    model = _Model([LLMResponse(content="reminded", finish_reason="stop")])
    loop = _model_loop(tmp_path, model)
    key = f"cli:{case}"
    session = loop.sessions.get_or_create(key)
    session.messages.extend(dict(m) for m in rows)
    loop.sessions.save(session)

    await loop._process_message(
        InboundMessage(
            channel="cli",
            sender_id="cron",
            chat_id=case,
            content="Reminder: invented plants",
            metadata={"_cron_trigger": {"job_id": "job_1", "run_id": "run_1"}},
        )
    )

    request = model.requests[-1]
    assert_strict_tool_pairing(request[1:])
    shown_waiting = [m["tool_call_id"] for m in request if m.get("content") == ASK_USER_WAITING_CONTENT]
    session = loop.sessions.get_or_create(key)
    routed = ask_answer_target(session.messages, session.get_history(), session.metadata)
    waiting = (ask_state(session.ask_ledger, session_key=key) or {}).get("waiting")
    assert routed == expected
    assert (waiting or {}).get("call_id") == expected
    assert shown_waiting == ([expected] if expected is not None else [])


def test_a_shared_room_has_no_open_question() -> None:
    """Room turns never answer a parked call, so none is shown as waiting there."""
    rows, expected = _AGREEMENT_CASES["superseded"]
    session = Session(key="websocket:room")
    session.messages.extend(dict(m) for m in rows)

    assert open_ask_call(session.messages, session.get_history(), {}) == expected
    assert open_ask_call(session.messages, session.get_history(), {"shared_room": True}) is None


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


# -- review fixes (MIT-2368) -------------------------------------------------


@pytest.mark.asyncio
async def test_no_write_after_the_first_checkpoint_outdates_it(tmp_path: Path) -> None:
    """An answering turn checkpoints; a restart then still trusts that checkpoint.

    The loader discards a sidecar checkpoint once the record is newer than it
    (a lone header write would do that). The answer is stored by a full save
    before the turn's first checkpoint, and nothing writes the record between
    that checkpoint and the turn's end. Read from disk while the tool runs,
    as a restart would, the checkpoint is accepted and the answer is there.
    """
    held = _HeldTool()
    loop = _loop(
        tmp_path,
        [
            _ask("call_a"),
            LLMResponse(content="", finish_reason="tool_calls", tool_calls=[ToolCallRequest(id="call_held", name="held", arguments={})]),
        ],
    )
    loop.tools.register(held)
    key = "cli:checkpoint"
    await loop._process_message(InboundMessage(channel="cli", sender_id="user", chat_id="checkpoint", content="go"))
    task = asyncio.create_task(
        loop._dispatch_one(InboundMessage(channel="cli", sender_id="user", chat_id="checkpoint", content="Blue"), asyncio.Queue())
    )
    try:
        await asyncio.wait_for(held.started.wait(), timeout=5)
        restarted = SessionManager(loop.sessions.workspace).get_or_create(key)
        checkpoint = restarted.metadata.get(RUNTIME_CHECKPOINT_KEY)
        assert isinstance(checkpoint, dict) and checkpoint["phase"] == "awaiting_tools"
        assert checkpoint.get("turn_had_write") is not True or checkpoint["pending_tool_calls"]
        assert _ask_results(restarted, "call_a") == ["Blue"]
        # What the next turn (or recovery) materializes from it.
        assert restore_runtime_checkpoint(restarted)
        assert_strict_tool_pairing(restarted.get_history())
        assert ask_state(build_ask_ledger(restarted.messages, restarted.get_history()), session_key=None)["waiting"] is None
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        held.release.set()


ODD_TIMESTAMPS: list[Any] = [
    "9999-12-31T00:00:00+00:00",
    "9999-12-31T23:59:59+00:00",
    "9999-12-31T23:59:59",
    "0001-01-01T00:00:00+00:00",
    "0001-01-01T00:00:00",
    "not-a-date",
    "",
    1_700_000_000,
    1.5,
    None,
    ["x"],
    {"at": 1},
]


@pytest.mark.parametrize("stamp", ODD_TIMESTAMPS, ids=[repr(v) for v in ODD_TIMESTAMPS])
def test_ledger_never_raises_for_any_timestamp(tmp_path: Path, stamp: Any) -> None:
    """Open and answered asks with any stamp: compute, project, save, read."""
    manager = SessionManager(tmp_path)
    session = manager.get_or_create("websocket:odd")
    session.add_message("user", "go")
    session.messages.append({**_asked("call_old", None), "timestamp": stamp})
    session.messages.append({"role": "tool", "tool_call_id": "call_old", "name": "ask_user", "content": "Left", "timestamp": stamp})
    session.messages.append({**_asked("call_open", None), "timestamp": stamp})
    for tz in ("UTC", "America/Los_Angeles", "Asia/Tokyo"):
        from agent.test_ask_user_resume_table import local_timezone

        with local_timezone(tz):
            manager.save(session)
            stored = _first_line(manager, session.key)[ASK_LEDGER_RECORD_FIELD]
            assert stored is not None and stored["pending_call_id"] == "call_open"
            blob = ask_state(stored, session_key=session.key)
            assert blob is not None
            assert _by_id(blob)["call_old"]["state"] == "answered"
            assert _by_id(blob)["call_open"]["state"] in {"waiting", "expired"}
            session.messages.append({"role": "assistant", "content": "x", "timestamp": stamp})


def test_a_ledger_that_cannot_be_computed_never_fails_a_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record is saved without a ledger, and readers report nothing."""
    manager = SessionManager(tmp_path)
    session = manager.get_or_create("websocket:broken-ledger")
    session.add_message("user", "go")
    session.messages.append(_asked("call_a", 0.1))
    manager.save(session)
    rev_before = session.ask_ledger["rev"]

    def explode(*_: Any, **__: Any) -> dict[str, Any]:
        raise RuntimeError("ledger bug")

    monkeypatch.setattr(ask_ledger, "build_ask_ledger", explode)
    session.add_message("assistant", "more")
    manager.save(session)  # must not raise
    header = _first_line(manager, session.key)
    assert header[ASK_LEDGER_RECORD_FIELD] is None
    assert SessionManager(tmp_path).get_or_create(session.key).messages[-1]["content"] == "more"
    # Readers: no stored ledger, and computing one on read fails the same
    # way, so nothing is reported (the app keeps its own fallback).
    assert ask_state(manager.current_ask_ledger(session.key), session_key=session.key) is None
    assert ask_ledger.ask_ledger_for_read(None, lambda: session) is None

    monkeypatch.undo()
    session.add_message("assistant", "recovered")
    manager.save(session)
    assert _first_line(manager, session.key)[ASK_LEDGER_RECORD_FIELD]["rev"] > rev_before


def test_a_failing_projection_reports_nothing() -> None:
    blob = ask_state({"v": 1, "rev": 3, "pending_call_id": "call_a", "asks": "not-a-list"}, session_key="websocket:x")
    assert blob is None


@pytest.mark.asyncio
async def test_a_turn_survives_a_ledger_that_cannot_be_computed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = _loop(tmp_path, [_ask("call_a"), LLMResponse(content="done", finish_reason="stop")])
    await loop._process_message(InboundMessage(channel="cli", sender_id="user", chat_id="nolg", content="go"))

    def explode(*_: Any, **__: Any) -> dict[str, Any]:
        raise RuntimeError("ledger bug")

    monkeypatch.setattr(ask_ledger, "build_ask_ledger", explode)
    out = await loop._process_message(InboundMessage(channel="cli", sender_id="user", chat_id="nolg", content="Blue"))
    assert out is not None and out.content == "done"
    session = loop.sessions.get_or_create("cli:nolg")
    assert [m.get("content") for m in session.messages if m.get("tool_call_id") == "call_a"] == ["Blue"]


def test_reused_call_id_reports_the_latest_ask() -> None:
    """ask(q) -> answer(q) -> ask(q): the second ask is waiting, listed once."""
    messages = [
        _user("go", 3),
        _asked("call_q", 2.5, turn_id="t-1"),
        _tool("call_q", "Left", 2),
        _user("again", 1.5),
        _asked("call_q", 1, turn_id="t-2"),
    ]
    blob = ask_state(build_ask_ledger(messages, messages), session_key=None, now=NOW)
    assert blob is not None
    assert blob["waiting"] is not None and blob["waiting"]["call_id"] == "call_q"
    assert blob["waiting"]["turn_id"] == "t-2"
    assert blob["asks"] == [
        {
            "call_id": "call_q",
            "turn_id": "t-2",
            "asked_at": _ts(1),
            "state": "waiting",
            "expires_at": (NOW - timedelta(hours=1) + timedelta(hours=24)).isoformat(),
        }
    ]


def test_b5_naive_edge_of_range_timestamp_is_answerable() -> None:
    from agent.test_ask_user_resume_table import ROWS, detect

    row = next(r for r in ROWS if r.name == "ts_far_future_naive_utc_host")
    assert detect(row) == "call_a"
