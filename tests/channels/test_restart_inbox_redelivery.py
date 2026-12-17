"""MIT-2406: a restart does not redeliver the interrupted message as new input.

Each test runs two "processes" over one workspace with the real
``SessionManager``, ``ChatInboxStore``, ``RecoveryCoordinator``, WebSocket
inbox sweep and ``AgentLoop`` admission. A "kill" drops the first process's
objects without any shutdown path: the new process is built over the same
directories while the old turn is still hanging, exactly as the restart tests
in ``tests/agent/test_loop_recovery.py`` do. Start-up then runs in gateway
order: recovery scan, then the WebSocket inbox sweep, then the agent loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from mcp import types as mcp_types

from nanobot.agent.loop import AgentLoop
from nanobot.agent.tools.mcp import MCPToolWrapper
from nanobot.bus.events import InboundMessage
from nanobot.bus.queue import MessageBus
from nanobot.channels.websocket.chat_inbox import ChatInboxStore
from nanobot.channels.websocket.runtime import WebSocketChannel, WebSocketConfig
from nanobot.providers.base import GenerationSettings, LLMResponse, ToolCallRequest
from nanobot.runtime_context import public_history_message
from nanobot.sdk.types import snapshot_from_payload, snapshot_from_session
from nanobot.session.keys import UNIFIED_SESSION_KEY, remember_last_channel
from nanobot.session.manager import SessionManager
from nanobot.session.recovery import (
    PENDING_FOLLOWUPS_KEY,
    PENDING_USER_TURN_KEY,
    RECOVERY_METADATA_KEY,
    RecoveryCoordinator,
    record_pending_followup,
)
from nanobot.webui.gateway_services import build_gateway_services
from nanobot.webui.session_access import _visible_messages  # pyright: ignore[reportPrivateUsage]
from nanobot.webui.transcript import (
    _session_user_event,  # pyright: ignore[reportPrivateUsage]
    build_webui_thread_response,
)

CHAT_ID = "chat-r"
SESSION_KEY = f"websocket:{CHAT_ID}"
HOLD = "hold"
IDEMPOTENCY_META = "ziggy.dev/idempotency_key"
# ``nanobot.runtime_context.INBOUND_SOURCES_HISTORY_META``, spelled out so the
# file also imports on revisions without it (failing-first runs).
INBOUND_SOURCES_HISTORY_META = "_inbound_sources"


class _Model:
    """Scripted provider. A ``HOLD`` step opens a request that never answers."""

    def __init__(self, steps: list[Any]) -> None:
        self.steps = list(steps)
        self.requests: list[list[dict[str, Any]]] = []
        self.holding = asyncio.Event()

    async def chat(self, **kwargs: Any) -> LLMResponse:
        self.requests.append([dict(m) for m in kwargs.get("messages") or []])
        step = self.steps.pop(0) if self.steps else LLMResponse(content="extra", finish_reason="stop")
        if step == HOLD:
            self.holding.set()
            await asyncio.Event().wait()
        return step

    def user_texts(self) -> list[list[str]]:
        """The user rows each model request carried, as plain text."""
        return [
            [_text(m) for m in request if m.get("role") == "user"]
            for request in self.requests
        ]


class _Connector:
    """A connector write that dedupes on its idempotency key, like a real one.

    Shared by both processes: it is the external system, not the runtime.
    ``hang`` makes the first call apply its effect and never answer (the
    process is killed before the response arrives).
    """

    def __init__(self) -> None:
        self.keys: list[str] = []
        self.effects: dict[str, int] = {}
        self.hang = True
        self.applied = asyncio.Event()

    def session(self) -> Any:
        connector = self

        class _Session:
            async def call_tool(self, name: str, arguments: Any = None, **kwargs: Any) -> Any:
                key = (kwargs.get("meta") or {}).get(IDEMPOTENCY_META)
                connector.keys.append(key)
                if key not in connector.effects:
                    connector.effects[key] = 1
                if connector.hang:
                    connector.applied.set()
                    await asyncio.Event().wait()
                return SimpleNamespace(
                    content=[mcp_types.TextContent(type="text", text="sent")],
                    isError=False,
                )

        return _Session()


def _send_tool(connector: _Connector) -> MCPToolWrapper:
    tool_def = SimpleNamespace(
        name="send_message",
        description="Send a message to a contact.",
        inputSchema={"type": "object", "properties": {"to": {"type": "string"}}},
    )
    return MCPToolWrapper(connector.session(), "mail", tool_def, tool_timeout=600)


def _text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    return ""


class _Process:
    """One gateway process: bus, sessions, recovery, agent loop, WebSocket inbox."""

    def __init__(self, workspace: Path, model: _Model, connector: _Connector) -> None:
        self.bus = MessageBus()
        self.sessions = SessionManager(workspace)
        self.recovery = RecoveryCoordinator(self.sessions, self.bus)
        provider = MagicMock()
        provider.get_default_model.return_value = "test-model"
        provider.generation = GenerationSettings()
        provider.chat_stream_with_retry = model.chat
        self.loop = AgentLoop(
            bus=self.bus,
            provider=provider,
            workspace=workspace,
            model="test-model",
            session_manager=self.sessions,
            recovery_admission=self.recovery,
            memory_index_enabled=False,
        )
        self.tool = _send_tool(connector)
        self.loop.tools.register(self.tool)
        self.recovery.tool_is_read_only = self.loop.tools.is_read_only
        cfg = {
            "enabled": True,
            "allowFrom": ["*"],
            "websocketRequiresToken": False,
            "port": 0,
        }
        gateway = build_gateway_services(
            config=WebSocketConfig.model_validate(cfg),
            bus=self.bus,
            session_manager=self.sessions,
            static_dist_path=None,
            workspace_path=workspace,
            default_restrict_to_workspace=False,
            runtime_model_name=None,
            runtime_surface="browser",
            runtime_capabilities_overrides=None,
        )
        self.channel = WebSocketChannel(cfg, self.bus, gateway=gateway)
        self.inbox = ChatInboxStore(workspace)
        self.run_task: asyncio.Task[None] | None = None

    async def start_up(self) -> None:
        """Gateway start-up order: recovery scan, inbox sweep, then the loop."""
        await self.recovery.scan()
        await self.channel._recover_chat_inbox()  # pyright: ignore[reportPrivateUsage]
        self.start_loop()

    def start_loop(self) -> None:
        self.run_task = asyncio.create_task(self.loop.run())

    async def send(self, content: str, client_message_id: str) -> str:
        """Accept a chat message the way the WebSocket send path does."""
        message = InboundMessage(
            channel="websocket",
            sender_id="owner",
            chat_id=CHAT_ID,
            content=content,
            metadata={"webui": True, "client_message_id": client_message_id},
        )
        disposition, _ = await self.inbox.accept(message, client_message_id)
        if disposition != "inserted":
            return disposition
        if not await self.inbox.claim_for_enqueue(CHAT_ID, client_message_id):
            return "duplicate"
        await self.bus.publish_inbound(message)
        return "accepted"

    async def resend(self, content: str, client_message_id: str) -> str:
        """A client resend of a message it already sent: the ack it would get."""
        message = InboundMessage(
            channel="websocket",
            sender_id="owner",
            chat_id=CHAT_ID,
            content=content,
            metadata={"webui": True, "client_message_id": client_message_id},
        )
        disposition, _ = await self.inbox.accept(message, client_message_id)
        if disposition == "conflict":
            return "rejected"
        if not await self.inbox.claim_for_enqueue(CHAT_ID, client_message_id):
            return "duplicate"
        await self.bus.publish_inbound(message)
        return "accepted"

    async def settle(self) -> None:
        """Wait until the loop has nothing queued and no turn running."""
        quiet = 0
        for _ in range(500):
            busy = (
                self.bus.inbound.qsize() > 0
                or bool(self.loop._pending_queues)  # pyright: ignore[reportPrivateUsage]
                or any(
                    not task.done()
                    for tasks in self.loop._active_tasks.values()  # pyright: ignore[reportPrivateUsage]
                    for task in tasks
                )
            )
            quiet = 0 if busy else quiet + 1
            if quiet >= 5:
                return
            await asyncio.sleep(0.02)
        raise AssertionError("the restarted loop never went idle")

    def session_rows(self) -> list[dict[str, Any]]:
        self.sessions.invalidate(SESSION_KEY)
        return list(self.sessions.get_or_create(SESSION_KEY).messages)

    def user_rows(self) -> list[str]:
        return [_text(m) for m in self.session_rows() if m.get("role") == "user"]

    def recovery_state(self) -> dict[str, Any] | None:
        self.sessions.invalidate(SESSION_KEY)
        return self.sessions.get_or_create(SESSION_KEY).metadata.get(RECOVERY_METADATA_KEY)

    async def stop(self) -> None:
        self.loop._running = False  # pyright: ignore[reportPrivateUsage]
        for tasks in list(self.loop._active_tasks.values()):  # pyright: ignore[reportPrivateUsage]
            for task in list(tasks):
                task.cancel()
        if self.run_task is not None:
            self.run_task.cancel()
            with contextlib.suppress(BaseException):
                await self.run_task


async def _reap(old: _Process) -> None:
    old.loop.preserve_inflight_turns_on_shutdown()
    await old.stop()


def _tool_step(call_id: str, tool: MCPToolWrapper, to: str = "ana") -> LLMResponse:
    return LLMResponse(
        content="",
        finish_reason="tool_calls",
        tool_calls=[ToolCallRequest(id=call_id, name=tool.name, arguments={"to": to})],
    )


async def _wait_for(predicate: Any, what: str) -> None:
    for _ in range(500):
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def _snapshot_sessions(process: _Process) -> dict[str, bytes]:
    """The session store's files as they are on disk now."""
    root = process.sessions.sessions_dir
    return {path.name: path.read_bytes() for path in root.iterdir() if path.is_file()}


