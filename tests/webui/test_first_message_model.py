"""The first message of a new chat can carry its model choice (MIT-2407).

Frames go through the real WebSocket channel, its durable chat inbox and the
session manager; accepted messages run through a real ``AgentLoop`` whose
provider is an inference gateway, so each test reads which model the turn
sent. See ``nanobot.webui.first_message_model``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from chat_model_route_support import isolated_gateway_registry
from first_message_model_support import (
    ABSENT,
    CHAT,
    CLIENT_MESSAGE_ID,
    GATEWAY_FIXTURES,
    SESSION_KEY,
    Process,
    acks,
    events,
    frame,
    loaded_models_client,
    models_client,
    unavailable_models_client,
)

from nanobot.session import webui_turns as wth
from nanobot.session.chat_model import CHAT_MODEL_METADATA_KEY
from nanobot.webui import inbound_commands
from nanobot.webui.first_message_model import FIRST_MESSAGE_CHAT_MODEL_META

OTHER_ID = "0b6f7a8e-1c2d-4e3f-9a4b-5c6d7e8f9a0b"


class _Killed(BaseException):
    """The process dies here: nothing after this point runs."""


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


async def _process(tmp_path: Path, **list_edits: str) -> Process:
    def edit(body: dict[str, Any]) -> None:
        for entry in body["data"]:
            if entry["id"] == list_edits.get("no_thinking"):
                entry["thinking"] = {"supported": False, "default": False}
            if entry["id"] == list_edits.get("no_tools"):
                entry["capabilities"]["tools"] = False

    return Process(tmp_path / "ws", await loaded_models_client(edit=edit))


def _accepted(connection: Any) -> bool:
    return [ack["status"] for ack in acks(connection)] == ["accepted"]


# -- A new chat with a valid choice ------------------------------------------------


@pytest.mark.parametrize(
    ("chat_model", "stored", "sent"),
    [
        ({"model": "fast", "thinking": False}, {"model": "fast", "thinking": False}, "fast"),
        ({"model": "code"}, {"model": "code", "thinking": None}, "code"),
        # Thinking only: the default model, thinking off.
        ({"thinking": False}, {"model": None, "thinking": False}, "chat"),
        # A null clears; on a new chat there is nothing to store.
        ({"model": None}, ABSENT, "chat"),
        ({"model": None, "thinking": None}, ABSENT, "chat"),
        ({}, ABSENT, "chat"),
        (None, ABSENT, "chat"),
    ],
)
async def test_a_new_chats_first_message_stores_its_choice_and_its_turn_uses_it(
    tmp_path: Path,
    chat_model: Any,
    stored: Any,
    sent: str,
) -> None:
    process = await _process(tmp_path)

    connection = await process.send(frame(chat_model=chat_model))

    assert _accepted(connection), events(connection)
    assert process.stored_choice() == stored
    await process.run_queued()
    assert process.models_sent() == [sent]
    status, body = await process.get_chat_model()
    assert status == 200
    expected = stored if stored != ABSENT else {"model": None, "thinking": None}
    assert (body["model"], body["thinking"]) == (expected["model"], expected["thinking"])
    assert body["effective"]["model"] == sent


async def test_the_first_turn_with_thinking_off_sends_no_reasoning(tmp_path: Path) -> None:
    process = await _process(tmp_path)

    await process.send(frame(chat_model={"model": "code", "thinking": False}))
    await process.run_queued()

    assert process.models_sent() == ["code"]
    assert process.provider.calls[0].get("reasoning_effort") == "none"


async def test_the_stored_form_is_the_post_routes(tmp_path: Path) -> None:
    """A case-folded id is stored by its listed id, as the POST stores it."""
    process = await _process(tmp_path)

    await process.send(frame(chat_model={"model": "FAST"}))

    assert process.stored_choice() == {"model": "fast", "thinking": None}


async def test_the_choice_never_reaches_the_published_message(tmp_path: Path) -> None:
    process = await _process(tmp_path)

    await process.send(frame(chat_model={"model": "fast"}))

    msg = await process.bus.consume_inbound()
    assert FIRST_MESSAGE_CHAT_MODEL_META not in msg.metadata
    assert CHAT_MODEL_METADATA_KEY not in msg.metadata
    # The receipt holds it until the message is done.
    (receipt,) = process.receipts()
    assert receipt["metadata"][FIRST_MESSAGE_CHAT_MODEL_META] == {
        "model": "fast",
        "thinking": None,
    }


async def test_a_frame_without_client_message_id_also_carries_it(tmp_path: Path) -> None:
    process = await _process(tmp_path)

    connection = await process.send(
        frame(client_message_id=None, chat_model={"model": "fast"})
    )

    assert acks(connection) == []
    assert process.stored_choice() == {"model": "fast", "thinking": None}
    await process.run_queued()
    assert process.models_sent() == ["fast"]


# -- Refusals ----------------------------------------------------------------------


REFUSALS = [
    ("unknown_model", {"model": "not-a-model"}, {}, "That model is not in the model list."),
    (
        "thinking_unsupported",
        {"model": "fast", "thinking": True},
        {"no_thinking": "fast"},
        "This model cannot switch thinking on or off.",
    ),
    (
        "thinking_unsupported",
        {"thinking": True},
        {"no_thinking": "chat"},
        "This model cannot switch thinking on or off.",
    ),
    (
        "model_incompatible",
        {"model": "fast"},
        {"no_tools": "fast"},
        "This model cannot use tools, which every chat turn needs.",
    ),
    ("invalid_request", {"thinking": "yes"}, {}, "thinking must be true, false or null."),
    ("invalid_request", {"model": ""}, {}, "model must be a model id or null."),
    ("invalid_request", {"model": 5}, {}, "model must be a model id or null."),
    ("invalid_request", {"model": "two words"}, {}, "model must be a model id or null."),
    ("invalid_request", {"model": "x" * 129}, {}, "model must be a model id or null."),
    ("invalid_request", "fast", {}, "chat_model must be an object or null."),
    ("invalid_request", ["fast"], {}, "chat_model must be an object or null."),
    ("invalid_request", True, {}, "chat_model must be an object or null."),
    ("invalid_request", 3, {}, "chat_model must be an object or null."),
]


def _assert_nothing_left(process: Process) -> None:
    assert process.session_record() is None
    assert not (process.sessions.sessions_dir / "websocket_chat_new_1.jsonl").exists()
    assert process.receipts() == []
    assert process.bus.inbound.qsize() == 0


@pytest.mark.parametrize(("code", "chat_model", "list_edits", "sentence"), REFUSALS)
async def test_a_refused_choice_refuses_the_message_and_leaves_nothing(
    tmp_path: Path,
    code: str,
    chat_model: Any,
    list_edits: dict[str, str],
    sentence: str,
) -> None:
    process = await _process(tmp_path, **list_edits)

    connection = await process.send(frame(chat_model=chat_model))

    assert events(connection) == [
        {
            "event": "message.ack",
            "chat_id": CHAT,
            "client_message_id": CLIENT_MESSAGE_ID,
            "status": "rejected",
            "detail": sentence,
            "error": code,
        }
    ]
    _assert_nothing_left(process)
    await process.run_queued()
    assert process.provider.calls == []
    status, body = await process.get_chat_model()
    assert (status, body["error"]) == (404, "chat_not_found")


async def test_no_model_list_refuses_with_models_unavailable(tmp_path: Path) -> None:
    process = Process(tmp_path / "ws", unavailable_models_client())

    connection = await process.send(frame(chat_model={"model": "fast"}))

    assert acks(connection) == [
        {
            "event": "message.ack",
            "chat_id": CHAT,
            "client_message_id": CLIENT_MESSAGE_ID,
            "status": "rejected",
            "detail": "The model list is not available right now, so the choice cannot be checked.",
            "error": "models_unavailable",
        }
    ]
    _assert_nothing_left(process)


async def test_a_gateway_list_that_went_away_still_checks_against_the_last_good_one(
    tmp_path: Path,
) -> None:
    """Like the POST: the client's cached list is used when the gateway fails."""
    answers = [json.dumps(GATEWAY_FIXTURES["models.all_online"]["response"]).encode()]

    def handle(request: httpx.Request) -> httpx.Response:
        if answers:
            return httpx.Response(200, content=answers.pop())
        raise httpx.ConnectError("refused", request=request)

    client = models_client(handle)
    assert (await client.get()).source == "live"
    process = Process(tmp_path / "ws", client)

    connection = await process.send(frame(chat_model={"model": "fast"}))

    assert _accepted(connection)
    assert process.stored_choice() == {"model": "fast", "thinking": None}


