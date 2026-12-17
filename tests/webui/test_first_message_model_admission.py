"""MIT-2407: the admission helper's own conditions, one at a time.

The channel already ignores the field for rooms and temporary chats, so the
end-to-end tests never reach these branches of the loop-side check. They are
pinned here directly: the loop must not rely on the channel having filtered.
"""

from __future__ import annotations

import dataclasses

import pytest

from nanobot.bus.events import INBOUND_META_FIRST_MESSAGE_CHAT_MODEL, InboundMessage
from nanobot.session.chat_model import CHAT_MODEL_METADATA_KEY
from nanobot.session.manager import Session, SessionPolicy
from nanobot.webui.first_message_model import admit_first_message_choice
from nanobot.webui.session_identity import webui_session_key

CHAT = "chat-1"
KEY = webui_session_key(CHAT)
CHOICE = {"model": "fast", "thinking": False}


def _message(**metadata: object) -> InboundMessage:
    return InboundMessage(
        channel="websocket",
        sender_id="owner",
        chat_id=CHAT,
        content="hello",
        metadata={INBOUND_META_FIRST_MESSAGE_CHAT_MODEL: dict(CHOICE), **metadata},
    )


def test_a_new_chats_user_turn_stores_the_choice_and_strips_the_key() -> None:
    session = Session(key=KEY)
    msg = _message()

    assert admit_first_message_choice(session, msg, KEY, user_turn=True) is True

    assert CHAT_MODEL_METADATA_KEY in session.metadata
    assert INBOUND_META_FIRST_MESSAGE_CHAT_MODEL not in msg.metadata


@pytest.mark.parametrize(
    "case",
    ["not_a_user_turn", "room_session", "room_message", "session_does_not_persist", "other_channel"],
)
def test_each_condition_alone_drops_the_choice(case: str) -> None:
    session = Session(key=KEY)
    msg = _message()
    user_turn = True
    if case == "not_a_user_turn":
        user_turn = False
    elif case == "room_session":
        session.metadata["shared_room"] = True
    elif case == "room_message":
        msg = _message(shared_room=True)
    elif case == "session_does_not_persist":
        session.policy = dataclasses.replace(SessionPolicy(), persist=False)
    elif case == "other_channel":
        msg = dataclasses.replace(msg, channel="telegram")

    assert admit_first_message_choice(session, msg, KEY, user_turn=user_turn) is False

    assert CHAT_MODEL_METADATA_KEY not in session.metadata
    assert INBOUND_META_FIRST_MESSAGE_CHAT_MODEL not in msg.metadata