def _lose_writes_since(process: _Process, snapshot: dict[str, bytes]) -> None:
    """A power loss: every session write since *snapshot* never reached disk."""
    root = process.sessions.sessions_dir
    for path in list(root.iterdir()):
        if path.is_file() and path.name not in snapshot:
            path.unlink()
    for name, data in snapshot.items():
        (root / name).write_bytes(data)


def _reopen_receipt(workspace: Path, client_message_id: str) -> None:
    """A receipt close that never landed: the turn finished, the receipt stayed open."""
    with sqlite3.connect(workspace / "chat" / "inbox.sqlite3") as connection:
        connection.execute(
            "UPDATE chat_inbox SET state = 'enqueued' WHERE chat_id = ? AND client_message_id = ?",
            (CHAT_ID, client_message_id),
        )


async def _open_receipts(process: _Process) -> list[str]:
    return [record.client_message_id for record in await process.inbox.recoverable()]


def _receipt_ids(state: dict[str, Any] | None) -> list[str]:
    return [r["client_message_id"] for r in (state or {}).get("receipts", [])]


# -- case 1: kill after a connector write applied, before its response --------


async def _kill_during_connector_write(
    tmp_path: Path,
) -> tuple[_Process, _Connector]:
    connector = _Connector()
    first_model = _Model([])
    old = _Process(tmp_path, first_model, connector)
    first_model.steps = [_tool_step("call-send", old.tool)]
    old.start_loop()
    assert await old.send("send ana the photos", "cm-a") == "accepted"
    await asyncio.wait_for(connector.applied.wait(), timeout=10)
    assert connector.effects == {connector.keys[0]: 1}
    return old, connector


