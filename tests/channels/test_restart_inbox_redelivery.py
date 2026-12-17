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
import shutil
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from mcp import types as mcp_types

from nanobot.agent.loop import AgentLoop
from nanobot.agent.tools.base import Tool
from nanobot.agent.tools.mcp import MCPToolWrapper
from nanobot.bus.events import InboundMessage
from nanobot.bus.queue import MessageBus
from nanobot.channels.websocket.chat_inbox import ChatInboxStore
from nanobot.channels.websocket.runtime import WebSocketChannel, WebSocketConfig
from nanobot.providers.base import GenerationSettings, LLMResponse, ToolCallRequest
from nanobot.runtime_context import public_history_message
from nanobot.sdk.types import snapshot_from_payload, snapshot_from_session
from nanobot.session.goal_state import GOAL_STATE_KEY
from nanobot.session.keys import UNIFIED_SESSION_KEY, remember_last_channel
from nanobot.session.manager import SessionManager
from nanobot.session.recovery import (
    PENDING_FOLLOWUPS_KEY,
    PENDING_USER_TURN_KEY,
    RECOVERY_METADATA_KEY,
    RecoveryCoordinator,
    record_pending_followup,
)
from nanobot.session.webui_turns import WebuiTurnCoordinator
from nanobot.webui.gateway_services import build_gateway_services
from nanobot.webui.session_access import _visible_messages  # pyright: ignore[reportPrivateUsage]
from nanobot.webui.session_list_index import list_webui_sessions
from nanobot.webui.transcript import (
    _session_user_event,  # pyright: ignore[reportPrivateUsage]
    build_webui_thread_response,
)

CHAT_ID = "chat-r"
SESSION_KEY = f"websocket:{CHAT_ID}"
HOLD = "hold"
IDEMPOTENCY_META = "ziggy.dev/idempotency_key"
# ``nanobot.bus.events.INBOUND_META_INBOX_REDELIVERY`` and
# ``nanobot.session.recovery.FINISHED_RECEIPTS_KEY``, spelled out so the file
# also imports on revisions without them (failing-first runs).
INBOX_REDELIVERY_META = "_inbox_redelivery"
FINISHED_RECEIPTS_KEY = "finished_inbound_receipts"


class _Model:
    """Scripted provider. A ``HOLD`` step opens a request that never answers."""

    def __init__(self, steps: list[Any]) -> None:
        self.steps = list(steps)
        self.requests: list[list[dict[str, Any]]] = []
        self.offered: list[set[str]] = []
        self.holding = asyncio.Event()

    async def chat(self, **kwargs: Any) -> LLMResponse:
        self.requests.append([dict(m) for m in kwargs.get("messages") or []])
        self.offered.append(
            {
                schema["function"]["name"]
                for schema in kwargs.get("tools") or []
                if isinstance(schema, dict) and isinstance(schema.get("function"), dict)
            }
        )
        step = self.steps.pop(0) if self.steps else LLMResponse(content="extra", finish_reason="stop")
        if step == HOLD:
            self.holding.set()
            await asyncio.Event().wait()
        if isinstance(step, Exception):
            raise step
        if isinstance(step, tuple):
            # (gate, response): hold the request open until the gate is set.
            gate, response = step
            self.holding.set()
            await gate.wait()
            return response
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

    def __init__(
        self,
        workspace: Path,
        model: _Model,
        connector: _Connector,
        *,
        turn_coordinator: bool = False,
    ) -> None:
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
        if turn_coordinator:
            # The gateway's WebUI turn coordinator: it reports each turn's
            # end, with its outcome, to recovery.
            WebuiTurnCoordinator(
                bus=self.bus,
                sessions=self.sessions,
                schedule_background=lambda coro: coro.close(),
                recovery=self.recovery,
            ).subscribe()

    def outbound_texts(self) -> list[str]:
        texts: list[str] = []
        while not self.bus.outbound.empty():
            message = self.bus.outbound.get_nowait()
            if isinstance(message.content, str) and message.content:
                texts.append(message.content)
        return texts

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


