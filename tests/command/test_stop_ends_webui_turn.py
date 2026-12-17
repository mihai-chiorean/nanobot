"""``/stop`` ends the running WebUI turn with one ``turn_end`` (outcome ``cancelled``).

Each test drives a WebUI turn through the real ``AgentLoop``, the WebUI turn
coordinator and the WebSocket channel, and asserts on the frames a subscribed
client receives and on the transcript a reload reads.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from nanobot.agent.loop import AgentLoop
from nanobot.agent.tools.base import Tool
from nanobot.bus.events import InboundMessage
from nanobot.bus.queue import MessageBus
from nanobot.channels.manager import ChannelManager
from nanobot.channels.websocket.chat_inbox import ChatInboxStore
from nanobot.channels.websocket.runtime import WebSocketChannel, WebSocketConfig
from nanobot.providers.base import GenerationSettings, LLMResponse, ToolCallRequest
from nanobot.session import turn_continuation
from nanobot.session import webui_turns as wth
from nanobot.session.manager import SessionManager
from nanobot.session.recovery import (
    PENDING_USER_TURN_KEY,
    RECOVERY_INBOUND_METADATA_KEY,
    RUNTIME_CHECKPOINT_KEY,
    RecoveryCoordinator,
)
from nanobot.session.webui_turns import WebuiTurnCoordinator, WebuiTurnRoutePolicy
from nanobot.webui.gateway_services import build_gateway_services
from nanobot.webui.metadata import (
    WEBSOCKET_TURN_OWNER_METADATA_KEY,
    WEBUI_SYSTEM_COMMAND_TURN_PREFIX,
    WEBUI_TURN_METADATA_KEY,
)
from nanobot.webui.transcript import build_webui_thread_response, read_transcript_lines

CHAT = "chat-stop"
KEY = f"websocket:{CHAT}"
TURN = "turn-running"


class _BlockingTool(Tool):
    """A tool that never returns, so the turn is parked mid tool call."""

    def __init__(self) -> None:
        self.started = asyncio.Event()

    @property
    def name(self) -> str:
        return "block_forever"

    @property
    def description(self) -> str:
        return "Blocks until cancelled."

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}}

    async def execute(self, **_: Any) -> str:
        self.started.set()
        await asyncio.Event().wait()
        return "unreachable"


@dataclass
class _Rig:
    loop: AgentLoop
    channel: WebSocketChannel
    socket: AsyncMock
    provider: MagicMock

    async def pump(self) -> None:
        """Deliver everything queued for the channel, as ChannelManager does."""
        while self.loop.bus.outbound_size:
            await ChannelManager._send_once(self.channel, await self.loop.bus.consume_outbound())

    def frames(self, event: str | None = None) -> list[dict[str, Any]]:
        sent = [json.loads(call.args[0]) for call in self.socket.send.await_args_list]
        return sent if event is None else [frame for frame in sent if frame["event"] == event]

    def accept(
        self,
        text: str,
        *,
        turn_id: str = TURN,
        client_message_id: str | None = None,
    ) -> InboundMessage:
        """Stand in for the WebSocket inbound path: register, journal, build."""
        metadata: dict[str, Any] = {
            "webui": True,
            "_wants_stream": True,
            WEBUI_TURN_METADATA_KEY: turn_id,
        }
        if client_message_id is not None:
            metadata["client_message_id"] = client_message_id
        owner = wth.register_queued_websocket_turn_if_idle(CHAT, turn_id)
        if owner is not None:
            metadata[WEBSOCKET_TURN_OWNER_METADATA_KEY] = owner
        self.channel._transcripts.append_user_message(CHAT, text, metadata=metadata)
        return InboundMessage(
            channel="websocket", sender_id="u", chat_id=CHAT, content=text, metadata=metadata,
        )

    async def stop(self, *, client_message_id: str | None = None) -> InboundMessage:
        metadata: dict[str, Any] = {"webui": True, WEBUI_TURN_METADATA_KEY: "turn-of-stop"}
        if client_message_id is not None:
            metadata["client_message_id"] = client_message_id
        message = InboundMessage(
            channel="websocket", sender_id="u", chat_id=CHAT, content="/stop", metadata=metadata,
        )
        await self.loop._dispatch_command_inline(
            message, KEY, "/stop", self.loop.commands.dispatch_priority,
        )
        await self.pump()
        return message

    def thread(self, **kwargs: Any) -> dict[str, Any]:
        body = build_webui_thread_response(
            KEY,
            active_turn_started_at=wth.websocket_turn_wall_started_at(CHAT),
            active_turn_id=wth.websocket_turn_id(CHAT),
            **kwargs,
        )
        assert body is not None
        return body


def _clear_turn_registry() -> None:
    wth._WEBSOCKET_ACTIVE_TURNS.clear()
    wth._WEBSOCKET_TURN_WALL_STARTED_AT.clear()
    wth._WEBSOCKET_TURN_IDS.clear()
    wth._WEBSOCKET_TURN_OWNERS.clear()


@pytest.fixture
async def rig(tmp_path) -> AsyncIterator[_Rig]:
    _clear_turn_registry()
    bus = MessageBus()
    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.generation = GenerationSettings(max_tokens=100)
    provider.can_resume_conversation_state.return_value = False
    provider.estimate_prompt_tokens.return_value = (100, "test")
    loop = AgentLoop(bus=bus, provider=provider, workspace=tmp_path, model="test-model")
    WebuiTurnCoordinator(
        bus=bus,
        sessions=loop.sessions,
        schedule_background=lambda coro: loop.schedule_background(coro),
    ).subscribe()
    loop.turn_delivery_factory.route_policy = WebuiTurnRoutePolicy(loop.sessions)
    config = {
        "enabled": True, "allowFrom": ["*"], "host": "127.0.0.1", "port": 0,
        "path": "/ws", "websocketRequiresToken": False,
    }
    gateway = build_gateway_services(
        config=WebSocketConfig.model_validate(config),
        bus=bus,
        session_manager=loop.sessions,
        static_dist_path=None,
        workspace_path=tmp_path,
        default_restrict_to_workspace=False,
        runtime_model_name=None,
        runtime_surface="browser",
        runtime_capabilities_overrides=None,
    )
    channel = WebSocketChannel(config, bus, gateway=gateway)
    socket = AsyncMock()
    channel._attach(socket, CHAT)
    try:
        yield _Rig(loop=loop, channel=channel, socket=socket, provider=provider)
    finally:
        await loop.aclose()
        _clear_turn_registry()


def _park_in_tool(rig: _Rig) -> _BlockingTool:
    tool = _BlockingTool()
    rig.loop.tools.register(tool)
    rig.provider.chat_stream_with_retry = AsyncMock(
        return_value=LLMResponse(
            content="",
            finish_reason="tool_calls",
            tool_calls=[ToolCallRequest(id="call-1", name=tool.name, arguments={})],
        )
    )
    return tool


def _park_in_model(rig: _Rig) -> asyncio.Event:
    """Park the turn in the model request, before the first token."""
    started = asyncio.Event()

    async def chat(**_: Any) -> LLMResponse:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    rig.provider.chat_stream_with_retry = chat
    return started


def _assert_one_cancelled_end(rig: _Rig, turn_id: str = TURN) -> dict[str, Any]:
    ends = rig.frames("turn_end")
    assert [(end.get("turn_id"), end.get("outcome")) for end in ends] == [(turn_id, "cancelled")]
    assert not any(key.startswith("failure_") for key in ends[0])
    return ends[0]


async def test_stop_ends_running_webui_turn(rig: _Rig) -> None:
    tool = _park_in_tool(rig)
    rig.loop._enqueue_session_message(rig.accept("run the tool"))
    await asyncio.wait_for(tool.started.wait(), timeout=5)
    await rig.pump()
    assert wth.websocket_turn_id(CHAT) == TURN
    assert rig.thread()["active_turn_id"] == TURN

    await rig.stop()

    # (a) + (b): one turn_end, for the running turn, outcome cancelled.
    end = _assert_one_cancelled_end(rig)
    # The existing turn_end shape, with only ``outcome`` added.
    assert end == {
        "event": "turn_end",
        "chat_id": CHAT,
        "turn_id": TURN,
        "goal_state": {"active": False},
        "context_window_tokens": end["context_window_tokens"],
        "outcome": "cancelled",
        "turn_phase": "complete",
        "turn_seq": end["turn_seq"],
    }
    # The end precedes the idle status and the command reply.
    order = [frame["event"] for frame in rig.frames()]
    assert order.index("turn_end") < max(
        index for index, frame in enumerate(rig.frames())
        if frame["event"] == "goal_status" and frame["status"] == "idle"
    )
    replies = [frame for frame in rig.frames("message") if "Stopped" in frame.get("text", "")]
    assert order.index("turn_end") < rig.frames().index(replies[0])

    # (c): the active-turn registry is clear, and so is the thread endpoint.
    assert wth.websocket_turn_id(CHAT) is None
    thread = rig.thread()
    assert thread.get("active_turn_id") is None
    assert thread["has_pending_tool_calls"] is False

    # (d): the reply carries a fresh system-command turn id, not the stopped
    # turn's and not the one the /stop frame arrived with.
    assert [reply["text"] for reply in replies] == ["Stopped 1 task(s)."]
    reply_turn = replies[0]["turn_id"]
    assert reply_turn.startswith(WEBUI_SYSTEM_COMMAND_TURN_PREFIX)
    assert reply_turn not in {TURN, "turn-of-stop"}

    # History holds the cancelled end, on disk and in the events projection.
    persisted = [rec for rec in read_transcript_lines(KEY) if rec.get("event") == "turn_end"]
    assert [(rec.get("turn_id"), rec.get("outcome")) for rec in persisted] == [(TURN, "cancelled")]
    events = [
        event for event in rig.thread(projection="events")["events"]
        if event.get("event") == "turn_end"
    ]
    assert [(event.get("turn_id"), event.get("outcome")) for event in events] == [
        (TURN, "cancelled")
    ]
    assert TURN in thread["completed_turn_ids"]


async def test_stop_before_first_token_ends_turn_and_is_not_offered_for_recovery(
    rig: _Rig, tmp_path,
) -> None:
    started = _park_in_model(rig)
    rig.loop._enqueue_session_message(rig.accept("think about it"))
    await asyncio.wait_for(started.wait(), timeout=5)

    await rig.stop()

    _assert_one_cancelled_end(rig)
    assert wth.websocket_turn_id(CHAT) is None
    assert rig.thread()["has_pending_tool_calls"] is False

    # A restart must not find anything to continue for a turn the user stopped.
    restarted = SessionManager(tmp_path)
    metadata = restarted.get_or_create(KEY).metadata
    assert PENDING_USER_TURN_KEY not in metadata
    assert RUNTIME_CHECKPOINT_KEY not in metadata
    bus = MessageBus()
    await RecoveryCoordinator(restarted, bus).scan()
    assert bus.inbound.empty()
    assert "recovery" not in json.dumps(restarted.get_or_create(KEY).metadata)


async def test_stop_with_no_running_turn_sends_no_turn_end(rig: _Rig) -> None:
    await rig.stop()

    assert rig.frames("turn_end") == []
    replies = rig.frames("message")
    assert [reply["text"] for reply in replies] == ["No active task to stop."]
    assert replies[0]["turn_id"].startswith(WEBUI_SYSTEM_COMMAND_TURN_PREFIX)
    assert wth.websocket_turn_id(CHAT) is None


async def test_stop_after_natural_end_sends_no_second_turn_end(rig: _Rig) -> None:
    rig.provider.chat_stream_with_retry = AsyncMock(
        return_value=LLMResponse(content="done", tool_calls=[])
    )
    rig.loop._enqueue_session_message(rig.accept("quick one"))
    for _ in range(200):
        await asyncio.sleep(0.01)
        await rig.pump()
        if rig.frames("turn_end"):
            break

    await rig.stop()

    ends = rig.frames("turn_end")
    assert [(end.get("turn_id"), end.get("outcome")) for end in ends] == [(TURN, None)]
    assert [reply["text"] for reply in rig.frames("message") if "task" in reply["text"]] == [
        "No active task to stop."
    ]


async def test_stop_racing_the_natural_end_sends_one_turn_end(rig: _Rig) -> None:
    """The stop lands after the turn published its end but before it returned."""
    rig.provider.chat_stream_with_retry = AsyncMock(
        return_value=LLMResponse(content="done", tool_calls=[])
    )
    reached = asyncio.Event()

    async def parked_receipt(_msg: InboundMessage) -> None:
        if not reached.is_set():
            reached.set()
            await asyncio.Event().wait()

    rig.loop._mark_chat_message_processed = parked_receipt  # type: ignore[method-assign]
    rig.loop._enqueue_session_message(rig.accept("quick one"))
    await asyncio.wait_for(reached.wait(), timeout=5)

    await rig.stop()

    ends = rig.frames("turn_end")
    assert [(end.get("turn_id"), end.get("outcome")) for end in ends] == [(TURN, None)]
    assert wth.websocket_turn_id(CHAT) is None


async def test_stop_while_turn_waits_for_admission_ends_it(rig: _Rig) -> None:
    """A registered turn still queued behind the session lock is stopped too."""
    lock = rig.loop._get_session_lock(KEY)
    await lock.acquire()
    try:
        rig.loop._enqueue_session_message(rig.accept("queued behind the lock"))
        await asyncio.sleep(0.05)
        assert wth.websocket_turn_id(CHAT) == TURN

        await rig.stop()
    finally:
        lock.release()

    _assert_one_cancelled_end(rig)
    idle = [frame for frame in rig.frames("goal_status") if frame["status"] == "idle"]
    assert [frame.get("turn_id") for frame in idle] == [TURN]
    assert wth.websocket_turn_id(CHAT) is None


async def test_stop_of_a_turn_that_never_started_ends_it(rig: _Rig) -> None:
    """``/stop`` handled in the same loop step as the message it stops."""
    rig.loop._enqueue_session_message(rig.accept("never runs"))

    await rig.stop()

    _assert_one_cancelled_end(rig)
    assert wth.websocket_turn_id(CHAT) is None
    assert KEY not in rig.loop._pending_queues


async def test_stopped_turn_is_not_replayed_from_the_durable_inbox(rig: _Rig) -> None:
    inbox = ChatInboxStore(rig.loop.sessions.workspace)
    tool = _park_in_tool(rig)
    message = rig.accept("run the tool", client_message_id="cm-turn")
    await inbox.accept(message, "cm-turn")
    await inbox.mark_enqueued(CHAT, "cm-turn")
    rig.loop._enqueue_session_message(message)
    await asyncio.wait_for(tool.started.wait(), timeout=5)

    stop = InboundMessage(
        channel="websocket", sender_id="u", chat_id=CHAT, content="/stop",
        metadata={"webui": True, WEBUI_TURN_METADATA_KEY: "turn-of-stop",
                  "client_message_id": "cm-stop"},
    )
    await inbox.accept(stop, "cm-stop")
    await inbox.mark_enqueued(CHAT, "cm-stop")
    await rig.loop._dispatch_command_inline(
        stop, KEY, "/stop", rig.loop.commands.dispatch_priority,
    )
    await rig.pump()

    _assert_one_cancelled_end(rig)
    # Nothing is left for the next gateway start to publish again.
    assert await inbox.recoverable() == []


async def test_shutdown_does_not_report_the_turn_as_cancelled(rig: _Rig) -> None:
    """A gateway shutdown hands the turn to recovery; it is not a user stop."""
    inbox = ChatInboxStore(rig.loop.sessions.workspace)
    tool = _park_in_tool(rig)
    message = rig.accept("run the tool", client_message_id="cm-turn")
    await inbox.accept(message, "cm-turn")
    await inbox.mark_enqueued(CHAT, "cm-turn")
    rig.loop._enqueue_session_message(message)
    await asyncio.wait_for(tool.started.wait(), timeout=5)

    rig.loop.preserve_inflight_turns_on_shutdown()
    await rig.loop.aclose()
    await rig.pump()

    assert rig.frames("turn_end") == []
    assert [record.client_message_id for record in await inbox.recoverable()] == ["cm-turn"]
    metadata = SessionManager(rig.loop.sessions.workspace).get_or_create(KEY).metadata
    assert isinstance(metadata.get(RUNTIME_CHECKPOINT_KEY), dict)

    # MIT-2406: the next start offers the turn for recovery, and the inbox
    # redelivery of its message is dropped instead of running it again.
    workspace = rig.loop.sessions.workspace
    bus = MessageBus()
    sessions = SessionManager(workspace)
    recovery = RecoveryCoordinator(sessions, bus)
    await recovery.scan()
    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.generation = GenerationSettings()
    provider.chat_stream_with_retry = AsyncMock(return_value=LLMResponse(content="again"))
    restarted = AgentLoop(
        bus=bus,
        provider=provider,
        workspace=workspace,
        model="test-model",
        session_manager=sessions,
        recovery_admission=recovery,
        memory_index_enabled=False,
    )
    # Republished as the start-up inbox sweep does, with its marker.
    for record in await inbox.recoverable():
        record.message.metadata["_inbox_redelivery"] = True
        await bus.publish_inbound(record.message)
    running = asyncio.create_task(restarted.run())
    try:
        for _ in range(250):
            if bus.inbound.qsize() == 0 and not restarted._pending_queues:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.1)
    finally:
        restarted.stop()
        await asyncio.wait_for(running, timeout=5)
    provider.chat_stream_with_retry.assert_not_awaited()
    state = sessions.get_or_create(KEY).metadata["webui_recovery"]
    assert state["status"] == "awaiting_user"
    assert [record.client_message_id for record in await inbox.recoverable()] == ["cm-turn"]


async def test_stop_of_a_queued_recovery_continuation_ends_it(rig: _Rig) -> None:
    """A continuation queued by recovery has a turn id but no ingress owner."""
    rig.loop._enqueue_session_message(InboundMessage(
        channel="websocket", sender_id="system:recovery", chat_id=CHAT, content="continue",
        metadata={
            "webui": True,
            WEBUI_TURN_METADATA_KEY: "recovery:abc",
            RECOVERY_INBOUND_METADATA_KEY: "abc",
        },
    ))

    await rig.stop()

    _assert_one_cancelled_end(rig, "recovery:abc")


async def test_stopped_slice_with_a_queued_continuation_still_closes_its_receipts(
    rig: _Rig,
) -> None:
    """The continuation owns the turn end; the receipts are closed regardless."""
    inbox = ChatInboxStore(rig.loop.sessions.workspace)
    root = rig.accept("long goal", client_message_id="cm-root")
    absorbed = InboundMessage(
        channel="websocket", sender_id="u", chat_id=CHAT, content="also this",
        metadata={"webui": True, "client_message_id": "cm-absorbed"},
    )
    for message, client_message_id in ((root, "cm-root"), (absorbed, "cm-absorbed")):
        await inbox.accept(message, client_message_id)
        await inbox.mark_enqueued(CHAT, client_message_id)
    root.metadata[turn_continuation.INTERNAL_CONTINUATION_PENDING_META] = True

    await rig.loop._end_stopped_turn(
        rig.loop.turn_delivery_factory.unrouted(root, KEY),
        root,
        publish_idle=False,
        absorbed=[absorbed],
    )
    await rig.pump()

    assert rig.frames("turn_end") == []
    assert await inbox.recoverable() == []


async def test_stop_of_a_queued_recovery_closes_the_interrupted_turn(rig: _Rig, tmp_path) -> None:
    """Stopping a continuation before it starts must not re-offer it on restart."""
    session = rig.loop.sessions.get_or_create(KEY)
    session.add_message("user", "interrupted before the first token")
    session.metadata[PENDING_USER_TURN_KEY] = True
    session.metadata["webui"] = True
    rig.loop.sessions.save(session)
    rig.loop._enqueue_session_message(InboundMessage(
        channel="websocket", sender_id="system:recovery", chat_id=CHAT, content="continue",
        metadata={
            "webui": True,
            WEBUI_TURN_METADATA_KEY: "recovery:abc",
            RECOVERY_INBOUND_METADATA_KEY: "abc",
        },
    ))

    await rig.stop()

    _assert_one_cancelled_end(rig, "recovery:abc")
    restarted = SessionManager(tmp_path)
    assert PENDING_USER_TURN_KEY not in restarted.get_or_create(KEY).metadata
    assert not RecoveryCoordinator._needs_recovery(restarted.get_or_create(KEY).metadata)


def _park_mid_answer(rig: _Rig, chunks: tuple[str, ...] = ("The first half ", "of the answer")) -> asyncio.Event:
    """Stream part of the answer, then park the model request."""
    streamed = asyncio.Event()

    async def chat(*, on_content_delta: Any = None, **_: Any) -> LLMResponse:
        assert on_content_delta is not None
        for chunk in chunks:
            await on_content_delta(chunk)
        streamed.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    rig.provider.chat_stream_with_retry = chat
    return streamed


async def test_stop_mid_answer_keeps_the_streamed_text_in_history(
    rig: _Rig, tmp_path, monkeypatch,
) -> None:
    """A reload after Stop shows what had streamed, under the stopped turn."""
    # This test reads the whole transcript: give it a directory of its own.
    webui_dir = tmp_path / "webui"
    webui_dir.mkdir()
    monkeypatch.setattr("nanobot.webui.transcript.get_webui_dir", lambda: webui_dir)
    streamed = _park_mid_answer(rig)
    rig.loop._enqueue_session_message(rig.accept("write a long answer"))
    await asyncio.wait_for(streamed.wait(), timeout=5)
    await rig.pump()
    assert "".join(frame["text"] for frame in rig.frames("delta")) == "The first half of the answer"

    await rig.stop()

    _assert_one_cancelled_end(rig)
    # On the wire the stream closes before the turn ends.
    order = [frame["event"] for frame in rig.frames()]
    assert order.index("stream_end") < order.index("turn_end")

    # On disk: the closed segment holds the streamed text, before the end.
    records = [
        (rec.get("event"), rec.get("turn_id"), rec.get("text"), rec.get("outcome"))
        for rec in read_transcript_lines(KEY)
        if rec.get("event") in {"stream_end", "turn_end"}
    ]
    assert records == [
        ("stream_end", TURN, "The first half of the answer", None),
        ("turn_end", TURN, None, "cancelled"),
    ]

    # The rows a reloading client reads: the partial answer under the stopped
    # turn, then the command reply under its own system turn.
    thread = rig.thread()
    answers = [
        (message.get("turnId"), message.get("content"), bool(message.get("isStreaming")))
        for message in thread["messages"]
        if message.get("role") == "assistant"
    ]
    assert answers[0] == (TURN, "The first half of the answer", False)
    assert [content for _, content, _ in answers[1:]] == ["Stopped 1 task(s)."]
    assert answers[1][0].startswith(WEBUI_SYSTEM_COMMAND_TURN_PREFIX)
    events = rig.thread(projection="events")["events"]
    assert [
        (event.get("turn_id"), event.get("text"))
        for event in events
        if event.get("event") == "stream_end"
    ] == [(TURN, "The first half of the answer")]