@pytest.mark.asyncio
async def test_kill_during_connector_write_waits_for_the_user_and_continue_writes_once(
    tmp_path: Path,
) -> None:
    old, connector = await _kill_during_connector_write(tmp_path)
    original_key = connector.keys[0]
    connector.hang = False

    model = _Model([
        _tool_step("call-send-2", old.tool),
        LLMResponse(content="Sent.", finish_reason="stop"),
    ])
    new = _Process(tmp_path, model, connector)
    try:
        await new.start_up()
        await new.settle()

        # The redelivered message was dropped: nothing ran by itself.
        assert model.requests == [], model.user_texts()
        state = new.recovery_state()
        assert state is not None
        assert (state["status"], state["reason"]) == ("awaiting_user", "tool_state_unknown")
        assert _receipt_ids(state) == ["cm-a"]
        assert new.user_rows() == ["send ana the photos"]
        assert connector.keys == [original_key]
        # Its receipt stays open while the recovery waits.
        assert await _open_receipts(new) == ["cm-a"]

        # A client resend of the same message after the restart is a duplicate.
        assert await new.resend("send ana the photos", "cm-a") == "duplicate"
        await new.settle()
        assert model.requests == []

        # Continue carries on with the same idempotency key: one effect.
        await new.recovery.handle_action(
            "continue", {"chat_id": CHAT_ID, "recovery_id": state["recovery_id"]}
        )
        await new.settle()
        assert len(model.requests) == 2
        assert connector.keys == [original_key, original_key]
        assert connector.effects == {original_key: 1}
        assert new.user_rows() == ["send ana the photos"]
        assert _text(new.session_rows()[-1]) == "Sent."
        assert await _open_receipts(new) == ["cm-a"]

        # The WebUI turn coordinator reports the continuation's end; that
        # resolves the recovery and closes the receipt.
        await new.recovery.turn_completed(SESSION_KEY)
        state = new.recovery_state()
        assert state is not None
        assert (state["status"], state["reason"]) == ("recovered", "continued")
        assert await _open_receipts(new) == []
    finally:
        await new.stop()
        await _reap(old)