async def _wait_for_receipts(process: _Process, expected: list[str]) -> None:
    """A terminal drop closes its receipt in the background, after a save."""
    for _ in range(250):
        if await _open_receipts(process) == expected:
            return
        await asyncio.sleep(0.02)
    assert await _open_receipts(process) == expected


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
    """The turn finished but its receipt close never landed: the session's
    finished list (saved with the turn) holds the message, so the redelivery
    is dropped, not re-run, and its receipt is closed."""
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
        await _wait_for_receipts(new, [])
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
async def test_waiting_recovery_keeps_its_receipt_across_two_restarts(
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

        model = _Model([])
        second = _Process(tmp_path, model, _Connector())
        processes.append(second)
        await second.start_up()
        await second.settle()

        assert model.requests == []
        assert second.user_rows() == ["question A"]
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


def _assert_private(item: object) -> None:
    text = json.dumps(item, default=str)
    for leak in (
        '"client_message_id": "cm-a"',
        "pending_user_turn_sources",
        '"receipts"',
        FINISHED_RECEIPTS_KEY,
    ):
        assert leak not in text, (leak, text)


def _client_serializations(process: _Process) -> list[object]:
    process.sessions.invalidate(SESSION_KEY)
    session = process.sessions.get_or_create(SESSION_KEY)
    stored = process.sessions.read_session_file(SESSION_KEY)
    assert stored is not None
    rows = [m for m in session.messages if m.get("role") == "user"]
    return [
        *[public_history_message(row) for row in rows],
        *[_session_user_event(SESSION_KEY, row) for row in rows],
        SessionManager.shareable_messages(session.messages, "Owner"),
        snapshot_from_session(session).messages,
        snapshot_from_session(session, include_runtime_context=True).messages,
        snapshot_from_payload(stored).messages,
        snapshot_from_payload(stored, include_runtime_context=True).messages,
        snapshot_from_session(session).metadata,
        snapshot_from_session(session, include_runtime_context=True).metadata,
        snapshot_from_payload(stored).metadata,
        snapshot_from_payload(stored, include_runtime_context=True).metadata,
        session.get_history(),
        _visible_messages(session.messages),
        build_webui_thread_response(SESSION_KEY, session_messages=session.messages),
    ]


@pytest.mark.asyncio
async def test_inbound_receipt_never_reaches_a_client_facing_serialization(
    tmp_path: Path,
) -> None:
    """Rows, snapshots (messages and metadata) and recovery RPC results, while
    a recovery waits and after its turn completed."""
    old = await _kill_with_a_open(tmp_path)
    model = _Model([LLMResponse(content="Answer A.", finish_reason="stop")])
    new = _Process(tmp_path, model, _Connector())
    try:
        await new.start_up()
        await new.settle()
        state = new.recovery_state()
        assert state is not None and state["status"] == "awaiting_user"
        # The runtime does keep the receipt, in the recovery record.
        assert _receipt_ids(state) == ["cm-a"]
        for item in _client_serializations(new):
            _assert_private(item)

        result = await new.recovery.handle_action(
            "continue", {"chat_id": CHAT_ID, "recovery_id": state["recovery_id"]}
        )
        _assert_private(result)
        await new.settle()
        await new.recovery.turn_completed(SESSION_KEY)
        assert await _open_receipts(new) == []
        for item in _client_serializations(new):
            _assert_private(item)
    finally:
        await new.stop()
        await _reap(old)


@pytest.mark.asyncio
async def test_dismiss_result_and_snapshots_after_a_finished_turn_stay_private(
    tmp_path: Path,
) -> None:
    old = await _kill_with_a_open(tmp_path)
    new = _Process(tmp_path, _Model([]), _Connector())
    try:
        await new.start_up()
        await new.settle()
        state = new.recovery_state()
        assert state is not None
        result = await new.recovery.handle_action(
            "dismiss", {"chat_id": CHAT_ID, "recovery_id": state["recovery_id"]}
        )
        _assert_private(result)
        assert result["status"] == "recovered"
    finally:
        await new.stop()
        await _reap(old)

    fresh = tmp_path / "fresh"
    process = _Process(fresh, _Model([LLMResponse(content="Answer A.", finish_reason="stop")]), _Connector())
    process.start_loop()
    try:
        assert await process.send("question A", "cm-a") == "accepted"
        await process.settle()
        # The runtime keeps the finished receipt in session metadata.
        assert process.sessions.get_or_create(SESSION_KEY).metadata[FINISHED_RECEIPTS_KEY] == [
            {"chat_id": CHAT_ID, "client_message_id": "cm-a"}
        ]
        for item in _client_serializations(process):
            _assert_private(item)
    finally:
        await process.stop()


# -- only start-up redeliveries are checked -----------------------------------


@pytest.mark.asyncio
async def test_sustained_goal_continuation_runs_its_next_slice(tmp_path: Path) -> None:
    """The first slice hits the iteration limit and queues a continuation that
    carries the same message identity; the continuation is not a redelivery,
    so its slice runs and delivers the turn's answer."""
    connector = _Connector()
    connector.hang = False
    sessions = SessionManager(tmp_path)
    session = sessions.get_or_create(SESSION_KEY)
    session.metadata[GOAL_STATE_KEY] = {"status": "active", "objective": "send ana the photos"}
    sessions.save(session)

    model = _Model([])
    process = _Process(tmp_path, model, connector)
    model.steps = [
        _tool_step("call-1", process.tool),
        LLMResponse(
            content="",
            finish_reason="tool_calls",
            tool_calls=[
                ToolCallRequest(id="call-2", name="update_goal", arguments={"action": "complete"})
            ],
        ),
    ]
    process.loop.max_iterations = 1
    process.start_loop()
    try:
        assert await process.send("send ana the photos", "cm-a") == "accepted"
        await process.settle()
        outbound = []
        while not process.bus.outbound.empty():
            outbound.append(process.bus.outbound.get_nowait())

        # Slice 1 sent the photos and hit its limit; slice 2 (the
        # continuation) completed the goal and answered.
        assert len(model.requests) == 2
        assert "Continue the active sustained goal" in json.dumps(model.requests[1])
        process.sessions.invalidate(SESSION_KEY)
        metadata = process.sessions.get_or_create(SESSION_KEY).metadata
        assert metadata[GOAL_STATE_KEY]["status"] == "completed"
        final = _text(process.session_rows()[-1])
        assert final.startswith("This run reached its limit")
        assert any(getattr(m, "content", None) == final for m in outbound)
        assert await _open_receipts(process) == []
    finally:
        await process.stop()


@pytest.mark.asyncio
async def test_live_message_is_never_dropped_while_the_session_holds_its_identity(
    tmp_path: Path,
) -> None:
    """Open (a waiting recovery holds cm-a) and terminal (the finished list
    holds cm-b): a live message with either identity, and one whose client
    claims to be a start-up redelivery, is processed as input."""
    old = await _kill_with_a_open(tmp_path)
    model = _Model([LLMResponse(content=f"Answer {i}.", finish_reason="stop") for i in range(4)])
    new = _Process(tmp_path, model, _Connector())
    try:
        await new.start_up()
        await new.settle()
        state = new.recovery_state()
        assert state is not None and state["status"] == "awaiting_user"
        assert model.requests == []

        # Open holder, marker absent: the live message supersedes and runs.
        await new.bus.publish_inbound(InboundMessage(
            channel="websocket", sender_id="owner", chat_id=CHAT_ID,
            content="question A again", metadata={"webui": True, "client_message_id": "cm-a"},
        ))
        await new.settle()
        assert len(model.requests) == 1
        state = new.recovery_state()
        assert state is not None and state["reason"] == "superseded"

        assert await new.send("question B", "cm-b") == "accepted"
        await new.settle()
        assert len(model.requests) == 2
        metadata = new.sessions.get_or_create(SESSION_KEY).metadata
        assert {"chat_id": CHAT_ID, "client_message_id": "cm-b"} in metadata[FINISHED_RECEIPTS_KEY]

        # Terminal holder, marker absent.
        await new.bus.publish_inbound(InboundMessage(
            channel="websocket", sender_id="owner", chat_id=CHAT_ID,
            content="question B again", metadata={"webui": True, "client_message_id": "cm-b"},
        ))
        await new.settle()
        assert len(model.requests) == 3

        # A client-supplied marker is stripped at channel ingress.
        await new.channel._handle_message(  # pyright: ignore[reportPrivateUsage]
            sender_id="owner",
            chat_id=CHAT_ID,
            content="question B once more",
            metadata={"webui": True, "client_message_id": "cm-b", INBOX_REDELIVERY_META: True},
        )
        await new.settle()
        assert len(model.requests) == 4
        assert model.user_texts()[-1][-1] == "question B once more"
    finally:
        await new.stop()
        await _reap(old)


@pytest.mark.asyncio
async def test_failed_turn_redelivery_is_processed_as_input_unchanged(tmp_path: Path) -> None:
    """Unchanged behaviour: a turn that ended with an error is not finished,
    so its receipt stays open and the restart processes it as input."""
    old = _Process(tmp_path, _Model([]), _Connector())

    async def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("provider exploded")

    old.loop._run_agent_loop = boom  # type: ignore[method-assign]  # pyright: ignore[reportPrivateUsage]
    old.start_loop()
    assert await old.send("question A", "cm-a") == "accepted"
    await old.settle()
    assert old.user_rows() == ["question A"]
    assert await _open_receipts(old) == ["cm-a"]

    model = _Model([LLMResponse(content="Answer A.", finish_reason="stop")])
    new = _Process(tmp_path, model, _Connector())
    try:
        await new.start_up()
        await new.settle()
        assert model.user_texts() == [["question A", "question A"]]
        assert await _open_receipts(new) == []
    finally:
        await new.stop()
        await _reap(old)


# -- durability ordering ------------------------------------------------------


@pytest.mark.asyncio
async def test_terminal_drop_closes_the_receipt_only_after_the_session_save(
    tmp_path: Path,
) -> None:
    old = _Process(tmp_path, _Model([LLMResponse(content="Answer A.", finish_reason="stop")]), _Connector())
    old.start_loop()
    assert await old.send("question A", "cm-a") == "accepted"
    await old.settle()
    await old.stop()
    _reopen_receipt(tmp_path, "cm-a")

    model = _Model([])
    new = _Process(tmp_path, model, _Connector())
    entered = threading.Event()
    release = threading.Event()
    real_save = new.sessions.save

    def blocked_save(session: Any, *, fsync: bool = False) -> None:
        entered.set()
        assert release.wait(10)
        real_save(session, fsync=fsync)

    new.sessions.save = blocked_save  # type: ignore[method-assign]
    try:
        await new.start_up()
        await _wait_for(entered.is_set, "the durable save before the close")
        await asyncio.sleep(0.2)
        assert await _open_receipts(new) == ["cm-a"]
        release.set()
        await _wait_for_receipts(new, [])
        assert model.requests == []
    finally:
        release.set()
        await new.stop()


@pytest.mark.asyncio
async def test_normal_completion_closes_the_receipt_after_an_fsynced_save(
    tmp_path: Path,
) -> None:
    process = _Process(
        tmp_path,
        _Model([
            LLMResponse(content="Answer A.", finish_reason="stop"),
            LLMResponse(content="Answer B.", finish_reason="stop"),
        ]),
        _Connector(),
    )
    saves: list[tuple[bool, list[str]]] = []
    real_save = process.sessions.save
    fail = False

    def recording_save(session: Any, *, fsync: bool = False) -> None:
        with sqlite3.connect(tmp_path / "chat" / "inbox.sqlite3") as connection:
            open_ids = [
                row[0]
                for row in connection.execute(
                    "SELECT client_message_id FROM chat_inbox WHERE state != 'processed'"
                )
            ]
        saves.append((fsync, open_ids))
        if fail and fsync:
            raise OSError("disk full")
        real_save(session, fsync=fsync)

    process.sessions.save = recording_save  # type: ignore[method-assign]
    process.start_loop()
    try:
        assert await process.send("question A", "cm-a") == "accepted"
        await process.settle()
        # The completing save is fsynced and runs while the receipt is open.
        assert (True, ["cm-a"]) in saves
        assert await _open_receipts(process) == []

        fail = True
        assert await process.send("question B", "cm-b") == "accepted"
        await process.settle()
        assert await _open_receipts(process) == ["cm-b"]
    finally:
        await process.stop()


# -- bounded finished list ----------------------------------------------------


@pytest.mark.asyncio
async def test_finished_list_is_bounded_and_an_identity_past_it_is_a_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Accepted failure mode: a redelivery of an identity that fell off the
    bounded finished list is processed as input again (a duplicate answer,
    never a lost message)."""
    from nanobot.session import recovery as recovery_module

    limit = getattr(recovery_module, "FINISHED_RECEIPTS_LIMIT", None)
    assert limit == 64
    metadata: dict[str, Any] = {}
    for index in range(limit + 1):
        recovery_module.remember_finished_receipts(
            metadata, [{"chat_id": CHAT_ID, "client_message_id": f"cm-{index}"}]
        )
    finished = [r["client_message_id"] for r in metadata[FINISHED_RECEIPTS_KEY]]
    assert len(finished) == limit
    assert finished[0] == "cm-1" and finished[-1] == f"cm-{limit}"

    monkeypatch.setattr(recovery_module, "FINISHED_RECEIPTS_LIMIT", 2)
    old = _Process(
        tmp_path,
        _Model([LLMResponse(content=f"Answer {i}.", finish_reason="stop") for i in range(3)]),
        _Connector(),
    )
    old.start_loop()
    for index in range(3):
        assert await old.send(f"question {index}", f"cm-{index}") == "accepted"
        await old.settle()
    await old.stop()
    old.sessions.invalidate(SESSION_KEY)
    assert [
        r["client_message_id"]
        for r in old.sessions.get_or_create(SESSION_KEY).metadata[FINISHED_RECEIPTS_KEY]
    ] == ["cm-1", "cm-2"]
    _reopen_receipt(tmp_path, "cm-0")
    _reopen_receipt(tmp_path, "cm-2")

    model = _Model([LLMResponse(content="Answer 0 again.", finish_reason="stop")])
    new = _Process(tmp_path, model, _Connector())
    try:
        await new.start_up()
        await new.settle()
        assert [texts[-1] for texts in model.user_texts()] == ["question 0"]
        await _wait_for_receipts(new, [])
    finally:
        await new.stop()


# -- cache eviction while waiting at the gate ---------------------------------


@pytest.mark.asyncio
async def test_journal_replay_waiting_at_the_gate_survives_cache_eviction(
    tmp_path: Path,
) -> None:
    keys = [f"websocket:chat-{index}" for index in range(4)]
    for index, key in enumerate(keys):
        _journal(SessionManager(tmp_path), key, f"chat-{index}", f"question {index}", f"cm-{index}")

    model = _Model([LLMResponse(content=f"Answer {i}.", finish_reason="stop") for i in range(4)])
    new = _Process(tmp_path, model, _Connector())
    new.sessions._max_cached_sessions = 1  # pyright: ignore[reportPrivateUsage]
    gate = asyncio.Semaphore(0)
    new.loop._concurrency_gate = gate  # pyright: ignore[reportPrivateUsage]
    try:
        await new.recovery.scan()
        new.start_loop()
        await _wait_for(
            lambda: new.bus.inbound.qsize() == 0
            and len(new.loop._pending_queues) == 4,  # pyright: ignore[reportPrivateUsage]
            "every replay to wait at the gate",
        )
        await asyncio.sleep(0.1)
        gc.collect()
        gate.release()
        await new.settle()

        assert sorted(texts[-1] for texts in model.user_texts()) == [
            f"question {index}" for index in range(4)
        ]
        for key in keys:
            new.sessions.invalidate(key)
            assert PENDING_FOLLOWUPS_KEY not in new.sessions.get_or_create(key).metadata
    finally:
        await new.stop()


# -- chat deletion -------------------------------------------------------------


@pytest.mark.asyncio
async def test_deleting_a_chat_with_a_parked_recovery_does_not_resurrect_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nanobot.channels.websocket.tests.test_websocket_http_routes import _webui_mutate

    monkeypatch.setattr("nanobot.config.paths.get_data_dir", lambda: tmp_path / "data")
    old = await _kill_with_a_open(tmp_path)
    parked = _Process(tmp_path, _Model([]), _Connector())
    try:
        await parked.start_up()
        await parked.settle()
        state = parked.recovery_state()
        assert state is not None and state["status"] == "awaiting_user"
        assert await _open_receipts(parked) == ["cm-a"]

        response = await _webui_mutate(parked.channel, "session.delete", {"key": SESSION_KEY})
        assert response.status_code == 200, response.text
        assert response.json()["deleted"] is True
        assert await _open_receipts(parked) == []
    finally:
        await parked.stop()
        await _reap(old)

    model = _Model([LLMResponse(content="resurrected", finish_reason="stop")])
    new = _Process(tmp_path, model, _Connector())
    try:
        await new.recovery.scan()
        await new.channel._recover_chat_inbox()  # pyright: ignore[reportPrivateUsage]
        assert new.bus.inbound.qsize() == 0
        new.start_loop()
        await new.settle()
        assert model.requests == []
        assert new.sessions.read_session_metadata(SESSION_KEY) is None
    finally:
        await new.stop()


# -- failed outcomes are never terminal ---------------------------------------


@pytest.mark.asyncio
async def test_failed_continue_keeps_the_recovery_offered_and_its_receipt_open(
    tmp_path: Path,
) -> None:
    old, connector = await _kill_during_connector_write(tmp_path)
    original_key = connector.keys[0]
    connector.hang = False
    processes = [old]
    try:
        model = _Model([RuntimeError("provider down")])
        first = _Process(tmp_path, model, connector, turn_coordinator=True)
        processes.append(first)
        await first.start_up()
        await first.settle()
        state = first.recovery_state()
        assert state is not None and state["status"] == "awaiting_user"
        recovery_id = state["recovery_id"]

        await first.recovery.handle_action(
            "continue", {"chat_id": CHAT_ID, "recovery_id": recovery_id}
        )
        await first.settle()
        await first.bus.drain()
        assert len(model.requests) == 1
        # The failed continuation leaves the recovery waiting, durably, with
        # its receipt.
        state = first.recovery_state()
        assert state is not None
        assert (state["status"], state["recovery_id"]) == ("awaiting_user", recovery_id)
        assert _receipt_ids(state) == ["cm-a"]
        assert await _open_receipts(first) == ["cm-a"]
        assert connector.keys == [original_key]
        await first.stop()

        model = _Model([
            _tool_step("call-send-2", first.tool),
            LLMResponse(content="Sent.", finish_reason="stop"),
        ])
        second = _Process(tmp_path, model, connector, turn_coordinator=True)
        processes.append(second)
        await second.start_up()
        await second.settle()
        # Still offered after a restart; nothing ran by itself.
        assert model.requests == []
        state = second.recovery_state()
        assert state is not None
        assert (state["status"], state["recovery_id"]) == ("awaiting_user", recovery_id)
        assert await _open_receipts(second) == ["cm-a"]

        await second.recovery.handle_action(
            "continue", {"chat_id": CHAT_ID, "recovery_id": recovery_id}
        )
        await second.settle()
        await second.bus.drain()
        assert len(model.requests) == 2
        state = second.recovery_state()
        assert state is not None
        assert (state["status"], state["reason"]) == ("recovered", "continued")
        assert await _open_receipts(second) == []
        assert connector.keys == [original_key, original_key]
        assert connector.effects == {original_key: 1}
    finally:
        for process in reversed(processes):
            await _reap(process)


@pytest.mark.asyncio
async def test_turn_that_failed_without_raising_is_not_finished(tmp_path: Path) -> None:
    """A provider error ends the turn with ``stop_reason="error"``. Its
    receipt is closed as on ziggy-main; if that close is lost, the restart
    processes the redelivery as input (today's behaviour)."""
    old = _Process(
        tmp_path, _Model([LLMResponse(content="", finish_reason="error")]), _Connector()
    )
    old.start_loop()
    assert await old.send("question A", "cm-a") == "accepted"
    await old.settle()
    assert await _open_receipts(old) == []
    await old.stop()
    old.sessions.invalidate(SESSION_KEY)
    metadata = old.sessions.get_or_create(SESSION_KEY).metadata
    assert {"chat_id": CHAT_ID, "client_message_id": "cm-a"} not in (
        metadata.get(FINISHED_RECEIPTS_KEY) or []
    )
    _reopen_receipt(tmp_path, "cm-a")

    model = _Model([LLMResponse(content="Answer A.", finish_reason="stop")])
    new = _Process(tmp_path, model, _Connector())
    try:
        await new.start_up()
        await new.settle()
        assert [texts[-1] for texts in model.user_texts()] == ["question A"]
        assert await _open_receipts(new) == []
    finally:
        await new.stop()


def _failing_fsync_save(process: _Process) -> None:
    real_save = process.sessions.save

    def save(session: Any, *, fsync: bool = False) -> None:
        if fsync:
            raise OSError("fsync failed")
        real_save(session, fsync=fsync)

    process.sessions.save = save  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_failed_completing_save_still_delivers_the_answer_and_restart_restores_it(
    tmp_path: Path,
) -> None:
    """Expected after a restart: the completing save never landed, but the
    turn's final-response checkpoint did, so recovery restores the answer
    (``answer_restored``) and only then closes the receipt. No re-run, and
    nothing lost."""
    old = _Process(tmp_path, _Model([LLMResponse(content="Answer A.", finish_reason="stop")]), _Connector())
    _failing_fsync_save(old)
    old.start_loop()
    assert await old.send("question A", "cm-a") == "accepted"
    await old.settle()
    texts = old.outbound_texts()
    assert "Answer A." in texts
    assert "Sorry, I encountered an error." not in texts
    assert await _open_receipts(old) == ["cm-a"]
    await old.stop()
    stored = old.sessions.read_session_file(SESSION_KEY) or {}
    assert FINISHED_RECEIPTS_KEY not in json.dumps(stored.get("metadata") or {})

    model = _Model([])
    new = _Process(tmp_path, model, _Connector())
    try:
        await new.start_up()
        await new.settle()
        assert model.requests == []
        state = new.recovery_state()
        assert state is not None
        assert (state["status"], state["reason"]) == ("recovered", "answer_restored")
        assert [_text(m) for m in new.session_rows()] == ["question A", "Answer A."]
        await _wait_for_receipts(new, [])
    finally:
        await new.stop()


@pytest.mark.asyncio
async def test_failed_completing_save_committed_by_a_later_save_is_not_rerun(
    tmp_path: Path,
) -> None:
    """A later save of the cached session carries the turn's rows and its
    finished entry together, so the restart drops the redelivery."""
    old = _Process(tmp_path, _Model([LLMResponse(content="Answer A.", finish_reason="stop")]), _Connector())
    _failing_fsync_save(old)
    old.start_loop()
    assert await old.send("question A", "cm-a") == "accepted"
    await old.settle()
    assert "Answer A." in old.outbound_texts()
    assert await _open_receipts(old) == ["cm-a"]
    await old.stop()
    cached = old.sessions.get_cached(SESSION_KEY)
    assert cached is not None
    SessionManager.save(old.sessions, cached)
    stored = old.sessions.read_session_file(SESSION_KEY) or {}
    assert [_text(m) for m in stored["messages"]] == ["question A", "Answer A."]
    assert stored["metadata"][FINISHED_RECEIPTS_KEY] == [
        {"chat_id": CHAT_ID, "client_message_id": "cm-a"}
    ]

    model = _Model([])
    new = _Process(tmp_path, model, _Connector())
    try:
        await new.start_up()
        await new.settle()
        assert model.requests == []
        await _wait_for_receipts(new, [])
    finally:
        await new.stop()


# -- a start-up redelivery that meets the turn already running it -------------


async def _accept_unpublished(workspace: Path, content: str, client_message_id: str) -> None:
    """A message the previous process accepted and enqueued (receipt open)."""
    inbox = ChatInboxStore(workspace)
    message = InboundMessage(
        channel="websocket",
        sender_id="owner",
        chat_id=CHAT_ID,
        content=content,
        metadata={"webui": True, "client_message_id": client_message_id},
    )
    disposition, _ = await inbox.accept(message, client_message_id)
    assert disposition == "inserted"
    assert await inbox.claim_for_enqueue(CHAT_ID, client_message_id)


@pytest.mark.asyncio
async def test_sweep_copy_of_a_replayed_follow_up_already_running_is_dropped(
    tmp_path: Path,
) -> None:
    """The recovery scan replays journaled B and the agent loop starts it
    (its row persisted, its journal entry acknowledged, its receipt in the
    pending-turn record) before the channel's inbox sweep republishes B.
    The running turn owns B: the swept copy is dropped, B runs once and its
    receipt closes when that turn ends."""
    _journal(SessionManager(tmp_path), SESSION_KEY, CHAT_ID, "question B", "cm-b")
    await _accept_unpublished(tmp_path, "question B", "cm-b")

    gate = asyncio.Event()
    model = _Model([(gate, LLMResponse(content="Answer B.", finish_reason="stop"))])
    new = _Process(tmp_path, model, _Connector())
    try:
        await new.recovery.scan()
        new.start_loop()
        await asyncio.wait_for(model.holding.wait(), timeout=10)
        metadata = new.sessions.get_or_create(SESSION_KEY).metadata
        assert PENDING_FOLLOWUPS_KEY not in metadata
        assert metadata["pending_user_turn_sources"] == [
            {"chat_id": CHAT_ID, "client_message_id": "cm-b"}
        ]

        await new.channel._recover_chat_inbox()  # pyright: ignore[reportPrivateUsage]
        await _wait_for(lambda: new.bus.inbound.qsize() == 0, "the sweep copy to be read")
        await asyncio.sleep(0.2)
        queue = new.loop._pending_queues.get(SESSION_KEY)  # pyright: ignore[reportPrivateUsage]
        assert queue is None or queue.qsize() == 0
        assert PENDING_FOLLOWUPS_KEY not in new.sessions.get_or_create(SESSION_KEY).metadata

        gate.set()
        await new.settle()
        assert model.user_texts() == [["question B"]]
        assert new.user_rows() == ["question B"]
        assert await _open_receipts(new) == []
    finally:
        gate.set()
        await new.stop()


@pytest.mark.asyncio
async def test_receipts_stay_private_while_a_turn_is_in_flight(tmp_path: Path) -> None:
    old = await _kill_with_a_open(tmp_path)
    try:
        session = old.sessions.get_cached(SESSION_KEY)
        assert session is not None
        # The runtime keeps the receipt in the pending-turn record meanwhile.
        assert session.metadata["pending_user_turn_sources"] == [
            {"chat_id": CHAT_ID, "client_message_id": "cm-a"}
        ]
        stored = old.sessions.read_session_file(SESSION_KEY)
        assert stored is not None
        assert "pending_user_turn_sources" in stored["metadata"]
        for item in (
            snapshot_from_session(session).metadata,
            snapshot_from_session(session, include_runtime_context=True).metadata,
            snapshot_from_payload(stored).metadata,
            snapshot_from_payload(stored, include_runtime_context=True).metadata,
            list_webui_sessions(old.sessions),
        ):
            _assert_private(item)
    finally:
        await _reap(old)


# -- MIT-1827 step 3: admission sits after the held-redelivery drop -------------

TURN_AUTHORITY_KEY = "turn_authority"
REFUSED_SKILL_AUTHORITY = {
    "v": 1,
    "skill": "removed-skill",
    "tools": None,
    "read_only": False,
    "origin_task_id": None,
}


def _bind_to_a_removed_skill(process: _Process) -> None:
    """A session whose stored authority names a skill that no longer exists."""
    session = process.sessions.get_or_create(SESSION_KEY)
    session.metadata[TURN_AUTHORITY_KEY] = dict(REFUSED_SKILL_AUTHORITY)
    process.sessions.save(session, fsync=True)


def _stored_authority(process: _Process) -> Any:
    record = process.sessions.read_session_metadata(SESSION_KEY)
    assert record is not None
    return record["metadata"].get(TURN_AUTHORITY_KEY)


@pytest.mark.asyncio
async def test_a_refused_turn_is_delivered_then_its_receipt_closes(tmp_path: Path) -> None:
    model = _Model([])
    process = _Process(tmp_path, model, _Connector())
    _bind_to_a_removed_skill(process)
    rows_before = process.session_rows()
    process.start_loop()
    try:
        assert await process.send("check fares", "cm-a") == "accepted"
        await process.settle()
        assert model.requests == []
        assert [t for t in process.outbound_texts() if "could not be confirmed" in t]
        # Kept as a command reply is: nothing the model reads is added.
        assert [r for r in process.session_rows() if not r.get("_command")] == rows_before
        assert _recorded_refusals(tmp_path) == ["check fares"]
        assert await _open_receipts(process) == []
    finally:
        await process.stop()


@pytest.mark.asyncio
async def test_a_crash_between_refusal_and_receipt_close_is_not_refused_again(
    tmp_path: Path,
) -> None:
    """The refusal's save recorded the receipt finished, as an answered turn's does."""
    first = _Process(tmp_path, _Model([]), _Connector())
    _bind_to_a_removed_skill(first)
    first.start_loop()
    assert await first.send("check fares", "cm-a") == "accepted"
    await first.settle()
    assert [t for t in first.outbound_texts() if "could not be confirmed" in t]
    rows_before = first.session_rows()
    await first.stop()
    # The process died after delivering the refusal, before the close landed.
    _reopen_receipt(tmp_path, "cm-a")

    model = _Model([])
    restarted = _Process(tmp_path, model, _Connector())
    try:
        await restarted.start_up()
        await restarted.settle()
        assert model.requests == []
        assert _refusals(restarted.outbound_texts()) == []
        assert restarted.session_rows() == rows_before
        assert _recorded_refusals(tmp_path) == ["check fares"]
        assert _stored_authority(restarted) == REFUSED_SKILL_AUTHORITY
        assert await _open_receipts(restarted) == []
    finally:
        await restarted.stop()

    # A third start finds nothing to redeliver.
    again = _Process(tmp_path, _Model([]), _Connector())
    try:
        await again.start_up()
        await again.settle()
        assert again.outbound_texts() == []
    finally:
        await again.stop()


@pytest.mark.asyncio
async def test_a_held_redelivery_is_dropped_before_admission(tmp_path: Path) -> None:
    """A redelivery the session already finished never mints, changes or refuses."""
    process = _Process(tmp_path, _Model([]), _Connector())
    _bind_to_a_removed_skill(process)
    session = process.sessions.get_or_create(SESSION_KEY)
    session.metadata[FINISHED_RECEIPTS_KEY] = [{"chat_id": CHAT_ID, "client_message_id": "cm-a"}]
    process.sessions.save(session, fsync=True)
    message = InboundMessage(
        channel="websocket",
        sender_id="owner",
        chat_id=CHAT_ID,
        content="check fares",
        metadata={
            "webui": True,
            "client_message_id": "cm-a",
            INBOX_REDELIVERY_META: True,
            "turn_grant": {"skill": "other-skill"},
        },
    )
    process.start_loop()
    try:
        await process.bus.publish_inbound(message)
        await process.settle()
        assert process.outbound_texts() == []
        assert _stored_authority(process) == REFUSED_SKILL_AUTHORITY
    finally:
        await process.stop()


@pytest.mark.asyncio
async def test_the_stored_authority_stays_private(tmp_path: Path) -> None:
    process = _Process(tmp_path, _Model([]), _Connector())
    _bind_to_a_removed_skill(process)
    session = process.sessions.get_or_create(SESSION_KEY)
    stored = process.sessions.read_session_file(SESSION_KEY)
    assert stored is not None
    assert TURN_AUTHORITY_KEY in stored["metadata"]
    for item in (
        snapshot_from_session(session).metadata,
        snapshot_from_session(session, include_runtime_context=True).metadata,
        snapshot_from_payload(stored).metadata,
        snapshot_from_payload(stored, include_runtime_context=True).metadata,
        list_webui_sessions(process.sessions),
    ):
        text = json.dumps(item, default=str)
        assert TURN_AUTHORITY_KEY not in text and "removed-skill" not in text, text


@pytest.mark.asyncio
async def test_a_refused_journaled_follow_up_is_acknowledged_and_not_replayed(
    tmp_path: Path,
) -> None:
    """A journaled follow-up refused after a restart leaves the journal."""
    seed = _Process(tmp_path, _Model([]), _Connector())
    _bind_to_a_removed_skill(seed)
    _journal(seed.sessions, SESSION_KEY, CHAT_ID, "question B", "cm-b")
    rows_before = seed.session_rows()

    model = _Model([])
    first = _Process(tmp_path, model, _Connector())
    try:
        await first.start_up()
        await first.settle()
        assert model.requests == []
        assert len([t for t in first.outbound_texts() if "could not be confirmed" in t]) == 1
        assert [r for r in first.session_rows() if not r.get("_command")] == rows_before
        assert _recorded_refusals(tmp_path) == ["question B"]
    finally:
        await first.stop()
    record = SessionManager(tmp_path).read_session_metadata(SESSION_KEY)
    assert record is not None and PENDING_FOLLOWUPS_KEY not in record["metadata"]

    second = _Process(tmp_path, _Model([]), _Connector())
    try:
        await second.start_up()
        await second.settle()
        assert second.outbound_texts() == []
    finally:
        await second.stop()


# -- MIT-1827 step 5 review: a refusal survives a crash after its input is released --
#
# "Crash" here means the old process's objects are dropped mid-flight and a new
# process starts over the same directories (see the module docstring): the
# refusal still on the in-memory outbound queue is never consumed, so it never
# reaches a client or the WebUI transcript. What the restarted process shows is
# read from the session file.

REFUSAL_MARK = "could not be confirmed"


def _session_file_rows(workspace: Path, key: str = SESSION_KEY) -> list[dict[str, Any]]:
    payload = SessionManager(workspace).read_session_file(key)
    return list(payload["messages"]) if payload else []


def _recorded_refusals(workspace: Path, key: str = SESSION_KEY) -> list[str]:
    """The inputs whose refusal the session file holds, in order."""
    rows = _session_file_rows(workspace, key)
    return [
        _text(rows[index - 1])
        for index, row in enumerate(rows)
        if index > 0
        and row.get("role") == "assistant"
        and REFUSAL_MARK in _text(row)
        and rows[index - 1].get("role") == "user"
    ]


def _model_history_texts(workspace: Path, key: str = SESSION_KEY) -> list[str]:
    """What a later model request would read from this session."""
    return [_text(m) for m in SessionManager(workspace).get_or_create(key).get_history()]


def _hang_on_the_refusal(process: _Process) -> asyncio.Event:
    """The process dies while the refusal is being put on the outbound queue."""
    reached = asyncio.Event()
    publish = process.bus.publish_outbound

    async def publish_outbound(msg: Any) -> None:
        if isinstance(msg.content, str) and REFUSAL_MARK in msg.content:
            reached.set()
            await asyncio.Event().wait()
        await publish(msg)

    process.bus.publish_outbound = publish_outbound  # type: ignore[method-assign]
    return reached


@pytest.mark.asyncio
async def test_a_crash_after_the_receipt_closed_still_shows_the_refusal(tmp_path: Path) -> None:
    first = _Process(tmp_path, _Model([]), _Connector())
    _bind_to_a_removed_skill(first)
    first.start_loop()
    assert await first.send("check fares", "cm-a") == "accepted"
    await first.settle()
    assert await _open_receipts(first) == []
    # Killed here: the refusal is still on the outbound queue.
    await first.stop()

    model = _Model([])
    restarted = _Process(tmp_path, model, _Connector())
    try:
        await restarted.start_up()
        await restarted.settle()
        assert model.requests == []
        assert _refusals(restarted.outbound_texts()) == []
        assert _recorded_refusals(tmp_path) == ["check fares"]
        history = _model_history_texts(tmp_path)
        assert not [t for t in history if REFUSAL_MARK in t or t == "check fares"]
    finally:
        await restarted.stop()


@pytest.mark.asyncio
async def test_a_crash_before_a_refused_follow_up_reaches_the_queue_keeps_it(
    tmp_path: Path,
) -> None:
    seed = _Process(tmp_path, _Model([]), _Connector())
    _bind_to_a_removed_skill(seed)
    _journal(seed.sessions, SESSION_KEY, CHAT_ID, "question B", "cm-b")

    first = _Process(tmp_path, _Model([]), _Connector())
    reached = _hang_on_the_refusal(first)
    await first.start_up()
    await asyncio.wait_for(reached.wait(), timeout=10)

    model = _Model([])
    restarted = _Process(tmp_path, model, _Connector())
    try:
        await restarted.start_up()
        await restarted.settle()
        assert model.requests == []
        # At least once: recorded before the journal entry went, or replayed.
        recorded = _recorded_refusals(tmp_path)
        replayed = _refusals(restarted.outbound_texts())
        assert recorded == ["question B"] and replayed == []
        record = SessionManager(tmp_path).read_session_metadata(SESSION_KEY)
        assert record is not None and PENDING_FOLLOWUPS_KEY not in record["metadata"]
    finally:
        await restarted.stop()
        await _reap(first)


@pytest.mark.asyncio
async def test_a_crash_after_refusing_a_message_without_a_receipt_still_shows_it(
    tmp_path: Path,
) -> None:
    first = _Process(tmp_path, _Model([]), _Connector())
    _bind_to_a_removed_skill(first)
    first.start_loop()
    await first.bus.publish_inbound(
        InboundMessage(
            channel="websocket",
            sender_id="owner",
            chat_id=CHAT_ID,
            content="check fares",
            metadata={"webui": True},
        )
    )
    await first.settle()
    await first.stop()

    restarted = _Process(tmp_path, _Model([]), _Connector())
    try:
        await restarted.start_up()
        await restarted.settle()
        assert _refusals(restarted.outbound_texts()) == []
        assert _recorded_refusals(tmp_path) == ["check fares"]
    finally:
        await restarted.stop()


@pytest.mark.asyncio
async def test_a_refused_cards_only_follow_up_leaves_the_journal(tmp_path: Path) -> None:
    """A WebSocket follow-up with only attachment cards has no text and no media.

    The WebUI inbound handler accepts one (``attachment_cards`` and
    ``display_content`` with empty ``content`` and no ``media`` pass its
    "missing content" check), so a refused one has no user row to store; its
    journal entry must still go with the refusal.
    """
    seed = _Process(tmp_path, _Model([]), _Connector())
    _bind_to_a_removed_skill(seed)
    session = seed.sessions.get_or_create(SESSION_KEY)
    session.metadata["webui"] = True
    assert record_pending_followup(
        session,
        InboundMessage(
            channel="websocket",
            sender_id="owner",
            chat_id=CHAT_ID,
            content="",
            metadata={
                "webui": True,
                "client_message_id": "cm-cards",
                "attachments": [{"name": "fake.pdf", "error": None}],
            },
        ),
    )
    seed.sessions.save(session)

    first = _Process(tmp_path, _Model([]), _Connector())
    try:
        await first.start_up()
        await first.settle()
        assert len(_refusals(first.outbound_texts())) == 1
    finally:
        await first.stop()
    record = SessionManager(tmp_path).read_session_metadata(SESSION_KEY)
    assert record is not None and PENDING_FOLLOWUPS_KEY not in record["metadata"]

    second = _Process(tmp_path, _Model([]), _Connector())
    try:
        await second.start_up()
        await second.settle()
        assert _refusals(second.outbound_texts()) == []
    finally:
        await second.stop()


# -- MIT-1827 step 4: the join barrier across a restart -----------------------

READ_ONLY_AUTHORITY = {
    "v": 1,
    "skill": None,
    "tools": None,
    "read_only": True,
    "origin_task_id": None,
}


def _internal_read_only_message(content: str) -> InboundMessage:
    """What the Work hub sends: the legacy ``read_only`` grant, on the bus directly."""
    return InboundMessage(
        channel="websocket",
        sender_id="work-hub",
        chat_id=CHAT_ID,
        content=content,
        metadata={"read_only": True},
        session_key_override=SESSION_KEY,
    )


async def _wait_until_queued(process: _Process) -> None:
    await _wait_for(
        lambda: (
            (queue := process.loop._pending_queues.get(SESSION_KEY)) is not None  # pyright: ignore[reportPrivateUsage]
            and queue.qsize() > 0
        ),
        "the message to wait behind the running turn",
    )


@pytest.mark.asyncio
async def test_a_scoped_message_held_by_the_barrier_is_still_scoped_after_a_restart(
    tmp_path: Path,
) -> None:
    """Held behind an unscoped turn (journaled), killed, replayed: still scoped."""
    gate = asyncio.Event()
    connector = _Connector()
    connector.hang = False
    first_model = _Model([HOLD, HOLD])
    old = _Process(tmp_path, first_model, connector)
    first_model.steps[0] = (gate, _tool_step("call-1", old.tool))
    old.start_loop()
    assert await old.send("question A", "cm-a") == "accepted"
    await asyncio.wait_for(first_model.holding.wait(), timeout=10)
    assert old.tool.name in first_model.offered[0]
    await old.bus.publish_inbound(_internal_read_only_message("question B"))
    await _wait_until_queued(old)
    gate.set()
    await _wait_for(lambda: len(first_model.requests) == 2, "A's second request")
    # The barrier held B: A's next request, unscoped, does not carry it.
    assert first_model.user_texts()[1] == ["question A"]
    old.sessions.invalidate(SESSION_KEY)
    journal = old.sessions.get_or_create(SESSION_KEY).metadata.get(PENDING_FOLLOWUPS_KEY)
    assert [(e["content"], e["metadata"].get("read_only")) for e in journal] == [
        ("question B", True)
    ]

    model = _Model([LLMResponse(content="Answer B.", finish_reason="stop")])
    new = _Process(tmp_path, model, _Connector())
    try:
        await new.start_up()
        await new.settle()
        assert [texts[-1] for texts in model.user_texts()] == ["question B"]
        assert old.tool.name not in model.offered[0]
        assert _stored_authority(new) == READ_ONLY_AUTHORITY
        assert PENDING_FOLLOWUPS_KEY not in new.sessions.get_or_create(SESSION_KEY).metadata
    finally:
        await new.stop()
        await _reap(old)


@pytest.mark.asyncio
async def test_a_joined_follow_up_replayed_after_a_restart_keeps_the_sessions_authority(
    tmp_path: Path,
) -> None:
    """Joined into a scoped turn, killed before that turn saved, replayed on its own."""
    gate = asyncio.Event()
    connector = _Connector()
    first_model = _Model([HOLD, HOLD])
    old = _Process(tmp_path, first_model, connector)
    first_model.steps[0] = (gate, _tool_step("call-1", old.tool))
    session = old.sessions.get_or_create(SESSION_KEY)
    session.metadata[TURN_AUTHORITY_KEY] = dict(READ_ONLY_AUTHORITY)
    old.sessions.save(session, fsync=True)
    old.start_loop()
    assert await old.send("question A", "cm-a") == "accepted"
    await asyncio.wait_for(first_model.holding.wait(), timeout=10)
    assert await old.send("question B", "cm-b") == "accepted"
    await _wait_until_queued(old)
    gate.set()
    await _wait_for(lambda: len(first_model.requests) == 2, "B to join A's next request")
    # B joined A (same authority): it is in A's second request, read-only.
    assert first_model.user_texts()[1][-1] == "question B"
    assert old.tool.name not in first_model.offered[1]
    assert connector.effects == {}

    model = _Model([LLMResponse(content="Answer B.", finish_reason="stop")])
    new = _Process(tmp_path, model, _Connector())
    try:
        await new.start_up()
        await new.settle()
        assert [texts[-1] for texts in model.user_texts()] == ["question B"]
        assert old.tool.name not in model.offered[0]
        assert _stored_authority(new) == READ_ONLY_AUTHORITY
    finally:
        await new.stop()
        await _reap(old)


# -- MIT-1827 step 5: turns that resume run under the stored value at resume time ----

#: A restriction that leaves the harness's write tool out.
NARROW_AUTHORITY = {
    "v": 1,
    "skill": None,
    "tools": ["read_file"],
    "read_only": False,
    "origin_task_id": None,
}


def _store_authority(workspace: Path, value: dict[str, Any]) -> None:
    """Another writer (an operator script, the CLI) changes the stored value on disk."""
    assert SessionManager(workspace).update_session_metadata(
        SESSION_KEY, {TURN_AUTHORITY_KEY: dict(value)}, fsync=True
    )


def _refusals(texts: list[str]) -> list[str]:
    return [t for t in texts if "could not be confirmed" in t]


def _write_removed_skill_back(workspace: Path, allowed: str = "read_file") -> None:
    folder = workspace / "skills" / "removed-skill"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "SKILL.md").write_text(
        "---\nname: removed-skill\ndescription: Fake skill.\n"
        f"allowed-tools: {allowed}\n---\n\nFake.\n",
        encoding="utf-8",
    )


async def _continue(process: _Process) -> str:
    state = process.recovery_state()
    assert state is not None and state["status"] == "awaiting_user", state
    await process.recovery.handle_action(
        "continue", {"chat_id": CHAT_ID, "recovery_id": state["recovery_id"]}
    )
    await process.settle()
    await process.bus.drain()
    return state["recovery_id"]


@pytest.mark.asyncio
async def test_a_continue_after_a_narrowing_runs_under_the_narrower_value(
    tmp_path: Path,
) -> None:
    old = await _kill_with_a_open(tmp_path)
    _store_authority(tmp_path, NARROW_AUTHORITY)
    model = _Model([LLMResponse(content="Answer A.", finish_reason="stop")])
    new = _Process(tmp_path, model, _Connector(), turn_coordinator=True)
    try:
        await new.start_up()
        await new.settle()
        assert model.requests == []
        await _continue(new)
        assert len(model.requests) == 1
        assert new.tool.name not in model.offered[0]
        assert model.offered[0] <= {"read_file"}
        assert _stored_authority(new) == NARROW_AUTHORITY
        state = new.recovery_state()
        assert state is not None and (state["status"], state["reason"]) == ("recovered", "continued")
    finally:
        await new.stop()
        await _reap(old)


@pytest.mark.asyncio
async def test_a_continue_after_a_narrowing_does_not_run_a_tool_the_model_still_calls(
    tmp_path: Path,
) -> None:
    """The model asks for the write tool the narrower value leaves out: it is denied."""
    old = await _kill_with_a_open(tmp_path)
    _store_authority(tmp_path, NARROW_AUTHORITY)
    connector = _Connector()
    connector.hang = False
    model = _Model([])
    new = _Process(tmp_path, model, connector, turn_coordinator=True)
    model.steps = [
        _tool_step("call-send", new.tool),
        LLMResponse(content="I could not send it.", finish_reason="stop"),
    ]
    try:
        await new.start_up()
        await new.settle()
        await _continue(new)
        assert len(model.requests) == 2
        assert new.tool.name not in model.offered[0]
        assert connector.keys == []  # never executed
        results = [m for m in model.requests[1] if m.get("role") == "tool"]
        assert [m.get("tool_call_id") for m in results] == ["call-send"]
        assert f"Tool '{new.tool.name}' is not available for this run" in _text(results[0])
    finally:
        await new.stop()
        await _reap(old)


@pytest.mark.asyncio
async def test_a_refused_continue_queues_one_refusal_and_the_recovery_stays_offered(
    tmp_path: Path,
) -> None:
    old = await _kill_with_a_open(tmp_path)
    _store_authority(tmp_path, REFUSED_SKILL_AUTHORITY)
    processes = [old]
    try:
        model = _Model([])
        first = _Process(tmp_path, model, _Connector(), turn_coordinator=True)
        processes.append(first)
        await first.start_up()
        await first.settle()
        recovery_id = await _continue(first)
        assert model.requests == []
        assert len(_refusals(first.outbound_texts())) == 1
        state = first.recovery_state()
        assert state is not None
        assert (state["status"], state["recovery_id"]) == ("awaiting_user", recovery_id)
        assert _receipt_ids(state) == ["cm-a"]
        assert await _open_receipts(first) == ["cm-a"]
        await first.stop()

        # A restart offers it again and refuses nothing by itself.
        second = _Process(tmp_path, model, _Connector(), turn_coordinator=True)
        processes.append(second)
        await second.start_up()
        await second.settle()
        await second.bus.drain()
        assert model.requests == []
        assert _refusals(second.outbound_texts()) == []
        state = second.recovery_state()
        assert state is not None
        assert (state["status"], state["recovery_id"]) == ("awaiting_user", recovery_id)

        # The user can act on it: Dismiss resolves it and closes the receipt.
        await second.recovery.handle_action(
            "dismiss", {"chat_id": CHAT_ID, "recovery_id": recovery_id}
        )
        state = second.recovery_state()
        assert state is not None and (state["status"], state["reason"]) == ("recovered", "dismissed")
        assert await _open_receipts(second) == []
        assert model.requests == []
    finally:
        for process in reversed(processes):
            await _reap(process)


def _ask_step(question: str) -> LLMResponse:
    return LLMResponse(
        content="",
        finish_reason="tool_calls",
        tool_calls=[
            ToolCallRequest(
                id="call-ask",
                name="ask_user",
                arguments={"question": question, "options": ["Fiction", "Essays"]},
            )
        ],
    )


def _ask_answers(request: list[dict[str, Any]]) -> list[str]:
    return [
        _text(m) for m in request if m.get("role") == "tool" and m.get("name") == "ask_user"
    ]


@pytest.mark.asyncio
async def test_a_refused_answer_keeps_the_question_and_a_later_answer_is_narrowed(
    tmp_path: Path,
) -> None:
    """A parked question outlives a refusal and a restart; the answer that is
    finally accepted runs under the stored value at that time."""
    model = _Model([_ask_step("Which fake list?")])
    first = _Process(tmp_path, model, _Connector(), turn_coordinator=True)
    first.start_loop()
    try:
        assert await first.send("pick a list", "cm-a") == "accepted"
        await first.settle()
        assert len(model.requests) == 1
        _store_authority(tmp_path, REFUSED_SKILL_AUTHORITY)
        history_before = _model_history_texts(tmp_path)

        assert await first.send("Essays", "cm-b") == "accepted"
        await first.settle()
        assert len(model.requests) == 1
        assert len(_refusals(first.outbound_texts())) == 1
        # Not stored as the answer, nor as anything the model reads.
        assert _model_history_texts(tmp_path) == history_before
        assert _recorded_refusals(tmp_path) == ["Essays"]
        assert await _open_receipts(first) == []
    finally:
        await first.stop()

    # The skill comes back with a narrower list; the question is still parked.
    _write_removed_skill_back(tmp_path)
    model = _Model([LLMResponse(content="Here is the fake fiction list.", finish_reason="stop")])
    second = _Process(tmp_path, model, _Connector(), turn_coordinator=True)
    try:
        await second.start_up()
        await second.settle()
        assert model.requests == []
        assert _refusals(second.outbound_texts()) == []
        assert await second.send("Fiction", "cm-c") == "accepted"
        await second.settle()
        assert len(model.requests) == 1
        assert _ask_answers(model.requests[0]) == ["Fiction"]
        assert not [m for m in model.requests[0] if "Essays" in _text(m) or REFUSAL_MARK in _text(m)]
        assert second.tool.name not in model.offered[0]
        assert model.offered[0] <= {"read_file"}
    finally:
        await second.stop()


# -- MIT-1827 step 5 review: a refused answer to a parked Work question ------------

WORK_CHAT = "99999999-8888-7777-6666-555555555555"
WORK_API_TOKEN = "fake-api-token"


class _WorkTransport:
    """The slice of ``WebSocketChannel`` the Work hub uses; frames are kept."""

    name = "websocket"
    runtime_model_name = "test-model"

    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []

    async def webui_send_event(self, connection: Any, event: str, **fields: Any) -> None:
        self.frames.append({"event": event, **fields})

    async def webui_send_raw(self, connection: Any, raw: str, *, label: str = "") -> None:
        self.frames.append(json.loads(raw))

    def webui_attach(self, connection: Any, chat_id: str) -> None:
        return None

    def store_work_attachments(self, media: list[Any]) -> tuple[list[str], str | None]:
        return [], None

    def room_turn_metadata(self, connection: Any, chat_id: str) -> dict[str, Any]:
        return {}


class _WorkConnection:
    remote_address = None


class _WorkClient:
    """Sends a Work message the way one of the two Work transports does."""

    def __init__(self, process: _Process, transport: str) -> None:
        from nanobot.channels.websocket.work_stream import WorkStreamHub
        from nanobot.webui.work_http import WorkRouter

        self.kind = transport
        self.wire = _WorkTransport()
        self.connection = _WorkConnection()
        self.hub = WorkStreamHub(
            transport=self.wire, store=process.loop.work_store, bus=process.bus
        )
        self.router = WorkRouter(
            hub=self.hub,
            check_api_token=lambda request: (
                request.headers.get("Authorization") == f"Bearer {WORK_API_TOKEN}"
            ),
        )

    async def send(self, task_id: str, content: str) -> bool:
        """Whether the transport accepted the message."""
        if self.kind == "websocket":
            before = len(self.wire.frames)
            await self.hub.handle_message(
                self.connection,
                "client-1",
                {"task_id": task_id, "content": content},
            )
            return not [f for f in self.wire.frames[before:] if f.get("event") == "error"]
        from nanobot.channels.websocket.transport import TransportRequest

        class _Headers(dict[str, str]):
            def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
                return super().get(key, default)

        path = f"/api/work/{task_id}/message"
        request = TransportRequest(
            method="POST",
            path=path,
            headers=_Headers({"Authorization": f"Bearer {WORK_API_TOKEN}"}),
            body=json.dumps({"content": content}).encode(),
            raw_path=path,
        )
        response = await self.router.message(request, task_id)
        return response is not None and response.status_code == 202


def _work_process(workspace: Path, model: _Model) -> _Process:
    return _Process(workspace, model, _Connector())


def _seed_skill_bound_work_task(process: _Process) -> dict[str, Any]:
    task = process.loop.work_store.create_task(chat_id=WORK_CHAT, content="pick a list")
    session = process.sessions.get_or_create(task["session_key"])
    session.metadata[TURN_AUTHORITY_KEY] = {
        "v": 1, "skill": SKILL_NAME, "tools": None, "read_only": False, "origin_task_id": None,
    }
    process.sessions.save(session, fsync=True)
    return task


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["websocket", "rest"])
async def test_a_refused_answer_leaves_the_work_task_waiting_on_its_question(
    tmp_path: Path, transport: str,
) -> None:
    from nanobot.session.ask_ledger import pending_ask_user_id

    _write_skill(tmp_path, "ask_user read_file")
    first = _work_process(tmp_path, _Model([_ask_step("Which fake list?")]))
    task = _seed_skill_bound_work_task(first)
    task_id, key = task["task_id"], task["session_key"]
    first.start_loop()
    try:
        await _WorkClient(first, "websocket").hub.publish_work_inbound(
            task, sender_id="client-1", content="pick a list"
        )
        await first.settle()
        parked = first.loop.work_store.get_task(task_id)
        assert parked is not None and parked["status"] == "waiting"
        assert "Which fake list?" in (parked["result_summary"] or "")
    finally:
        await first.stop()
    shutil.rmtree(tmp_path / "skills" / SKILL_NAME)  # the skill goes while the process is down

    model = _Model([LLMResponse(content="Here is the fake fiction list.", finish_reason="stop")])
    second = _work_process(tmp_path, model)
    client = _WorkClient(second, transport)
    try:
        await second.start_up()
        await second.settle()
        assert await client.send(task_id, "Essays")
        await second.settle()
        assert model.requests == []
        assert len(_refusals(second.outbound_texts())) == 1
        refused = second.loop.work_store.get_task(task_id)
        assert refused is not None
        assert refused["status"] == "waiting"
        assert refused["result_summary"] == parked["result_summary"]
        assert REFUSAL_MARK in (refused["error"] or "")
        # The status event a Work client applies carries the question as well.
        last_status = [
            e for e in second.loop.work_store.list_events(task_id) if e["type"] == "status.changed"
        ][-1]
        assert last_status["payload"]["status"] == "waiting"
        assert last_status["payload"]["result_summary"] == parked["result_summary"]
        assert REFUSAL_MARK in (last_status["payload"]["error"] or "")
        second.sessions.invalidate(key)
        assert pending_ask_user_id(second.sessions.get_or_create(key).get_history()) == "call-ask"

        # The skill comes back; the next answer is accepted and resumes the task.
        _write_skill(tmp_path, "ask_user read_file")
        assert await client.send(task_id, "Fiction")
        await second.settle()
        assert len(model.requests) == 1
        assert _ask_answers(model.requests[0]) == ["Fiction"]
        assert not [m for m in model.requests[0] if "Essays" in _text(m)]
        done = second.loop.work_store.get_task(task_id)
        assert done is not None and done["status"] == "succeeded"
    finally:
        await second.stop()