async def test_no_gateway_refuses_a_choice_but_not_a_null_one(tmp_path: Path) -> None:
    process = Process(tmp_path / "ws", None)

    refused = await process.send(frame(chat_model={"model": "fast"}))
    accepted = await process.send(
        frame(client_message_id=OTHER_ID, chat_model={"model": None})
    )

    assert [ack.get("error") for ack in acks(refused)] == ["models_unavailable"]
    assert _accepted(accepted)


async def test_a_refusal_without_client_message_id_is_an_error_event(tmp_path: Path) -> None:
    process = await _process(tmp_path)

    connection = await process.send(
        frame(client_message_id=None, chat_model={"model": "not-a-model"})
    )

    assert events(connection) == [
        {
            "event": "error",
            "detail": "unknown_model",
            "message": "That model is not in the model list.",
            "error": "unknown_model",
            "chat_id": CHAT,
        }
    ]
    _assert_nothing_left(process)


async def test_a_refused_first_message_can_be_sent_again_with_a_good_choice(
    tmp_path: Path,
) -> None:
    process = await _process(tmp_path)

    refused = await process.send(frame(chat_model={"model": "not-a-model"}))
    retried = await process.send(frame(chat_model={"model": "fast"}))

    assert [ack["status"] for ack in acks(refused)] == ["rejected"]
    assert _accepted(retried)
    await process.run_queued()
    assert process.models_sent() == ["fast"]