# -- case 2: kill with A's model request open and B accepted, not started -----


async def _kill_with_a_open_and_b_waiting(
    tmp_path: Path,
    *,
    before_b: list[dict[str, bytes]] | None = None,
) -> _Process:
    connector = _Connector()
    first_model = _Model([HOLD])
    old = _Process(tmp_path, first_model, connector)
    old.start_loop()
    assert await old.send("question A", "cm-a") == "accepted"
    await asyncio.wait_for(first_model.holding.wait(), timeout=10)
    if before_b is not None:
        before_b.append(_snapshot_sessions(old))
    assert await old.send("question B", "cm-b") == "accepted"
    await _wait_for(
        lambda: (
            (queue := old.loop._pending_queues.get(SESSION_KEY)) is not None  # pyright: ignore[reportPrivateUsage]
            and queue.qsize() > 0
        ),
        "B to wait behind A",
    )
    return old


@pytest.mark.asyncio
async def test_kill_with_one_message_open_and_one_waiting_runs_b_once_and_supersedes_a(
    tmp_path: Path,
) -> None:
    old = await _kill_with_a_open_and_b_waiting(tmp_path)
    old.sessions.invalidate(SESSION_KEY)
    journal = old.sessions.get_or_create(SESSION_KEY).metadata.get(PENDING_FOLLOWUPS_KEY)
    assert [entry["content"] for entry in journal] == ["question B"]
    # Both receipts stay open until their messages are finished.
    assert await _open_receipts(old) == ["cm-a", "cm-b"]

    model = _Model([
        LLMResponse(content="Answer B.", finish_reason="stop"),
        LLMResponse(content="extra", finish_reason="stop"),
    ])
    new = _Process(tmp_path, model, _Connector())
    try:
        await new.start_up()
        await new.settle()

        # Both inbox copies are dropped (the session holds A and B). The
        # journal requeues B and, as user input, it supersedes A's recovery:
        # existing behaviour. B runs once, on its own; A is never re-run or
        # joined to B, and answering A needs the user to ask again.
        assert model.user_texts() == [["question A", "question B"]]
        assert [_text(m) for m in new.session_rows()] == [
            "question A",
            "Task recovery was superseded by a newer message.",
            "question B",
            "Answer B.",
        ]
        state = new.recovery_state()
        assert state is not None
        assert (state["status"], state["reason"]) == ("recovered", "superseded")
        assert PENDING_FOLLOWUPS_KEY not in new.sessions.get_or_create(SESSION_KEY).metadata
        # A's receipt closed with the supersede, B's with its turn.
        assert await _open_receipts(new) == []

        assert await new.resend("question A", "cm-a") == "duplicate"
        assert await new.resend("question B", "cm-b") == "duplicate"
        await new.settle()
        assert len(model.requests) == 1
    finally:
        await new.stop()
        await _reap(old)


# -- LOSS guards: a redelivery the session does not hold is real input -------


@pytest.mark.asyncio
async def test_lost_user_row_save_makes_the_redelivery_real_input(tmp_path: Path) -> None:
    connector = _Connector()
    first_model = _Model([HOLD])
    old = _Process(tmp_path, first_model, connector)
    before = _snapshot_sessions(old)
    old.start_loop()
    assert await old.send("question A", "cm-a") == "accepted"
    await asyncio.wait_for(first_model.holding.wait(), timeout=10)
    _lose_writes_since(old, before)

    model = _Model([LLMResponse(content="Answer A.", finish_reason="stop")])
    new = _Process(tmp_path, model, connector)
    try:
        await new.start_up()
        await new.settle()

        assert model.user_texts() == [["question A"]]
        assert new.user_rows() == ["question A"]
        assert new.recovery_state() is None
        assert await _open_receipts(new) == []
    finally:
        await new.stop()
        await _reap(old)


