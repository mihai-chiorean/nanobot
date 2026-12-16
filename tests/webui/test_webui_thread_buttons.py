"""MIT-2285 (UX2-14): the history projection keeps ask-the-user choices.

``send_projected_message`` (nanobot/channels/websocket/runtime.py) persists
``buttons`` and ``button_prompt`` on the assistant row that asks the user to
choose. ``_client_projection_event`` copied an allowlist that dropped both, so
after a reload, a reopen, or on a second device the question fell back to the
numbered text (``1. Blue / 2. Yellow``) — PR #629 (app) renders chips from
these fields on history rows.

These tests read the row back through the production route for BOTH
projections (the events form and the legacy ``messages`` form), assert the
lenient validation bounds, and pin that rows written without the fields
project exactly as before.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from nanobot.channels.websocket.runtime import WebSocketChannel, WebSocketConfig
from nanobot.channels.websocket.transport import TransportRequest
from nanobot.webui.gateway_services import build_gateway_services
from nanobot.webui.transcript import append_transcript_object

CHAT = "chat_ask_buttons"
SESSION_KEY = f"websocket:{CHAT}"
PROMPT = "Pick a colour"
BUTTONS = [["Blue", "Yellow"]]
FALLBACK_TEXT = f"{PROMPT}\n\n1. Blue\n2. Yellow"
T_USER = 1_790_100_000_000
T_ANSWER = T_USER + 1_000
T_END = T_USER + 2_000


class _Headers(dict):
    def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
        for name, value in self.items():
            if name.lower() == key.lower():
                return value
        return default


class _Connection:
    remote_address = ("127.0.0.1", 41001)

    def respond(self, status: int, text: str) -> Any:
        return (status, text)


def _config() -> WebSocketConfig:
    return WebSocketConfig.model_validate(
        {
            "enabled": True,
            "allowFrom": ["*"],
            "host": "127.0.0.1",
            "port": 18998,
            "path": "/ws",
            "websocketRequiresToken": False,
            "tokenIssueSecret": "ask-buttons-issue-secret",
            "sharedRoomsEnabled": False,
        }
    )


@pytest.fixture
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WebSocketChannel:
    data_dir = tmp_path / "data"
    monkeypatch.setattr("nanobot.config.paths.get_data_dir", lambda: data_dir)
    workspace = data_dir / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    bus = None
    gateway = build_gateway_services(
        config=_config(),
        bus=bus,
        session_manager=None,
        static_dist_path=None,
        workspace_path=workspace,
        default_restrict_to_workspace=False,
        runtime_model_name=None,
        runtime_surface="browser",
        runtime_capabilities_overrides=None,
    )
    return WebSocketChannel(_config(), bus, gateway=gateway)


async def _get_thread(client: WebSocketChannel, query: str = "") -> dict[str, Any]:
    token = client.gateway.tokens.issue_api_token(60)
    path = f"/api/sessions/{SESSION_KEY.replace(':', '%3A')}/webui-thread{query}"
    response = await client._dispatch_http(
        _Connection(),
        TransportRequest(
            method="GET",
            path=path,
            headers=_Headers({"Authorization": f"Bearer {token}"}),
            body=b"",
            raw_path=path,
        ),
    )
    assert response is not None
    assert response.status_code == 200, bytes(response.body)
    return json.loads(bytes(response.body).decode())


def _seed_ask_turn(buttons: Any, button_prompt: Any, *, text: str = FALLBACK_TEXT) -> None:
    record: dict[str, Any] = {
        "event": "message",
        "chat_id": CHAT,
        "text": text,
        "turn_id": "turn-ask",
        "turn_phase": "answer",
        "created_at_ms": T_ANSWER,
    }
    if buttons is not None:
        record["buttons"] = buttons
    if button_prompt is not None:
        record["button_prompt"] = button_prompt
    append_transcript_object(SESSION_KEY, {"event": "user", "chat_id": CHAT, "text": PROMPT,
                                          "turn_id": "turn-ask", "turn_phase": "user",
                                          "created_at_ms": T_USER})
    append_transcript_object(SESSION_KEY, record)
    append_transcript_object(SESSION_KEY, {"event": "turn_end", "chat_id": CHAT,
                                           "turn_id": "turn-ask", "turn_phase": "complete",
                                           "created_at_ms": T_END})


def _answer_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        row
        for row in rows
        if row.get("event") == "message" and row.get("kind") not in {"tool_hint", "progress", "reasoning"}
    ]


@pytest.mark.asyncio
async def test_events_projection_keeps_buttons_and_prompt(harness: WebSocketChannel) -> None:
    """The persisted ask row reads back with buttons + button_prompt (chips)."""
    _seed_ask_turn(BUTTONS, PROMPT)
    try:
        body = await _get_thread(harness, "?projection=events")
    finally:
        await harness.stop()

    assert body.get("projection") == "events"
    (answer,) = _answer_rows(body["events"])
    assert answer["text"] == FALLBACK_TEXT
    assert answer["buttons"] == BUTTONS
    assert answer["button_prompt"] == PROMPT
    assert answer["turn_id"] == "turn-ask"


@pytest.mark.asyncio
async def test_legacy_messages_projection_keeps_buttons_and_prompt(harness: WebSocketChannel) -> None:
    """The legacy default replay keeps the fields under the wire names too."""
    _seed_ask_turn(BUTTONS, PROMPT)
    try:
        body = await _get_thread(harness)
    finally:
        await harness.stop()

    assert "events" not in body
    (answer,) = [m for m in body["messages"] if m.get("role") == "assistant" and m.get("kind") != "trace"]
    assert answer["content"] == FALLBACK_TEXT
    assert answer["buttons"] == BUTTONS
    assert answer["button_prompt"] == PROMPT


@pytest.mark.asyncio
async def test_malformed_buttons_are_dropped_row_by_row(harness: WebSocketChannel) -> None:
    """Invalid rows drop individually; valid ones survive; junk omits the key."""
    mixed = ["Blue", [1, 2], ["Blue", "Yellow"], [], ["ok"]]
    _seed_ask_turn(mixed, PROMPT)
    try:
        body = await _get_thread(harness, "?projection=events")
    finally:
        await harness.stop()

    (answer,) = _answer_rows(body["events"])
    # "Blue" (not a list), [1, 2] (not strings) and [] (empty) dropped;
    # the two valid rows survive.
    assert answer["buttons"] == [["Blue", "Yellow"], ["ok"]]
    assert answer["button_prompt"] == PROMPT


@pytest.mark.asyncio
async def test_fully_malformed_buttons_and_prompt_are_omitted(harness: WebSocketChannel) -> None:
    """A junk buttons shape and a junk prompt project with neither key."""
    _seed_ask_turn("Blue", 12345)
    try:
        body = await _get_thread(harness, "?projection=events")
    finally:
        await harness.stop()

    (answer,) = _answer_rows(body["events"])
    assert "buttons" not in answer
    assert "button_prompt" not in answer
    assert answer["text"] == FALLBACK_TEXT


@pytest.mark.asyncio
async def test_button_bounds_are_enforced(harness: WebSocketChannel) -> None:
    """More than 5 rows, more than 8 labels per row, or a >64-char label drop."""
    _seed_ask_turn([[str(i)] for i in range(10)], PROMPT)  # 10 rows > 5
    try:
        body = await _get_thread(harness, "?projection=events")
    finally:
        await harness.stop()
    (answer,) = _answer_rows(body["events"])
    # Only the first 5 rows survive the cap.
    assert answer["buttons"] == [[str(i)] for i in range(5)]

    append_transcript_object(
        SESSION_KEY,
        {"event": "message", "chat_id": CHAT, "text": "t", "buttons": [["a"] * 9], "created_at_ms": T_ANSWER + 3_000},
    )
    try:
        body = await _get_thread(harness, "?projection=events")
    finally:
        await harness.stop()
    answers = _answer_rows(body["events"])
    assert "buttons" not in answers[-1]  # 9 labels in one row > 8: key omitted

    append_transcript_object(
        SESSION_KEY,
        {"event": "message", "chat_id": CHAT, "text": "t", "buttons": [["x" * 65]], "created_at_ms": T_ANSWER + 4_000},
    )
    try:
        body = await _get_thread(harness, "?projection=events")
    finally:
        await harness.stop()
    answers = _answer_rows(body["events"])
    assert "buttons" not in answers[-1]  # 65-char label > 64: key omitted


@pytest.mark.asyncio
async def test_button_prompt_length_cap(harness: WebSocketChannel) -> None:
    """A prompt over 4,000 chars is omitted; exactly 4,000 survives."""
    _seed_ask_turn(BUTTONS, "p" * 4_001)
    try:
        body = await _get_thread(harness, "?projection=events")
    finally:
        await harness.stop()
    (answer,) = _answer_rows(body["events"])
    assert "button_prompt" not in answer

    append_transcript_object(
        SESSION_KEY,
        {"event": "message", "chat_id": CHAT, "text": "t", "buttons": BUTTONS,
         "button_prompt": "p" * 4_000, "created_at_ms": T_ANSWER + 5_000},
    )
    try:
        body = await _get_thread(harness, "?projection=events")
    finally:
        await harness.stop()
    answers = _answer_rows(body["events"])
    assert len(answers[-1]["button_prompt"]) == 4_000


@pytest.mark.asyncio
async def test_rows_without_buttons_project_unchanged(harness: WebSocketChannel) -> None:
    """A plain assistant row (no buttons ever) projects exactly as before."""
    append_transcript_object(SESSION_KEY, {"event": "user", "chat_id": CHAT, "text": "hello",
                                           "turn_id": "turn-plain", "turn_phase": "user",
                                           "created_at_ms": T_USER})
    append_transcript_object(SESSION_KEY, {"event": "message", "chat_id": CHAT, "text": "Hi there.",
                                           "turn_id": "turn-plain", "turn_phase": "answer",
                                           "created_at_ms": T_ANSWER})
    append_transcript_object(SESSION_KEY, {"event": "turn_end", "chat_id": CHAT, "turn_id": "turn-plain",
                                           "turn_phase": "complete", "created_at_ms": T_END})
    try:
        body = await _get_thread(harness, "?projection=events")
    finally:
        await harness.stop()

    (answer,) = _answer_rows(body["events"])
    assert answer == {
        "event": "message",
        "chat_id": CHAT,
        "projection_id": answer["projection_id"],
        "created_at_ms": T_ANSWER,
        "turn_id": "turn-plain",
        "turn_phase": "answer",
        "text": "Hi there.",
    }


# -- MIT-2369: ``ask_call_id`` rides the history row too --------------------


def _seed_ask_turn_with_call_id(call_id: Any) -> None:
    _seed_ask_turn(BUTTONS, PROMPT)  # an older question row, written without the id
    append_transcript_object(SESSION_KEY, {"event": "user", "chat_id": CHAT, "text": "again",
                                           "turn_id": "turn-ask-2", "turn_phase": "user",
                                           "created_at_ms": T_END + 1_000})
    append_transcript_object(SESSION_KEY, {"event": "message", "chat_id": CHAT, "text": FALLBACK_TEXT,
                                           "turn_id": "turn-ask-2", "turn_phase": "answer",
                                           "buttons": BUTTONS, "button_prompt": PROMPT,
                                           "ask_call_id": call_id, "created_at_ms": T_END + 2_000})
    append_transcript_object(SESSION_KEY, {"event": "turn_end", "chat_id": CHAT, "turn_id": "turn-ask-2",
                                           "turn_phase": "complete", "created_at_ms": T_END + 3_000})


@pytest.mark.asyncio
async def test_events_projection_keeps_ask_call_id(harness: WebSocketChannel) -> None:
    _seed_ask_turn_with_call_id("call_invented_1")
    try:
        body = await _get_thread(harness, "?projection=events")
    finally:
        await harness.stop()
    older, newer = _answer_rows(body["events"])
    assert "ask_call_id" not in older  # written without it: unchanged
    assert newer["ask_call_id"] == "call_invented_1"
    assert newer["buttons"] == BUTTONS


@pytest.mark.asyncio
async def test_legacy_messages_projection_keeps_ask_call_id(harness: WebSocketChannel) -> None:
    _seed_ask_turn_with_call_id("call_invented_1")
    try:
        body = await _get_thread(harness)
    finally:
        await harness.stop()
    older, newer = [m for m in body["messages"] if m.get("role") == "assistant" and m.get("kind") != "trace"]
    assert "ask_call_id" not in older
    assert newer["ask_call_id"] == "call_invented_1"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["", 7, ["call_x"], "c" * 257])
async def test_a_malformed_ask_call_id_is_omitted(harness: WebSocketChannel, bad: Any) -> None:
    _seed_ask_turn_with_call_id(bad)
    try:
        body = await _get_thread(harness, "?projection=events")
    finally:
        await harness.stop()
    assert all("ask_call_id" not in row for row in _answer_rows(body["events"]))


@pytest.mark.asyncio
async def test_the_live_question_frame_stores_its_ask_call_id(harness: WebSocketChannel) -> None:
    """The journal row the live path writes carries the frame's ``ask_call_id``."""
    from nanobot.bus.events import OutboundMessage
    from nanobot.session.ask_ledger import ASK_USER_CALL_ID_OUTBOUND_META

    try:
        await harness.send_projected_message(
            OutboundMessage(
                channel="websocket",
                chat_id=CHAT,
                content=PROMPT,
                buttons=BUTTONS,
                metadata={ASK_USER_CALL_ID_OUTBOUND_META: "call_invented_2", "webui_turn_id": "turn-live"},
            ),
            None,
        )
        body = await _get_thread(harness, "?projection=events")
    finally:
        await harness.stop()
    (row,) = _answer_rows(body["events"])
    assert row["ask_call_id"] == "call_invented_2"
    assert row["button_prompt"] == PROMPT
