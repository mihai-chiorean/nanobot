"""``ask_state`` on the wire: history read, chats list, frames, isolation (MIT-2368).

All chats, ids, questions and answers are invented.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from loguru import logger

from nanobot.bus.events import OutboundMessage
from nanobot.bus.outbound_events import TurnEndEvent
from nanobot.bus.queue import MessageBus
from nanobot.channels.websocket.runtime import WebSocketChannel, WebSocketConfig
from nanobot.channels.websocket.transport import TransportRequest
from nanobot.session import ask_ledger
from nanobot.session.ask_ledger import (
    ASK_LEDGER_RECORD_FIELD,
    ASK_USER_CALL_ID_OUTBOUND_META,
)
from nanobot.session.manager import SessionManager
from nanobot.webui.gateway_services import build_gateway_services
from nanobot.webui.outbound_wire import encode_turn_end
from nanobot.webui.session_projection import WebUISessionProjection
from nanobot.webui.transcript import append_transcript_object

SECRET = "ask-state-issue-secret"
CHAT = "chat_ask_state"
KEY = f"websocket:{CHAT}"
ROOM_CHAT = "11111111-2222-3333-4444-555555555555"
ROOM_ID = "room_" + "c" * 32
QUESTION = "Should the invented report include the appendix?"


class _Headers(dict):
    def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
        for name, value in self.items():
            if name.lower() == key.lower():
                return value
        return default


class _Connection:
    remote_address = ("127.0.0.1", 41002)

    def respond(self, status: int, text: str) -> Any:
        return (status, text)


def _config(**extra: Any) -> WebSocketConfig:
    payload: dict[str, Any] = {
        "enabled": True,
        "allowFrom": ["*"],
        "host": "127.0.0.1",
        "port": 18997,
        "path": "/ws",
        "websocketRequiresToken": False,
        "tokenIssueSecret": SECRET,
        "sharedRoomsEnabled": True,
    }
    payload.update(extra)
    return WebSocketConfig.model_validate(payload)


def _asked_row(call_id: str, asked: datetime, *, turn_id: str = "turn-ask") -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": "",
        "timestamp": asked.isoformat(),
        "turn_id": turn_id,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": "ask_user",
                    "arguments": json.dumps({"question": QUESTION, "options": ["Yes", "No"]}),
                },
            }
        ],
    }


def _seed(manager: SessionManager, key: str, *, asked_hours_ago: float, **metadata: Any) -> None:
    session = manager.get_or_create(key)
    session.metadata.update(metadata)
    session.add_message("user", "write the report")
    session.messages.append(
        _asked_row("call_report", datetime.now(timezone.utc) - timedelta(hours=asked_hours_ago))
    )
    manager.save(session)


def _strip_ledger(manager: SessionManager, key: str) -> None:
    """Make the record look like one written before the ledger existed."""
    path = manager._get_session_path(key)  # pyright: ignore[reportPrivateUsage]
    lines = path.read_text(encoding="utf-8").splitlines()
    first = json.loads(lines[0])
    first.pop(ASK_LEDGER_RECORD_FIELD, None)
    path.write_text("\n".join([json.dumps(first), *lines[1:]]) + "\n", encoding="utf-8")
    manager.invalidate(key)


@pytest.fixture
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SessionManager:
    data_dir = tmp_path / "data"
    monkeypatch.setattr("nanobot.config.paths.get_data_dir", lambda: data_dir)
    workspace = data_dir / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    return SessionManager(workspace)


@pytest.fixture
def channel(manager: SessionManager) -> WebSocketChannel:
    bus = MessageBus()
    gateway = build_gateway_services(
        config=_config(),
        bus=bus,
        session_manager=manager,
        static_dist_path=None,
        workspace_path=manager.workspace,
        default_restrict_to_workspace=False,
        runtime_model_name=None,
        runtime_surface="browser",
        runtime_capabilities_overrides=None,
    )
    return WebSocketChannel(_config(), bus, gateway=gateway)


async def _get(
    channel: WebSocketChannel,
    path: str,
    *,
    token: str | None = None,
    headers: dict[str, str] | None = None,
) -> Any:
    bearer = token if token is not None else channel.gateway.tokens.issue_api_token(60)
    response = await channel._dispatch_http(
        _Connection(),
        TransportRequest(
            method="GET",
            path=path,
            headers=_Headers({"Authorization": f"Bearer {bearer}", **(headers or {})}),
            body=b"",
            raw_path=path,
        ),
    )
    assert response is not None
    return response


def _thread_path(chat_id: str = CHAT) -> str:
    return f"/api/sessions/websocket%3A{chat_id}/webui-thread"


def _seed_transcript(chat_id: str = CHAT) -> None:
    append_transcript_object(
        f"websocket:{chat_id}",
        {
            "event": "user",
            "chat_id": chat_id,
            "text": "write the report",
            "turn_id": "turn-ask",
            "created_at_ms": 1_790_000_000_000,
        },
    )


def _list_row(body: dict[str, Any], key: str = KEY) -> dict[str, Any]:
    return next(row for row in body["sessions"] if row["key"] == key)


# -- history read ----------------------------------------------------------


@pytest.mark.asyncio
async def test_webui_thread_carries_ask_state(channel: WebSocketChannel, manager: SessionManager) -> None:
    _seed(manager, KEY, asked_hours_ago=1)
    _seed_transcript()
    response = await _get(channel, _thread_path())
    assert response.status_code == 200
    body = json.loads(bytes(response.body))
    assert body["ask_state"]["waiting"]["call_id"] == "call_report"
    assert body["ask_state"]["waiting"]["question"] == QUESTION
    assert body["ask_state"]["asks"][0]["state"] == "waiting"


@pytest.mark.asyncio
async def test_webui_thread_etag_changes_when_the_question_expires(
    channel: WebSocketChannel,
    manager: SessionManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed(manager, KEY, asked_hours_ago=23)
    _seed_transcript()
    first = await _get(channel, _thread_path())
    etag = dict(first.headers)["ETag"] if isinstance(first.headers, list) else first.headers["ETag"]
    again = await _get(channel, _thread_path(), headers={"If-None-Match": etag})
    assert again.status_code == 304
    later = datetime.now(timezone.utc) + timedelta(hours=2)
    monkeypatch.setattr(ask_ledger, "_utcnow", lambda: later)
    after = await _get(channel, _thread_path(), headers={"If-None-Match": etag})
    assert after.status_code == 200
    body = json.loads(bytes(after.body))
    assert body["ask_state"]["waiting"] is None
    assert body["ask_state"]["asks"][0]["state"] == "expired"
    assert body["ask_state"]["asks"][0]["reason"] == "age"


@pytest.mark.asyncio
async def test_old_session_without_ledger_is_computed_on_read(
    channel: WebSocketChannel, manager: SessionManager
) -> None:
    _seed(manager, KEY, asked_hours_ago=1)
    _strip_ledger(manager, KEY)
    _seed_transcript()
    body = json.loads(bytes((await _get(channel, _thread_path())).body))
    assert body["ask_state"]["rev"] == 0
    assert body["ask_state"]["waiting"]["call_id"] == "call_report"
    # The read wrote nothing.
    path = manager._get_session_path(KEY)  # pyright: ignore[reportPrivateUsage]
    assert ASK_LEDGER_RECORD_FIELD not in json.loads(path.read_text().splitlines()[0])


# -- chats list --------------------------------------------------------------


@pytest.mark.asyncio
async def test_sessions_list_pending_ask_present_only_while_waiting(
    channel: WebSocketChannel, manager: SessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(manager, KEY, asked_hours_ago=1)
    plain = manager.get_or_create("websocket:chat_plain")
    plain.add_message("user", "hello")
    manager.save(plain)
    body = json.loads(bytes((await _get(channel, "/api/sessions")).body))
    row = _list_row(body)
    assert row["pending_ask"]["call_id"] == "call_report"
    assert row["pending_ask"]["options"] == ["Yes", "No"]
    assert "pending_ask" not in _list_row(body, "websocket:chat_plain")
    assert not any(key.startswith("_ask") for row in body["sessions"] for key in row)
    later = datetime.now(timezone.utc) + timedelta(hours=25)
    monkeypatch.setattr(ask_ledger, "_utcnow", lambda: later)
    body = json.loads(bytes((await _get(channel, "/api/sessions")).body))
    assert "pending_ask" not in _list_row(body)


@pytest.mark.asyncio
async def test_list_rebuild_loads_sessions_only_for_legacy_asks(
    channel: WebSocketChannel, manager: SessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(manager, KEY, asked_hours_ago=1)  # has a ledger
    _seed(manager, "websocket:chat_legacy_ask", asked_hours_ago=1)
    _strip_ledger(manager, "websocket:chat_legacy_ask")
    legacy_plain = manager.get_or_create("websocket:chat_legacy_plain")
    legacy_plain.add_message("user", "hello")
    manager.save(legacy_plain)
    _strip_ledger(manager, "websocket:chat_legacy_plain")

    loaded: list[str] = []
    original = SessionManager.read_session_snapshot

    def spy(self: SessionManager, key: str) -> Any:
        loaded.append(key)
        return original(self, key)

    monkeypatch.setattr(SessionManager, "read_session_snapshot", spy)
    body = json.loads(bytes((await _get(channel, "/api/sessions")).body))
    assert loaded == ["websocket:chat_legacy_ask"]
    assert _list_row(body, "websocket:chat_legacy_ask")["pending_ask"]["call_id"] == "call_report"
    # The first list also assigns session handles (an existing metadata-only
    # rewrite), so the changed files are rescanned once more; after that the
    # index serves every row from its cache.
    await _get(channel, "/api/sessions")
    assert set(loaded) == {"websocket:chat_legacy_ask"}
    loaded.clear()
    await _get(channel, "/api/sessions")
    assert loaded == []


def test_index_rebuild_time_for_500_sessions(manager: SessionManager) -> None:
    """The one-off rebuild after the index version bump, timed (printed with -s).

    Worst case after a deploy: every record predates the ledger, and one in ten
    has an ``ask_user`` call, so those fifty are loaded to compute it.
    """
    from nanobot.webui.session_list_index import list_webui_sessions

    for index in range(500):
        session = manager.get_or_create(f"websocket:chat_bulk_{index:03d}")
        for turn in range(100):
            session.add_message("user", f"invented question {turn}")
            session.add_message("assistant", f"invented answer {turn} " + "x" * 200)
        if index % 10 == 0:
            session.messages.append(_asked_row(f"call_{index}", datetime.now(timezone.utc)))
        manager.save(session)
        _strip_ledger(manager, session.key)
    started = time.perf_counter()
    rows = list_webui_sessions(manager)
    elapsed = time.perf_counter() - started
    print(f"index rebuild: 500 sessions x ~200 lines in {elapsed:.2f}s")
    assert len(rows) == 500
    started = time.perf_counter()
    list_webui_sessions(manager)
    print(f"cached list: {time.perf_counter() - started:.3f}s")
    assert elapsed < 60


# -- frames and isolation ----------------------------------------------------


async def _room_guest(channel: WebSocketChannel, manager: SessionManager) -> Any:
    response = await channel._dispatch_http(
        _Connection(),
        TransportRequest(
            method="POST",
            path="/auth/shared-rooms",
            headers=_Headers({"Authorization": f"Bearer {SECRET}"}),
            body=json.dumps(
                {
                    "source_session_key": KEY,
                    "chat_id": ROOM_CHAT,
                    "room_id": ROOM_ID,
                    "title": "Shared invented chat",
                    "owner_display_name": "Owner",
                }
            ).encode(),
            raw_path="/auth/shared-rooms",
        ),
    )
    assert response is not None and response.status_code == 201
    assert channel.rooms is not None
    token, _ = channel.rooms.mint(
        room_id=ROOM_ID,
        chat_id=ROOM_CHAT,
        participant_id="participant_" + "d" * 32,
        display_name="Guest",
        role="contributor",
    )
    guest = _Connection()
    assert channel.gateway.endpoint.authorize_websocket_handshake(guest, {"token": [token]}, None) is None
    return guest, token


def _capture_sends(channel: WebSocketChannel) -> list[tuple[Any, dict[str, Any]]]:
    sent: list[tuple[Any, dict[str, Any]]] = []

    async def capture(connection: Any, raw: str, *, label: str = "") -> None:
        sent.append((connection, json.loads(raw)))

    channel._safe_send_to = capture  # type: ignore[method-assign]
    return sent


@pytest.mark.asyncio
async def test_room_guest_subscription_never_carries_ask_state(
    channel: WebSocketChannel, manager: SessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(manager, KEY, asked_hours_ago=1)
    guest, _ = await _room_guest(channel, manager)
    owner = _Connection()
    channel._subs[ROOM_CHAT] = {owner, guest}
    sent = _capture_sends(channel)
    blob = {"version": 1, "rev": 5, "as_of": "x", "waiting": None, "asks": []}

    await channel.send_ask_state(ROOM_CHAT, blob)
    assert [(conn, frame["event"]) for conn, frame in sent] == [(owner, "ask_state")]

    sent.clear()
    journaled: list[dict[str, Any]] = []
    monkeypatch.setattr(
        channel,
        "_persist_turn_transcript_event",
        lambda chat_id, body, **_: journaled.append(dict(body)) or True,
    )
    payload = encode_turn_end(ROOM_CHAT, TurnEndEvent(ask_state=blob))
    await channel.send_payload(ROOM_CHAT, payload, persistence="turn_complete")
    by_conn = {id(conn): frame for conn, frame in sent}
    assert by_conn[id(owner)]["ask_state"] == blob
    assert "ask_state" not in by_conn[id(guest)]
    assert journaled and all("ask_state" not in body for body in journaled)


@pytest.mark.asyncio
async def test_room_guest_reads_never_carry_ask_state(
    channel: WebSocketChannel, manager: SessionManager
) -> None:
    _seed(manager, KEY, asked_hours_ago=1)
    _, token = await _room_guest(channel, manager)
    # The owner-only history route refuses a room credential outright.
    refused = await _get(channel, _thread_path(ROOM_CHAT), token=token)
    assert refused.status_code == 401
    # The guest's own read carries no ask fields at all.
    path = f"/api/sessions/websocket:{ROOM_CHAT}/messages"
    response = await _get(channel, path, token=token)
    assert response.status_code == 200
    raw = bytes(response.body).decode()
    for needle in ("ask_state", "ask_ledger", "pending_ask"):
        assert needle not in raw
    # And the room's own record never reports an open question.
    room = manager.read_session_snapshot(f"websocket:{ROOM_CHAT}")
    assert room is not None
    assert room.ask_ledger is not None and room.ask_ledger["pending_call_id"] is None


def test_hydration_includes_ask_state(manager: SessionManager) -> None:
    _seed(manager, KEY, asked_hours_ago=1)
    events = WebUISessionProjection(manager).hydration_events(KEY, CHAT)
    ask_events = [event for event in events if event["event"] == "ask_state"]
    assert len(ask_events) == 1
    assert ask_events[0]["ask_state"]["waiting"]["call_id"] == "call_report"


@pytest.mark.asyncio
async def test_message_frame_carries_ask_call_id(channel: WebSocketChannel) -> None:
    owner = _Connection()
    channel._subs[CHAT] = {owner}
    sent = _capture_sends(channel)
    message = OutboundMessage(
        channel="websocket",
        chat_id=CHAT,
        content=QUESTION,
        buttons=[["Yes", "No"]],
        metadata={ASK_USER_CALL_ID_OUTBOUND_META: "call_report", "webui_turn_id": "turn-ask"},
    )
    await channel.send_projected_message(message, None)
    frames = [frame for _, frame in sent if frame["event"] == "message"]
    assert frames and frames[0]["ask_call_id"] == "call_report"


@pytest.mark.asyncio
async def test_question_text_is_never_logged(
    channel: WebSocketChannel, manager: SessionManager
) -> None:
    logged: list[str] = []
    sink = logger.add(lambda message: logged.append(str(message)), level="DEBUG")

    def broken(_: str) -> None:
        raise RuntimeError("observer failed")

    manager.add_ask_state_observer(broken)
    try:
        _seed(manager, KEY, asked_hours_ago=1)
        _seed_transcript()
        await _get(channel, _thread_path())
        await _get(channel, "/api/sessions")
        session = manager.get_or_create(KEY)
        manager.refresh_ask_ledger(session)
        WebUISessionProjection(manager).hydration_events(KEY, CHAT)
    finally:
        logger.remove(sink)
    assert logged, "expected at least the observer failure to be logged"
    assert not any(QUESTION in line for line in logged)


@pytest.mark.asyncio
async def test_turn_end_carries_the_ask_state(manager: SessionManager) -> None:
    from nanobot.bus.events import InboundMessage
    from nanobot.session.webui_turns import WebuiTurnCoordinator

    _seed(manager, KEY, asked_hours_ago=1)
    bus = MessageBus()
    coordinator = WebuiTurnCoordinator(bus=bus, sessions=manager, schedule_background=lambda _: None)
    await coordinator.handle_turn_end(
        InboundMessage(channel="websocket", sender_id="user", chat_id=CHAT, content=""),
        session_key=KEY,
        latency_ms=10,
    )
    message = await bus.consume_outbound()
    assert isinstance(message.event, TurnEndEvent)
    assert message.event.ask_state is not None
    assert message.event.ask_state["waiting"]["call_id"] == "call_report"


@pytest.mark.asyncio
async def test_chat_without_asks_gets_no_turn_end_copy_or_hydration(manager: SessionManager) -> None:
    from nanobot.bus.events import InboundMessage
    from nanobot.session.webui_turns import WebuiTurnCoordinator

    session = manager.get_or_create(KEY)
    session.add_message("user", "hello")
    manager.save(session)
    bus = MessageBus()
    coordinator = WebuiTurnCoordinator(bus=bus, sessions=manager, schedule_background=lambda _: None)
    await coordinator.handle_turn_end(
        InboundMessage(channel="websocket", sender_id="user", chat_id=CHAT, content=""),
        session_key=KEY,
        latency_ms=10,
    )
    message = await bus.consume_outbound()
    assert isinstance(message.event, TurnEndEvent)
    assert message.event.ask_state is None
    events = WebUISessionProjection(manager).hydration_events(KEY, CHAT)
    assert not any(event["event"] == "ask_state" for event in events)


@pytest.mark.asyncio
async def test_reads_report_nothing_when_the_ledger_cannot_be_computed(
    channel: WebSocketChannel, manager: SessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """History read without ``ask_state``, list row without ``pending_ask``, no hydration."""
    _seed(manager, KEY, asked_hours_ago=1)
    _seed_transcript()

    def explode(*_: Any, **__: Any) -> dict[str, Any]:
        raise RuntimeError("ledger bug")

    monkeypatch.setattr(ask_ledger, "build_ask_ledger", explode)
    session = manager.get_or_create(KEY)
    session.add_message("assistant", "more")
    manager.save(session)
    manager.invalidate(KEY)

    thread = await _get(channel, _thread_path())
    assert thread.status_code == 200
    assert "ask_state" not in json.loads(bytes(thread.body))
    listing = json.loads(bytes((await _get(channel, "/api/sessions")).body))
    assert "pending_ask" not in _list_row(listing)
    events = WebUISessionProjection(manager).hydration_events(KEY, CHAT)
    assert not any(event["event"] == "ask_state" for event in events)


@pytest.mark.asyncio
async def test_history_read_sees_an_answer_in_flight(
    channel: WebSocketChannel, manager: SessionManager
) -> None:
    """Accepting an answer writes no file; the read still reports it answered."""
    _seed(manager, KEY, asked_hours_ago=1)
    _seed_transcript()
    session = manager.get_or_create(KEY)
    file_rev = session.ask_ledger["rev"]
    ask_ledger.mark_resume_active(KEY, "call_report", "turn-answer")
    try:
        manager.refresh_ask_ledger(session)
        body = json.loads(bytes((await _get(channel, _thread_path())).body))
        assert body["ask_state"]["waiting"] is None
        assert body["ask_state"]["asks"][0]["state"] == "answered"
        assert body["ask_state"]["asks"][0]["answered_turn_id"] == "turn-answer"
        assert body["ask_state"]["rev"] > file_rev
        listing = json.loads(bytes((await _get(channel, "/api/sessions")).body))
        assert "pending_ask" not in _list_row(listing)
    finally:
        ask_ledger.clear_resume_active(KEY)
    manager.refresh_ask_ledger(session)
    body = json.loads(bytes((await _get(channel, _thread_path())).body))
    assert body["ask_state"]["waiting"]["call_id"] == "call_report"