@pytest.mark.asyncio
async def test_lost_journal_write_makes_the_follow_up_redelivery_real_input(
    tmp_path: Path,
) -> None:
    snapshots: list[dict[str, bytes]] = []
    old = await _kill_with_a_open_and_b_waiting(tmp_path, before_b=snapshots)
    _lose_writes_since(old, snapshots[0])

    model = _Model([
        LLMResponse(content="Answer B.", finish_reason="stop"),
        LLMResponse(content="extra", finish_reason="stop"),
    ])
    new = _Process(tmp_path, model, _Connector())
    try:
        await new.start_up()
        await new.settle()

        # A is still held (its row survived); B is not, so its inbox copy is
        # new input: it supersedes A's recovery and is answered once.
        assert model.user_texts() == [["question A", "question B"]]
        assert new.user_rows() == ["question A", "question B"]
        state = new.recovery_state()
        assert state is not None
        assert (state["status"], state["reason"]) == ("recovered", "superseded")
        assert await _open_receipts(new) == []
    finally:
        await new.stop()
        await _reap(old)


@pytest.mark.asyncio
async def test_message_read_but_neither_saved_nor_journaled_is_answered_once(
    tmp_path: Path,
) -> None:
    connector = _Connector()
    old = _Process(tmp_path, _Model([]), connector)
    old.loop._concurrency_gate = asyncio.Semaphore(0)  # pyright: ignore[reportPrivateUsage]
    old.start_loop()
    assert await old.send("question A", "cm-a") == "accepted"
    await _wait_for(
        lambda: old.bus.inbound.qsize() == 0
        and SESSION_KEY in old.loop._pending_queues,  # pyright: ignore[reportPrivateUsage]
        "the loop to read A",
    )
    await asyncio.sleep(0.1)
    assert old.user_rows() == []

    model = _Model([LLMResponse(content="Answer A.", finish_reason="stop")])
    new = _Process(tmp_path, model, connector)
    try:
        await new.start_up()
        await new.settle()

        assert model.user_texts() == [["question A"]]
        assert new.user_rows() == ["question A"]
        assert await _open_receipts(new) == []
    finally:
        await new.stop()
        await _reap(old)


@pytest.mark.asyncio
async def test_message_accepted_before_the_loop_took_it_is_answered_once(
    tmp_path: Path,
) -> None:
    connector = _Connector()
    old = _Process(tmp_path, _Model([]), connector)  # its loop never runs
    assert await old.send("question A", "cm-a") == "accepted"

    model = _Model([LLMResponse(content="Answer A.", finish_reason="stop")])
    new = _Process(tmp_path, model, connector)
    try:
        await new.start_up()
        await new.settle()

        assert model.user_texts() == [["question A"]]
        assert new.user_rows() == ["question A"]
        assert new.recovery_state() is None
        assert await _open_receipts(new) == []
        assert await new.resend("question A", "cm-a") == "duplicate"
        await new.settle()
        assert len(model.requests) == 1
    finally:
        await new.stop()


# -- dedupe sources and terminal paths ----------------------------------------


@pytest.mark.asyncio
async def test_restart_after_a_finished_turn_redelivers_nothing(tmp_path: Path) -> None:
    connector = _Connector()
    first = _Model([LLMResponse(content="Answer A.", finish_reason="stop")])
    old = _Process(tmp_path, first, connector)
    old.start_loop()
    assert await old.send("question A", "cm-a") == "accepted"
    await old.settle()
    assert len(first.requests) == 1
    assert await _open_receipts(old) == []

    model = _Model([])
    new = _Process(tmp_path, model, connector)
    try:
        await new.recovery.scan()
        assert new.bus.inbound.qsize() == 0
        await new.channel._recover_chat_inbox()  # pyright: ignore[reportPrivateUsage]
        assert new.bus.inbound.qsize() == 0
        new.start_loop()
        await new.settle()

        assert model.requests == []
        assert new.user_rows() == ["question A"]
        assert new.recovery_state() is None
    finally:
        await new.stop()
        await _reap(old)


