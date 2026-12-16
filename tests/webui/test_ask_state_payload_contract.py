"""Generated contract fixture for ``ask_state`` (MIT-2368).

The Ziggy app renders "waiting for your answer", "answered", the choice chips
and the chats-list badge from what the runtime says, not from transcript rows.
Instead of a handwritten sample it copies
``tests/webui/fixtures/ask_state_payload.json``, which this test produces by
running invented chats through the real serializers:

* ``sessions_list``: ``GET /api/sessions`` (only ``key`` and ``pending_ask``
  of each row are kept; the other row fields are unchanged by MIT-2368),
* ``webui_thread``: the ``ask_state`` of ``GET /api/sessions/<key>/webui-thread``,
* ``history_message_with_ask_call_id``: a question's row in that history read
  (events projection), carrying the live frame's ``ask_call_id`` (MIT-2369),
* ``frames``: the ``ask_state`` frame, the ``turn_end`` copy (owner and room
  guest), the question's ``message`` frame, and reconnect hydration.

The chats cover every state (``waiting``, ``parked``, ``answered`` with and
without the answering turn, ``not_asked`` interrupted and error, ``expired``
age, archived and superseded), an answer accepted while its turn still runs
(stored at once; the question parked behind it stays parked until that turn
ends, since a reply meanwhile joins the turn), a record written by
an older runtime (``rev`` 0), a chat that never asked anything, and a call id
the model reused (one entry per call id: the latest ask).

The clock is frozen while the payload is built, so the output is byte-stable.
The test fails when the committed fixture differs from what the serializers
produce now. To regenerate after an intended change, run::

    NANOBOT_REGEN_ASK_STATE_FIXTURE=1 python -m pytest -q \\
        tests/webui/test_ask_state_payload_contract.py

A run with the variable set writes the file and then fails on purpose, so it
can never pass; unset it, re-run to confirm, then commit the fixture and copy
it to the app.
"""

from __future__ import annotations

import itertools
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from nanobot.bus.events import OutboundMessage
from nanobot.bus.outbound_events import TurnEndEvent
from nanobot.bus.queue import MessageBus
from nanobot.channels.websocket.runtime import WebSocketChannel, WebSocketConfig
from nanobot.channels.websocket.transport import TransportRequest
from nanobot.session import ask_ledger
from nanobot.session.ask_ledger import (
    ASK_ANSWER_TURN_ID_KEY,
    ASK_LEDGER_RECORD_FIELD,
    ASK_USER_CALL_ID_OUTBOUND_META,
)
from nanobot.session.history_visibility import HIDDEN_HISTORY_META
from nanobot.session.manager import SessionManager
from nanobot.session.summary import SUMMARY_CONTINUATION_TEXT
from nanobot.webui.gateway_services import build_gateway_services
from nanobot.webui.outbound_wire import encode_turn_end
from nanobot.webui.session_projection import WebUISessionProjection
from nanobot.webui.transcript import append_transcript_object

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "ask_state_payload.json"
REGEN_ENV = "NANOBOT_REGEN_ASK_STATE_FIXTURE"

# 2030-01-01T12:00:00Z: an arbitrary fixed "now".
NOW = datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)
REV_BASE = 1_893_499_200_000
SECRET = "ask-state-contract-secret"

CHAT_WAITING = "00000000-0000-4000-8000-0000000000d1"
CHAT_EXPIRED = "00000000-0000-4000-8000-0000000000d2"
CHAT_ANSWERING = "00000000-0000-4000-8000-0000000000d3"
CHAT_OLDER_RUNTIME = "00000000-0000-4000-8000-0000000000d4"
CHAT_NO_ASKS = "00000000-0000-4000-8000-0000000000d5"
CHAT_REUSED_ID = "00000000-0000-4000-8000-0000000000d6"
ROOM_CHAT = "00000000-0000-4000-8000-0000000000e1"
ROOM_ID = "room_" + "f" * 32


def _at(hours_ago: float) -> str:
    return (NOW - timedelta(hours=hours_ago)).isoformat()


def _user(text: str, hours_ago: float) -> dict[str, Any]:
    return {"role": "user", "content": text, "timestamp": _at(hours_ago)}


