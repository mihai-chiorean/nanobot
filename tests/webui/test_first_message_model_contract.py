"""Generated contract fixture for a first message's model choice (MIT-2407).

``tests/webui/fixtures/first_message_model.json``, which the app copies
instead of handwritten samples. Each entry sends one ``message`` envelope
through the real WebSocket channel (its parser, durable inbox and ack
encoder) and records:

* ``envelope``: the frame as sent;
* ``frames``: every frame the socket got back (the ``message.ack``, or the
  ``error`` event for a frame without ``client_message_id``);
* ``after_accept``: the chat's stored choice and ``GET
  /api/webui/chat-model`` right after the ack, before the turn ran;
* ``after_turn``: the model the first turn sent, the stored choice and the
  GET answer after the turn.

A stored choice is ``"absent"`` when the session has none and ``null`` when
there is no session at all. ``_notes`` states the rules the app relies on.

The model list is the gateway's own fixture (``models.all_online``), edited
where a case needs a model that cannot think or cannot use tools.

The test fails when the committed fixture differs from what the code
produces now. To regenerate after an intended change, run::

    NANOBOT_REGEN_FIRST_MESSAGE_MODEL_FIXTURE=1 python -m pytest -q \
        tests/webui/test_first_message_model_contract.py

A run with the variable set writes the file and then fails on purpose; unset
it, re-run to confirm, then commit the fixture and copy it to the app.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from chat_model_route_support import isolated_gateway_registry
from first_message_model_support import (
    CHAT,
    SESSION_KEY,
    Process,
    events,
    frame,
    loaded_models_client,
    unavailable_models_client,
)

from nanobot.session import webui_turns as wth

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "first_message_model.json"
REGEN_ENV = "NANOBOT_REGEN_FIRST_MESSAGE_MODEL_FIXTURE"
NOTES = [
    "chat_model is applied only by the turn that creates the chat; GET answers the "
    "default until then, so show the chosen model optimistically until "
    "turn_model_updated arrives.",
    "Ignored without any ack change: the chat already has a session, a shared room, "
    "a temporary chat, unified-session routing.",
    "A frame with chat_model needs client_message_id; without one it is refused "
    "with invalid_request.",
    "A resend with the same client_message_id never changes the choice: the first "
    "accepted frame's chat_model (or its absence) wins, whatever the resend carries.",
    "rejected acks carry error (the POST error code) and detail (its sentence); "
    "nothing was stored, so the message can be sent again with the same id.",
]


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    for state in (
        wth._WEBSOCKET_ACTIVE_TURNS,
        wth._WEBSOCKET_TURN_WALL_STARTED_AT,
        wth._WEBSOCKET_TURN_IDS,
        wth._WEBSOCKET_TURN_OWNERS,
    ):
        state.clear()
    with isolated_gateway_registry(tmp_path / "data", monkeypatch):
        yield


def _edit(no_thinking: str | None = None, no_tools: str | None = None) -> Any:
    def edit(body: dict[str, Any]) -> None:
        for entry in body["data"]:
            if entry["id"] == no_thinking:
                entry["thinking"] = {"supported": False, "default": False}
            if entry["id"] == no_tools:
                entry["capabilities"]["tools"] = False

    return edit


async def _entry(
    workspace: Path,
    envelope: dict[str, Any],
    *,
    models: Any = "loaded",
    edit: Any = None,
    existing_chat: bool = False,
) -> dict[str, Any]:
    client = (
        unavailable_models_client()
        if models == "unavailable"
        else await loaded_models_client(edit=edit)
    )
    process = Process(workspace, client)
    if existing_chat:
        session = process.sessions.get_or_create(SESSION_KEY)
        session.add_message("user", "earlier")
        process.sessions.save(session)
    connection = await process.send(envelope)

    async def state() -> dict[str, Any]:
        record = process.session_record()
        stored = (
            None if record is None else record["metadata"].get("_ziggy_chat_model", "absent")
        )
        status, body = await process.get_chat_model()
        return {"stored": stored, "chat_model": {"status": status, "body": body}}

    after_accept = await state()
    await process.run_queued()
    return {
        "envelope": envelope,
        "frames": events(connection),
        "after_accept": after_accept,
        "after_turn": {"model_sent": process.models_sent(), **await state()},
    }


async def _generate(tmp_path: Path) -> str:
    cases: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
        ("accepted.model_and_thinking", frame(chat_model={"model": "fast", "thinking": False}), {}),
        ("accepted.model_only", frame(chat_model={"model": "code"}), {}),
        ("accepted.thinking_only", frame(chat_model={"thinking": False}), {}),
        ("accepted.model_null", frame(chat_model={"model": None}), {}),
        (
            "ignored.existing_chat",
            frame(chat_model={"model": "fast"}),
            {"existing_chat": True},
        ),
        ("rejected.unknown_model", frame(chat_model={"model": "not-a-model"}), {}),
        (
            "rejected.thinking_unsupported",
            frame(chat_model={"model": "fast", "thinking": True}),
            {"edit": _edit(no_thinking="fast")},
        ),
        (
            "rejected.model_incompatible",
            frame(chat_model={"model": "fast"}),
            {"edit": _edit(no_tools="fast")},
        ),
        (
            "rejected.models_unavailable",
            frame(chat_model={"model": "fast"}),
            {"models": "unavailable"},
        ),
        ("rejected.invalid_request_value", frame(chat_model={"thinking": "yes"}), {}),
        ("rejected.invalid_request_shape", frame(chat_model="fast"), {}),
        (
            "rejected.no_client_message_id",
            frame(client_message_id=None, chat_model={"model": "fast"}),
            {},
        ),
    ]
    fixtures: dict[str, Any] = {}
    for name, envelope, options in cases:
        fixtures[name] = await _entry(tmp_path / name, envelope, **options)
    document = {
        "_generated": (
            "Generated by tests/webui/test_first_message_model_contract.py "
            "from the gateway fixtures; do not edit."
        ),
        "_notes": NOTES,
        "fixtures": fixtures,
    }
    return json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


async def test_first_message_model_matches_committed_fixture(tmp_path: Path) -> None:
    generated = await _generate(tmp_path)
    if os.environ.get(REGEN_ENV) == "1":
        FIXTURE_PATH.write_text(generated, encoding="utf-8")
        pytest.fail(f"fixture regenerated at {FIXTURE_PATH}; unset {REGEN_ENV} and re-run")
    assert FIXTURE_PATH.is_file(), f"missing fixture; regenerate with {REGEN_ENV}=1"
    assert FIXTURE_PATH.read_text(encoding="utf-8") == generated, (
        f"{FIXTURE_PATH.name} is stale: regenerate with {REGEN_ENV}=1 and update the app's copy."
    )


async def test_the_fixture_covers_each_case(tmp_path: Path) -> None:
    fixtures = json.loads(await _generate(tmp_path))["fixtures"]

    def ack(name: str) -> dict[str, Any]:
        (only,) = fixtures[name]["frames"]
        assert only["event"] == "message.ack"
        return only

    for name in (
        "accepted.model_and_thinking",
        "accepted.model_only",
        "accepted.thinking_only",
        "accepted.model_null",
        "ignored.existing_chat",
    ):
        assert ack(name)["status"] == "accepted", name
        assert "error" not in ack(name)
    chosen = fixtures["accepted.model_and_thinking"]
    assert chosen["after_accept"]["chat_model"]["body"]["model"] is None
    assert chosen["after_turn"]["stored"] == {"model": "fast", "thinking": False}
    assert chosen["after_turn"]["model_sent"] == ["fast"]
    assert fixtures["accepted.model_null"]["after_turn"]["stored"] == "absent"
    assert fixtures["ignored.existing_chat"]["after_turn"]["stored"] == "absent"
    assert fixtures["ignored.existing_chat"]["after_turn"]["model_sent"] == ["chat"]
    codes = {
        name: ack(name)["error"]
        for name in fixtures
        if name.startswith("rejected.") and name != "rejected.no_client_message_id"
    }
    assert codes == {
        "rejected.unknown_model": "unknown_model",
        "rejected.thinking_unsupported": "thinking_unsupported",
        "rejected.model_incompatible": "model_incompatible",
        "rejected.models_unavailable": "models_unavailable",
        "rejected.invalid_request_value": "invalid_request",
        "rejected.invalid_request_shape": "invalid_request",
    }
    for name in codes:
        entry = fixtures[name]
        assert ack(name)["status"] == "rejected"
        assert ack(name)["chat_id"] == CHAT
        assert entry["after_turn"]["stored"] is None, name
        assert entry["after_turn"]["model_sent"] == [], name
        assert entry["after_turn"]["chat_model"]["status"] == 404, name
    (error,) = fixtures["rejected.no_client_message_id"]["frames"]
    assert (error["event"], error["error"]) == ("error", "invalid_request")
    assert fixtures["rejected.no_client_message_id"]["after_turn"]["stored"] is None