@pytest.mark.asyncio
async def test_redelivery_of_a_finished_message_is_dropped_and_its_receipt_closed(
    tmp_path: Path,
) -> None:
    """The turn finished but its receipt close never landed: the stored user
    row holds the message, so the redelivery is dropped, not re-run."""
    connector = _Connector()
    old = _Process(tmp_path, _Model([LLMResponse(content="Answer A.", finish_reason="stop")]), connector)
    old.start_loop()
    assert await old.send("question A", "cm-a") == "accepted"
    await old.settle()
    _reopen_receipt(tmp_path, "cm-a")

    model = _Model([LLMResponse(content="again", finish_reason="stop")])
    new = _Process(tmp_path, model, connector)
    try:
        await new.start_up()
        await new.settle()

        assert model.requests == []
        assert new.user_rows() == ["question A"]
        assert await _open_receipts(new) == []
    finally:
        await new.stop()
        await _reap(old)


async def _kill_with_a_open(tmp_path: Path) -> _Process:
    first_model = _Model([HOLD])
    old = _Process(tmp_path, first_model, _Connector())
    old.start_loop()
    assert await old.send("question A", "cm-a") == "accepted"
    await asyncio.wait_for(first_model.holding.wait(), timeout=10)
    return old


@pytest.mark.asyncio
async def test_waiting_recovery_keeps_its_receipt_across_restarts_even_after_compaction(
    tmp_path: Path,
) -> None:
    old = await _kill_with_a_open(tmp_path)
    processes = [old]
    try:
        first = _Process(tmp_path, _Model([]), _Connector())
        processes.append(first)
        await first.start_up()
        await first.settle()
        state = first.recovery_state()
        assert state is not None
        assert state["status"] == "awaiting_user"
        assert _receipt_ids(state) == ["cm-a"]
        assert await _open_receipts(first) == ["cm-a"]

        # Compaction drops the user row; the recovery record still holds it.
        session = first.sessions.get_or_create(SESSION_KEY)
        session.messages = []
        first.sessions.save(session)

        model = _Model([])
        second = _Process(tmp_path, model, _Connector())
        processes.append(second)
        await second.start_up()
        await second.settle()

        assert model.requests == []
        assert second.user_rows() == []
        state = second.recovery_state()
        assert state is not None
        assert state["status"] == "awaiting_user"
        assert _receipt_ids(state) == ["cm-a"]
        assert await _open_receipts(second) == ["cm-a"]
    finally:
        for process in reversed(processes):
            await _reap(process)


@pytest.mark.asyncio
async def test_dismiss_closes_the_receipt_and_starts_no_work(tmp_path: Path) -> None:
    old = await _kill_with_a_open(tmp_path)
    model = _Model([])
    new = _Process(tmp_path, model, _Connector())
    try:
        await new.start_up()
        await new.settle()
        state = new.recovery_state()
        assert state is not None
        assert await _open_receipts(new) == ["cm-a"]

        await new.recovery.handle_action(
            "dismiss", {"chat_id": CHAT_ID, "recovery_id": state["recovery_id"]}
        )
        await new.settle()

        assert model.requests == []
        state = new.recovery_state()
        assert state is not None
        assert (state["status"], state["reason"]) == ("recovered", "dismissed")
        assert await _open_receipts(new) == []
        assert new.user_rows() == ["question A"]
    finally:
        await new.stop()
        await _reap(old)


@pytest.mark.asyncio
async def test_new_message_after_restart_still_supersedes_the_waiting_recovery(
    tmp_path: Path,
) -> None:
    old, connector = await _kill_during_connector_write(tmp_path)
    original_key = connector.keys[0]
    connector.hang = False

    model = _Model([LLMResponse(content="Answer C.", finish_reason="stop")])
    new = _Process(tmp_path, model, connector)
    try:
        await new.start_up()
        await new.settle()
        assert model.requests == []

        assert await new.send("never mind, question C", "cm-c") == "accepted"
        await new.settle()

        assert model.user_texts() == [["send ana the photos", "never mind, question C"]]
        assert new.user_rows() == ["send ana the photos", "never mind, question C"]
        state = new.recovery_state()
        assert state is not None
        assert (state["status"], state["reason"]) == ("recovered", "superseded")
        assert connector.keys == [original_key]
        # The superseded message's receipt and the new message's are closed.
        assert await _open_receipts(new) == []
    finally:
        await new.stop()
        await _reap(old)


# -- journal replay ------------------------------------------------------------


def _journal(sessions: SessionManager, key: str, chat_id: str, content: str, cid: str) -> None:
    session = sessions.get_or_create(key)
    session.metadata["webui"] = True
    assert record_pending_followup(
        session,
        InboundMessage(
            channel="websocket",
            sender_id="owner",
            chat_id=chat_id,
            content=content,
            metadata={"webui": True, "client_message_id": cid},
        ),
    )
    sessions.save(session)