def _call(call_id: str, name: str, question: str = "", options: list[str] | None = None) -> dict[str, Any]:
    arguments: dict[str, Any] = {"question": question, "options": options or []} if name == "ask_user" else {"command": "ls"}
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _asked(call_id: str, hours_ago: float, question: str, options: list[str], *, turn_id: str | None, extra: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    row: dict[str, Any] = {
        "role": "assistant",
        "content": "",
        "timestamp": _at(hours_ago),
        "tool_calls": [*(extra or []), _call(call_id, "ask_user", question, options)],
    }
    if turn_id is not None:
        row["turn_id"] = turn_id
    return row


def _result(call_id: str, content: str, hours_ago: float, *, name: str = "ask_user", **extra: Any) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "name": name, "content": content, "timestamp": _at(hours_ago), **extra}


def _reply(text: str, hours_ago: float, turn_id: str) -> dict[str, Any]:
    return {"role": "assistant", "content": text, "timestamp": _at(hours_ago), "turn_id": turn_id}


INTERRUPTED = "Error: Task interrupted before this tool finished."

TRANSCRIPTS: dict[str, tuple[list[dict[str, Any]], int]] = {
    # Every state at once; the waiting question is the newest open one.
    CHAT_WAITING: (
        [
            _user("Plan the invented trip", 40),
            _asked("call_archived", 39, "Train or plane?", ["Train", "Plane"], turn_id="turn-01"),
            {"role": "user", "content": SUMMARY_CONTINUATION_TEXT, HIDDEN_HISTORY_META: True, "timestamp": _at(30)},
            _user("Book the invented hotel", 10),
            _asked("call_answered", 9.5, "Which floor?", ["Low", "High"], turn_id="turn-02"),
            {**_result("call_answered", "High", 9), ASK_ANSWER_TURN_ID_KEY: "turn-03"},
            _reply("Booked a high floor.", 9, "turn-03"),
            _asked("call_answered_older_row", 8.5, "Breakfast included?", ["Yes", "No"], turn_id="turn-04"),
            _result("call_answered_older_row", "Yes", 8),
            _reply("Breakfast added.", 8, "turn-05"),
            _user("Also check the invented museum", 7),
            _asked("call_interrupted", 6.5, "Morning or afternoon?", ["Morning", "Afternoon"], turn_id=None, extra=[_call("call_exec", "exec")]),
            _result("call_exec", INTERRUPTED, 6.4, name="exec", _recovery_interrupted=True),
            _result("call_interrupted", INTERRUPTED, 6.4, _recovery_interrupted=True),
            _user("Retry", 6),
            _asked("call_error", 5.5, "", [], turn_id=None),
            _result("call_error", "Error: Invalid parameters for tool 'ask_user': missing question", 5.5),
            _reply("I will assume the morning.", 5.4, "turn-06"),
            _user("Now the invented dinner", 3),
            _asked("call_parked", 2, "Which restaurant?", ["Harbour", "Garden"], turn_id="turn-07"),
            _user("[subagent result delivered]", 1.5),
            _asked("call_waiting", 1, "Table for how many?", ["Two", "Four"], turn_id="turn-08"),
        ],
        3,
    ),
    # The newest open question is older than 24 h: nothing is waiting.
    CHAT_EXPIRED: (
        [
            _user("Compare the invented offers", 30),
            _asked("call_superseded", 28, "Include taxes?", ["Yes", "No"], turn_id="turn-11"),
            _user("[captionless image]", 27),
            _asked("call_expired", 26, "Which currency?", ["EUR", "USD"], turn_id="turn-12"),
        ],
        0,
    ),
    # A reply was accepted as the answer and its turn is still running. The
    # answer is already stored (MIT-2369); the question parked behind it stays
    # parked while the turn is pending (a reply now joins that turn).
    CHAT_ANSWERING: (
        [
            _user("Pick the invented colour", 2),
            _asked("call_parked_behind", 1.5, "Matte or gloss?", ["Matte", "Gloss"], turn_id="turn-21"),
            _asked("call_being_answered", 1, "Blue or green?", ["Blue", "Green"], turn_id="turn-22"),
        ],
        0,
    ),
    # Written by a runtime without the ledger: computed on read, rev 0.
    CHAT_OLDER_RUNTIME: (
        [
            _user("Name the invented project", 3),
            _asked("call_older_runtime", 2, "Short or long name?", ["Short", "Long"], turn_id="turn-31"),
        ],
        0,
    ),
    CHAT_NO_ASKS: ([_user("Hello", 1), _reply("Hi.", 1, "turn-41")], 0),
    # The model reused a call id: asked, was answered, asked again with the
    # same id. ``asks`` holds one entry per call id, the latest ask.
    CHAT_REUSED_ID: (
        [
            _user("Pick the invented font", 3),
            _asked("call_reused", 2.5, "Serif or sans?", ["Serif", "Sans"], turn_id="turn-51"),
            {**_result("call_reused", "Serif", 2), ASK_ANSWER_TURN_ID_KEY: "turn-52"},
            _reply("Serif it is.", 2, "turn-52"),
            _user("And the heading font?", 1),
            _asked("call_reused", 0.5, "Bold or regular?", ["Bold", "Regular"], turn_id="turn-53"),
        ],
        0,
    ),
}