# -- When the field is ignored -----------------------------------------------------


@pytest.mark.parametrize("chat_model", [{"model": "fast"}, {"model": "not-a-model"}, "junk"])
async def test_an_existing_chat_ignores_the_field(tmp_path: Path, chat_model: Any) -> None:
    process = await _process(tmp_path)
    session = process.sessions.get_or_create(SESSION_KEY)
    session.add_message("user", "earlier")
    process.sessions.save(session)

    connection = await process.send(frame(chat_model=chat_model))

    assert _accepted(connection)
    assert process.stored_choice() == ABSENT
    await process.run_queued()
    assert process.models_sent() == ["chat"]


async def test_an_existing_chats_choice_is_not_replaced(tmp_path: Path) -> None:
    process = await _process(tmp_path)
    session = process.sessions.get_or_create(SESSION_KEY)
    session.metadata[CHAT_MODEL_METADATA_KEY] = {"model": "code", "thinking": None}
    process.sessions.save(session)

    connection = await process.send(frame(chat_model={"model": "fast"}))

    assert _accepted(connection)
    assert process.stored_choice() == {"model": "code", "thinking": None}
    await process.run_queued()
    assert process.models_sent() == ["code"]


async def test_a_room_ignores_the_field(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A shared room always uses the default, even for its first message."""
    process = await _process(tmp_path)
    room = {"shared_room": True, "room_id": "room_" + "a" * 32}
    monkeypatch.setattr(
        process.channel,
        "room_turn_metadata",
        lambda connection, chat_id: dict(room) if chat_id == CHAT else {},
    )

    connection = await process.send(frame(chat_model={"model": "not-a-model"}))

    assert _accepted(connection)
    record = process.session_record()
    assert record is None or CHAT_MODEL_METADATA_KEY not in record["metadata"]
    msg = await process.bus.consume_inbound()
    assert FIRST_MESSAGE_CHAT_MODEL_META not in msg.metadata


@pytest.mark.parametrize(
    "smuggled",
    [
        {CHAT_MODEL_METADATA_KEY: {"model": "fast", "thinking": True}},
        {FIRST_MESSAGE_CHAT_MODEL_META: {"model": "fast", "thinking": True}},
        {"metadata": {CHAT_MODEL_METADATA_KEY: {"model": "fast"}}},
        {"metadata": {FIRST_MESSAGE_CHAT_MODEL_META: {"model": "fast"}}},
        {"model": "fast"},
    ],
)
async def test_no_other_key_carries_a_choice(tmp_path: Path, smuggled: dict[str, Any]) -> None:
    process = await _process(tmp_path)

    connection = await process.send(frame(**smuggled))

    assert _accepted(connection)
    assert process.stored_choice() == ABSENT
    (receipt,) = process.receipts()
    assert FIRST_MESSAGE_CHAT_MODEL_META not in receipt["metadata"]
    await process.run_queued()
    assert process.models_sent() == ["chat"]


# -- Resends -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "resend_fields",
    [
        {"chat_model": {"model": "fast"}},
        {},
        {"chat_model": {"model": "code"}},
        {"chat_model": {"model": "not-a-model"}},
    ],
)
async def test_a_resend_is_a_duplicate_with_or_without_the_field(
    tmp_path: Path,
    resend_fields: dict[str, Any],
) -> None:
    process = await _process(tmp_path)

    first = await process.send(frame(chat_model={"model": "fast"}))
    resend = await process.send(frame(**resend_fields))

    assert _accepted(first)
    assert [ack["status"] for ack in acks(resend)] == ["duplicate"]
    assert process.bus.inbound.qsize() == 1
    assert process.stored_choice() == {"model": "fast", "thinking": None}
    await process.run_queued()
    assert process.models_sent() == ["fast"]


async def test_a_resend_without_the_field_after_the_turn_is_a_duplicate(tmp_path: Path) -> None:
    process = await _process(tmp_path)

    await process.send(frame(chat_model={"model": "fast"}))
    await process.run_queued()
    resend = await process.send(frame())

    assert [ack["status"] for ack in acks(resend)] == ["duplicate"]
    assert process.models_sent() == ["fast"]


# -- A kill between accept and the first turn --------------------------------------


async def _kill_old_process(
    tmp_path: Path,
    where: str,
) -> Process:
    """Accept a first message, then die at ``where`` before its turn starts."""
    old = await _process(tmp_path)

    async def no_release(chat_id: str, client_message_id: str) -> None:
        return None  # a dead process releases nothing

    def die(*args: Any, **kwargs: Any) -> None:
        raise _Killed

    async def die_async(msg: Any) -> None:
        raise _Killed

    # A private patch context: the suite's own isolation patches must stay.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(old.channel._commands, "_release_client_message", no_release)
        if where == "before_session_write":
            patch.setattr(inbound_commands, "apply_first_message_choice", die)
        else:
            patch.setattr(old.channel, "webui_publish_message", die_async)
        with pytest.raises(_Killed):
            await old.send(
                frame("first question", chat_model={"model": "fast", "thinking": False})
            )
    # Durably held: the open receipt, and (after the write) the session.
    (receipt,) = old.receipts()
    assert receipt["state"] == "enqueued"
    assert receipt["metadata"][FIRST_MESSAGE_CHAT_MODEL_META] == {
        "model": "fast",
        "thinking": False,
    }
    if where == "before_session_write":
        assert old.session_record() is None
    else:
        assert old.stored_choice() == {"model": "fast", "thinking": False}
    assert old.provider.calls == []
    return old


@pytest.mark.parametrize("where", ["before_session_write", "before_publish"])
async def test_a_kill_before_the_first_turn_keeps_the_choice_and_runs_once(
    tmp_path: Path,
    where: str,
) -> None:
    await _kill_old_process(tmp_path, where)

    new = Process(tmp_path / "ws", await loaded_models_client())
    try:
        await new.start_up()
        await new.settle()
        assert new.models_sent() == ["fast"]
        assert new.provider.calls[0].get("reasoning_effort") == "none"
        assert new.user_texts()[0].count("first question") == 1
        assert new.stored_choice() == {"model": "fast", "thinking": False}
        status, body = await new.get_chat_model()
        assert (status, body["model"], body["thinking"]) == (200, "fast", False)
        assert [r["state"] for r in new.receipts()] == ["processed"]
        # A client resend after the restart is a duplicate.
        resend = await new.send(frame("first question", chat_model={"model": "fast"}))
        assert [ack["status"] for ack in acks(resend)] == ["duplicate"]
        await new.settle()
        assert len(new.provider.calls) == 1
    finally:
        await new.stop()

    # One more restart: nothing is redelivered and nothing changes.
    again = Process(tmp_path / "ws", await loaded_models_client())
    try:
        await again.start_up()
        await again.settle()
        assert again.provider.calls == []
        assert again.stored_choice() == {"model": "fast", "thinking": False}
    finally:
        await again.stop()


async def test_a_redelivery_does_not_overwrite_a_later_change(tmp_path: Path) -> None:
    """Exactly once: once the session holds a choice, a redelivery keeps it."""
    old = await _kill_old_process(tmp_path, "before_publish")
    old.sessions.update_session_metadata(
        SESSION_KEY,
        {CHAT_MODEL_METADATA_KEY: {"model": "code", "thinking": None}},
        fsync=True,
    )

    new = Process(tmp_path / "ws", await loaded_models_client())
    try:
        await new.start_up()
        await new.settle()
        assert new.models_sent() == ["code"]
        assert new.stored_choice() == {"model": "code", "thinking": None}
    finally:
        await new.stop()


async def test_the_redelivered_message_carries_no_choice_key(tmp_path: Path) -> None:
    await _kill_old_process(tmp_path, "before_session_write")
    new = Process(tmp_path / "ws", await loaded_models_client())

    await new.recovery.scan()
    await new.channel._recover_chat_inbox()  # pyright: ignore[reportPrivateUsage]

    msg = await new.bus.consume_inbound()
    assert FIRST_MESSAGE_CHAT_MODEL_META not in msg.metadata
    assert new.stored_choice() == {"model": "fast", "thinking": False}