@pytest.mark.asyncio
async def test_unified_session_replays_websocket_follow_ups_behind_another_channels_root(
    tmp_path: Path,
) -> None:
    sessions = SessionManager(tmp_path)
    session = sessions.get_or_create(UNIFIED_SESSION_KEY)
    session.messages.append({"role": "user", "content": "from another channel"})
    session.metadata[PENDING_USER_TURN_KEY] = True
    remember_last_channel(session.metadata, "telegram", "tg-1")
    sessions.save(session)
    _journal(sessions, UNIFIED_SESSION_KEY, CHAT_ID, "question B", "cm-b")

    bus = MessageBus()
    coordinator = RecoveryCoordinator(SessionManager(tmp_path), bus, unified_session=True)
    await coordinator.scan()

    queued = bus.inbound.get_nowait()
    assert (queued.channel, queued.chat_id, queued.content) == ("websocket", CHAT_ID, "question B")
    assert queued.metadata["client_message_id"] == "cm-b"
    assert queued.session_key == UNIFIED_SESSION_KEY
    assert bus.inbound.empty()


@pytest.mark.asyncio
async def test_repeated_scan_publishes_a_journal_entry_once(tmp_path: Path) -> None:
    sessions = SessionManager(tmp_path)
    _journal(sessions, SESSION_KEY, CHAT_ID, "question B", "cm-b")

    bus = MessageBus()
    coordinator = RecoveryCoordinator(SessionManager(tmp_path), bus)
    await coordinator.scan()
    await coordinator.scan()

    assert bus.inbound.qsize() == 1


@pytest.mark.asyncio
async def test_follow_ups_of_sessions_evicted_from_the_cache_are_all_answered(
    tmp_path: Path,
) -> None:
    keys = [f"websocket:chat-{index}" for index in range(4)]
    for index, key in enumerate(keys):
        _journal(SessionManager(tmp_path), key, f"chat-{index}", f"question {index}", f"cm-{index}")

    model = _Model([LLMResponse(content=f"Answer {i}.", finish_reason="stop") for i in range(4)])
    new = _Process(tmp_path, model, _Connector())
    new.sessions._max_cached_sessions = 1  # pyright: ignore[reportPrivateUsage]
    try:
        await new.recovery.scan()
        gc.collect()
        new.start_loop()
        await new.settle()

        assert sorted(texts[-1] for texts in model.user_texts()) == [
            f"question {index}" for index in range(4)
        ]
        for key in keys:
            new.sessions.invalidate(key)
            assert PENDING_FOLLOWUPS_KEY not in new.sessions.get_or_create(key).metadata
    finally:
        await new.stop()


# -- the receipt stays runtime-private ----------------------------------------


@pytest.mark.asyncio
async def test_inbound_receipt_never_reaches_a_client_facing_serialization(
    tmp_path: Path,
) -> None:
    process = _Process(tmp_path, _Model([LLMResponse(content="Answer A.", finish_reason="stop")]), _Connector())
    process.start_loop()
    try:
        assert await process.send("question A", "cm-a") == "accepted"
        await process.settle()
    finally:
        await process.stop()
    process.sessions.invalidate(SESSION_KEY)
    session = process.sessions.get_or_create(SESSION_KEY)
    row = next(m for m in session.messages if m.get("role") == "user")
    # Persisted on the row, for the runtime only.
    assert row[INBOUND_SOURCES_HISTORY_META] == [
        {"chat_id": CHAT_ID, "client_message_id": "cm-a"}
    ]

    stored = process.sessions.read_session_file(SESSION_KEY)
    assert stored is not None
    serialized: list[object] = [
        public_history_message(row),
        _session_user_event(SESSION_KEY, row),
        SessionManager.shareable_messages(session.messages, "Owner"),
        snapshot_from_session(session).messages,
        snapshot_from_session(session, include_runtime_context=True).messages,
        snapshot_from_payload(stored).messages,
        snapshot_from_payload(stored, include_runtime_context=True).messages,
        session.get_history(),
        _visible_messages(session.messages),
        build_webui_thread_response(SESSION_KEY, session_messages=session.messages),
    ]
    for item in serialized:
        text = json.dumps(item, default=str)
        assert INBOUND_SOURCES_HISTORY_META not in text
        assert "cm-a" not in text