class _Headers(dict):
    def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
        for name, value in self.items():
            if name.lower() == key.lower():
                return value
        return default


class _Connection:
    remote_address = ("127.0.0.1", 41003)

    def respond(self, status: int, text: str) -> Any:
        return (status, text)


def _config() -> WebSocketConfig:
    return WebSocketConfig.model_validate(
        {
            "enabled": True,
            "allowFrom": ["*"],
            "host": "127.0.0.1",
            "port": 18996,
            "path": "/ws",
            "websocketRequiresToken": False,
            "tokenIssueSecret": SECRET,
            "sharedRoomsEnabled": True,
        }
    )


async def _get(channel: WebSocketChannel, path: str) -> dict[str, Any]:
    token = channel.gateway.tokens.issue_api_token(60)
    response = await channel._dispatch_http(
        _Connection(),
        TransportRequest(method="GET", path=path, headers=_Headers({"Authorization": f"Bearer {token}"}), body=b"", raw_path=path),
    )
    assert response is not None and response.status_code == 200, path
    return json.loads(bytes(response.body))


async def _build_payload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    data_dir = tmp_path / "data"
    monkeypatch.setattr("nanobot.config.paths.get_data_dir", lambda: data_dir)
    revs = itertools.count(REV_BASE)
    monkeypatch.setattr(ask_ledger, "_utcnow", lambda: NOW)
    monkeypatch.setattr(ask_ledger, "_now_ms", lambda: next(revs))
    workspace = data_dir / "workspace"
    workspace.mkdir(parents=True)
    manager = SessionManager(workspace)

    for chat_id, (messages, last_archived) in TRANSCRIPTS.items():
        key = f"websocket:{chat_id}"
        session = manager.get_or_create(key)
        session.messages = [dict(message) for message in messages]
        session.last_archived = last_archived
        manager.save(session)
        append_transcript_object(key, {"event": "user", "chat_id": chat_id, "text": "invented", "turn_id": "turn-00", "created_at_ms": 1_893_456_000_000})
    # MIT-2369: the question row as the live path stores it (the ``message``
    # frame's fields, ``ask_call_id`` included), for the history read below.
    append_transcript_object(
        f"websocket:{CHAT_WAITING}",
        {
            "event": "message",
            "chat_id": CHAT_WAITING,
            "text": "Table for how many?\n\n1. Two\n2. Four",
            "buttons": [["Two", "Four"]],
            "button_prompt": "Table for how many?",
            "ask_call_id": "call_waiting",
            "turn_id": "turn-08",
            "turn_phase": "answer",
            "created_at_ms": 1_893_456_060_000,
        },
    )
    # The runtime stores an accepted answer with a full save before the
    # answering turn's model call (MIT-2369): the answer row and the pending
    # turn marker, the same save, after the others.
    answering = manager.get_or_create(f"websocket:{CHAT_ANSWERING}")
    answering.messages.append(
        {**_result("call_being_answered", "Blue", 0), ASK_ANSWER_TURN_ID_KEY: "turn-23"}
    )
    answering.metadata["pending_user_turn"] = True
    manager.save(answering)
    # Make the older-runtime record look like one written before the ledger.
    older_path = manager._get_session_path(f"websocket:{CHAT_OLDER_RUNTIME}")  # pyright: ignore[reportPrivateUsage]
    lines = older_path.read_text(encoding="utf-8").splitlines()
    first = json.loads(lines[0])
    first.pop(ASK_LEDGER_RECORD_FIELD)
    older_path.write_text("\n".join([json.dumps(first), *lines[1:]]) + "\n", encoding="utf-8")
    manager.invalidate(f"websocket:{CHAT_OLDER_RUNTIME}")

    bus = MessageBus()
    gateway = build_gateway_services(
        config=_config(),
        bus=bus,
        session_manager=manager,
        static_dist_path=None,
        workspace_path=workspace,
        default_restrict_to_workspace=False,
        runtime_model_name=None,
        runtime_surface="browser",
        runtime_capabilities_overrides=None,
    )
    channel = WebSocketChannel(_config(), bus, gateway=gateway)
    listing = await _get(channel, "/api/sessions")
    sessions_list = sorted(
        (
            {"key": row["key"], **({"pending_ask": row["pending_ask"]} if "pending_ask" in row else {})}
            for row in listing["sessions"]
        ),
        key=lambda row: row["key"],
    )
    webui_thread = {
        chat_id: (await _get(channel, f"/api/sessions/websocket%3A{chat_id}/webui-thread"))["ask_state"]
        for chat_id in TRANSCRIPTS
    }
    # The question's row in the history read (events projection), as a
    # reload sees it: same ``ask_call_id`` as the live ``message`` frame.
    thread_events = (
        await _get(channel, f"/api/sessions/websocket%3A{CHAT_WAITING}/webui-thread?projection=events")
    )["events"]
    history_question_rows = [row for row in thread_events if row.get("event") == "message" and "ask_call_id" in row]

    # Frames, as the owner's connection and a room guest's receive them.
    await channel._dispatch_http(
        _Connection(),
        TransportRequest(
            method="POST",
            path="/auth/shared-rooms",
            headers=_Headers({"Authorization": f"Bearer {SECRET}"}),
            body=json.dumps(
                {
                    "source_session_key": f"websocket:{CHAT_NO_ASKS}",
                    "chat_id": ROOM_CHAT,
                    "room_id": ROOM_ID,
                    "title": "Invented room",
                    "owner_display_name": "Owner",
                }
            ).encode(),
            raw_path="/auth/shared-rooms",
        ),
    )
    assert channel.rooms is not None
    token, _ = channel.rooms.mint(
        room_id=ROOM_ID,
        chat_id=ROOM_CHAT,
        participant_id="participant_" + "a" * 32,
        display_name="Guest",
        role="contributor",
    )
    owner, guest = _Connection(), _Connection()
    assert channel.gateway.endpoint.authorize_websocket_handshake(guest, {"token": [token]}, None) is None
    sent: list[tuple[str, dict[str, Any]]] = []

    async def capture(connection: Any, raw: str, *, label: str = "") -> None:
        sent.append(("owner" if connection is owner else "room_guest", json.loads(raw)))

    channel._safe_send_to = capture  # type: ignore[method-assign]
    monkeypatch.setattr(channel, "_persist_turn_transcript_event", lambda *a, **k: True)

    waiting_blob = webui_thread[CHAT_WAITING]
    channel._subs[CHAT_WAITING] = {owner}
    await channel.send_projected_message(
        OutboundMessage(
            channel="websocket",
            chat_id=CHAT_WAITING,
            content="Table for how many?",
            buttons=[["Two", "Four"]],
            metadata={ASK_USER_CALL_ID_OUTBOUND_META: "call_waiting", "webui_turn_id": "turn-08"},
        ),
        None,
    )
    await channel.send_ask_state(CHAT_WAITING, waiting_blob)
    await channel.send_payload(
        CHAT_WAITING,
        encode_turn_end(CHAT_WAITING, TurnEndEvent(latency_ms=1200, ask_state=waiting_blob), {"webui_turn_id": "turn-08"}),
        persistence="turn_complete",
    )
    room_blob = {"version": 1, "rev": REV_BASE, "as_of": NOW.isoformat(), "waiting": None, "asks": []}
    channel._subs[ROOM_CHAT] = {owner, guest}
    await channel.send_ask_state(ROOM_CHAT, room_blob)
    for connection in (owner, guest):
        channel._subs[ROOM_CHAT] = {connection}
        await channel.send_payload(
            ROOM_CHAT,
            # A room never has asks, so its turn_end carries no copy
            # (the coordinator leaves it off for a chat without asks).
            encode_turn_end(ROOM_CHAT, TurnEndEvent(latency_ms=900, ask_state=None), {"webui_turn_id": "turn-room"}),
            persistence="turn_complete",
        )
    hydration = [
        event
        for event in WebUISessionProjection(manager).hydration_events(f"websocket:{CHAT_WAITING}", CHAT_WAITING)
        if event["event"] == "ask_state"
    ]

    def frame(event: str, who: str, chat_id: str) -> list[dict[str, Any]]:
        return [body for recipient, body in sent if body["event"] == event and recipient == who and body["chat_id"] == chat_id]

    return {
        "_comment": (
            "Generated by tests/webui/test_ask_state_payload_contract.py (MIT-2368). "
            "Synthetic data. Regenerate with NANOBOT_REGEN_ASK_STATE_FIXTURE=1; do not edit by hand."
        ),
        "now": NOW.isoformat(),
        "chats": {
            "waiting": CHAT_WAITING,
            "expired": CHAT_EXPIRED,
            "answering": CHAT_ANSWERING,
            "older_runtime": CHAT_OLDER_RUNTIME,
            "no_asks": CHAT_NO_ASKS,
            "reused_call_id": CHAT_REUSED_ID,
            "room": ROOM_CHAT,
        },
        "sessions_list": sessions_list,
        "webui_thread": webui_thread,
        "history_message_with_ask_call_id": history_question_rows,
        "frames": {
            "message_with_ask_call_id": frame("message", "owner", CHAT_WAITING),
            "ask_state": frame("ask_state", "owner", CHAT_WAITING),
            "turn_end": frame("turn_end", "owner", CHAT_WAITING),
            "room_owner_ask_state": frame("ask_state", "owner", ROOM_CHAT),
            "room_guest_ask_state": frame("ask_state", "room_guest", ROOM_CHAT),
            "room_owner_turn_end": frame("turn_end", "owner", ROOM_CHAT),
            "room_guest_turn_end": frame("turn_end", "room_guest", ROOM_CHAT),
            "hydration": hydration,
        },
    }