class _HangingRead(Tool):
    """A read-only tool that never returns, so a 'kill' lands inside it."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.calls = 0

    @property
    def name(self) -> str:
        return "fake_read"

    @property
    def description(self) -> str:
        return "Read something."

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}}

    @property
    def read_only(self) -> bool:
        return True

    async def execute(self, **kwargs: Any) -> str:
        self.calls += 1
        self.started.set()
        await asyncio.Event().wait()
        return "unreachable"


def _with_read(process: _Process) -> _HangingRead:
    read = _HangingRead()
    process.loop.tools.register(read)
    return read


def _read_step() -> LLMResponse:
    return LLMResponse(
        content="",
        finish_reason="tool_calls",
        tool_calls=[ToolCallRequest(id="call-read", name="fake_read", arguments={})],
    )


SKILL_NAME = "fare-watch"


def _write_skill(workspace: Path, allowed: str) -> None:
    folder = workspace / "skills" / SKILL_NAME
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {SKILL_NAME}\ndescription: Fake skill.\nallowed-tools: {allowed}\n---\n\nFake.\n",
        encoding="utf-8",
    )


async def _kill_inside_a_read(tmp_path: Path) -> _Process:
    """A skill-bound turn that only read, killed inside the read.

    Recovery may continue it by itself. The skill file is what changes while
    the process is down: an out-of-band write to the session record instead
    makes recovery distrust the in-flight checkpoint and wait for the user.
    """
    _write_skill(tmp_path, "fake_read read_file")
    old = _Process(tmp_path, _Model([_read_step()]), _Connector())
    session = old.sessions.get_or_create(SESSION_KEY)
    session.metadata[TURN_AUTHORITY_KEY] = {
        "v": 1, "skill": SKILL_NAME, "tools": None, "read_only": False, "origin_task_id": None,
    }
    old.sessions.save(session, fsync=True)
    read = _with_read(old)
    old.start_loop()
    assert await old.send("question A", "cm-a") == "accepted"
    await asyncio.wait_for(read.started.wait(), timeout=10)
    return old


@pytest.mark.asyncio
async def test_a_read_only_auto_continue_runs_under_the_narrower_value(tmp_path: Path) -> None:
    old = await _kill_inside_a_read(tmp_path)
    _write_skill(tmp_path, "fake_read")
    model = _Model([LLMResponse(content="Answer A.", finish_reason="stop")])
    new = _Process(tmp_path, model, _Connector(), turn_coordinator=True)
    _with_read(new)
    try:
        await new.start_up()
        await new.settle()
        await new.bus.drain()
        assert len(model.requests) == 1
        assert model.offered[0] == {"fake_read"}
        state = new.recovery_state()
        assert state is not None and state["status"] == "recovered"
        assert _stored_authority(new)["tools"] == ["fake_read"]
    finally:
        await new.stop()
        await _reap(old)


@pytest.mark.asyncio
async def test_a_refused_auto_continue_queues_one_refusal_and_waits_for_the_user(
    tmp_path: Path,
) -> None:
    old = await _kill_inside_a_read(tmp_path)
    shutil.rmtree(tmp_path / "skills" / SKILL_NAME)
    processes = [old]
    try:
        model = _Model([])
        first = _Process(tmp_path, model, _Connector(), turn_coordinator=True)
        _with_read(first)
        processes.append(first)
        await first.start_up()
        await first.settle()
        await first.bus.drain()
        assert model.requests == []
        assert len(_refusals(first.outbound_texts())) == 1
        state = first.recovery_state()
        assert state is not None and state["status"] == "awaiting_user"
        recovery_id = state["recovery_id"]
        assert _receipt_ids(state) == ["cm-a"]
        await first.stop()

        second = _Process(tmp_path, model, _Connector(), turn_coordinator=True)
        _with_read(second)
        processes.append(second)
        await second.start_up()
        await second.settle()
        await second.bus.drain()
        assert model.requests == []
        assert _refusals(second.outbound_texts()) == []
        state = second.recovery_state()
        assert state is not None
        assert (state["status"], state["recovery_id"]) == ("awaiting_user", recovery_id)
    finally:
        for process in reversed(processes):
            await _reap(process)


@pytest.mark.asyncio
async def test_a_crash_after_a_refused_continue_does_not_refuse_again_at_start(
    tmp_path: Path,
) -> None:
    """The refusal was delivered, then the process died before the recovery went
    back to ``awaiting_user``: the next start offers it, it does not re-run it."""
    old = await _kill_with_a_open(tmp_path)
    _store_authority(tmp_path, REFUSED_SKILL_AUTHORITY)
    processes = [old]
    try:
        model = _Model([])
        # No turn coordinator: the turn's end never reaches recovery, as if the
        # process died right after the refusal was delivered.
        first = _Process(tmp_path, model, _Connector())
        processes.append(first)
        await first.start_up()
        await first.settle()
        recovery_id = await _continue(first)
        assert len(_refusals(first.outbound_texts())) == 1
        state = first.recovery_state()
        assert state is not None and state["status"] == "resuming"
        await first.stop()

        second = _Process(tmp_path, model, _Connector(), turn_coordinator=True)
        processes.append(second)
        await second.start_up()
        await second.settle()
        await second.bus.drain()
        assert model.requests == []
        assert _refusals(second.outbound_texts()) == []
        state = second.recovery_state()
        assert state is not None
        assert (state["status"], state["recovery_id"]) == ("awaiting_user", recovery_id)
        assert await _open_receipts(second) == ["cm-a"]
    finally:
        for process in reversed(processes):
            await _reap(process)


@pytest.mark.asyncio
async def test_a_change_to_the_session_record_while_down_makes_recovery_wait_for_the_user(
    tmp_path: Path,
) -> None:
    """Another writer narrows the stored value while the process is down. The
    in-flight checkpoint no longer matches the record, so recovery runs
    nothing by itself; a Continue then runs under the narrower value."""
    old = await _kill_inside_a_read(tmp_path)
    _store_authority(
        tmp_path, {"v": 1, "skill": SKILL_NAME, "tools": ["read_file"], "read_only": False,
                   "origin_task_id": None},
    )
    model = _Model([LLMResponse(content="Answer A.", finish_reason="stop")])
    new = _Process(tmp_path, model, _Connector(), turn_coordinator=True)
    _with_read(new)
    try:
        await new.start_up()
        await new.settle()
        assert model.requests == []
        state = new.recovery_state()
        assert state is not None and state["status"] == "awaiting_user"
        await _continue(new)
        assert len(model.requests) == 1
        assert model.offered[0] == {"read_file"}
    finally:
        await new.stop()
        await _reap(old)