@pytest.mark.asyncio
async def test_ask_state_payload_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = await _build_payload(tmp_path, monkeypatch)
    rendered = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"

    # Coverage guard: every state and reason is in the fixture.
    seen = {
        (item["state"], item.get("reason"))
        for blob in payload["webui_thread"].values()
        for item in blob["asks"]
    }
    assert seen >= {
        ("waiting", None),
        ("parked", None),
        ("answered", None),
        ("not_asked", "interrupted"),
        ("not_asked", "error"),
        ("expired", "age"),
        ("expired", "archived"),
        ("expired", "superseded"),
    }
    # One entry per call id in every blob (a reused id keeps its latest ask).
    for blob in payload["webui_thread"].values():
        ids = [item["call_id"] for item in blob["asks"]]
        assert len(ids) == len(set(ids))
    assert payload["webui_thread"][CHAT_REUSED_ID]["waiting"]["turn_id"] == "turn-53"
    assert payload["frames"]["room_guest_ask_state"] == []
    assert all("ask_state" not in body for body in payload["frames"]["room_guest_turn_end"])

    if os.environ.get(REGEN_ENV) == "1":
        FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE_PATH.write_text(rendered, encoding="utf-8")
        pytest.fail(f"fixture regenerated at {FIXTURE_PATH}; unset {REGEN_ENV} and re-run")
    assert FIXTURE_PATH.is_file(), f"missing fixture; regenerate with {REGEN_ENV}=1"
    assert FIXTURE_PATH.read_text(encoding="utf-8") == rendered, (
        "ask_state contract changed: regenerate with "
        f"{REGEN_ENV}=1 and update the app's copy."
    )
