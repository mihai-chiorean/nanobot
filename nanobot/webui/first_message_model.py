"""A new chat's model choice, carried by its first message (MIT-2407).

A chat has no session until its first message, so ``POST
/api/webui/chat-model`` cannot set its model before then (404
``chat_not_found``). Instead the WebSocket ``message`` envelope may carry::

    "chat_model": {"model": "<gateway id>" | null, "thinking": true | false | null}

with the POST body's key semantics: a missing key keeps that part, null
clears it. ``"chat_model": null`` is the same as no field.

Channel side (``WebUICommandRouter._dispatch_message``):

* The field is ignored when the chat already has a stored session (the POST
  route changes an existing chat), in a shared room (rooms always use the
  default model) and in a temporary chat.
* Otherwise it is checked exactly as the POST route checks it
  (``parse_choice`` and ``apply_choice`` over the same cached model list),
  and it needs a ``client_message_id``: without a durable receipt the choice
  could not survive a restart. A refused choice refuses the whole message:
  ``message.ack`` with ``status`` ``rejected``, ``error`` the POST error code
  and ``detail`` its sentence. Nothing is stored and no turn runs.
* The checked choice, in its stored form (``chat_model_metadata_value``),
  rides in the server-built inbound metadata under
  ``FIRST_MESSAGE_CHAT_MODEL_META``. The durable chat inbox stores it with the
  receipt, and the start-up sweep republishes the receipt as stored, so the
  choice survives a kill at any point before the turn. When a resend claims an
  existing receipt, the receipt's choice is used, whatever the resend carries.

Loop side (``admit_first_message_choice``, called from turn admission): the
agent loop, the only writer of the session, pops the key from the message and
stores the choice in ``session.metadata`` only when this turn creates the
chat's conversation (see the function), so it is saved by the turn's own first
save together with the first user row. In every other case the key is
dropped. The key never reaches history, follow-up journals, continuations,
frames or session metadata.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, cast

from loguru import logger

from nanobot.bus.events import INBOUND_META_FIRST_MESSAGE_CHAT_MODEL
from nanobot.session.chat_model import (
    CHAT_MODEL_METADATA_KEY,
    chat_model_from_metadata,
    chat_model_metadata_value,
)
from nanobot.webui.chat_model_api import (
    _UNSET,  # pyright: ignore[reportPrivateUsage]
    ChatModelError,
    apply_choice,
    parse_choice,
)
from nanobot.webui.session_identity import webui_session_key

if TYPE_CHECKING:
    from nanobot.bus.events import InboundMessage
    from nanobot.session.manager import Session

FIRST_MESSAGE_CHAT_MODEL_FIELD = "chat_model"
"""The optional ``message`` envelope field."""

FIRST_MESSAGE_CHAT_MODEL_META = INBOUND_META_FIRST_MESSAGE_CHAT_MODEL
"""Inbound metadata key for a checked choice; server-minted, never from a client."""


def parse_first_message_choice(raw: object) -> tuple[object, object] | None:
    """The envelope's ``chat_model`` as ``(model, thinking)``, or None when absent.

    Raises ``ChatModelError`` ``invalid_request`` for a malformed object.
    """
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ChatModelError(400, "invalid_request", "chat_model must be an object or null.")
    return parse_choice(cast(Mapping[str, Any], raw))


async def check_first_message_choice(
    model: object,
    thinking: object,
    models_client: Callable[[], Any] | None,
) -> dict[str, Any] | None:
    """Check a new chat's choice like the POST route; return its stored form.

    None when there is nothing to store (no keys, or only nulls). Raises
    ``ChatModelError`` with the POST route's code and sentence.
    """
    if model is _UNSET and thinking is _UNSET:
        return None
    client = models_client() if models_client is not None else None
    models = None
    if client is not None:
        try:
            result = await client.get()
        except Exception as exc:  # the client never raises; belt and braces
            logger.warning("first message chat model: {}", type(exc).__name__)
            result = client.snapshot()
        models = result.models
    return chat_model_metadata_value(apply_choice(None, model, thinking, models))


def strip_first_message_choice(metadata: dict[str, Any]) -> object:
    """Remove the carried choice from inbound ``metadata``; return what was there."""
    return metadata.pop(FIRST_MESSAGE_CHAT_MODEL_META, None)


def admit_first_message_choice(
    session: Session,
    msg: InboundMessage,
    session_key: str,
    *,
    user_turn: bool,
) -> bool:
    """At turn admission: strip the carried choice; store it if this turn creates the chat.

    Called by the agent loop under the session's lock, after the session is
    loaded and before the turn picks its model. The choice is stored in
    ``session.metadata`` (and saved by the turn's own next save) only when
    all of these hold:

    * a user turn of the WebSocket chat in its own session
      (``webui_session_key(chat_id)``; not unified routing, a temporary chat or a
      shared room);
    * the session holds no message rows: no turn of this chat has been
      admitted before. The channel stores only a scope-only record at accept
      time (``WebUIWorkspaceController.persist_scope``), never a row;
    * the session has no ``CHAT_MODEL_METADATA_KEY`` (so a choice the owner
      set with the POST route after the message was accepted wins);
    * the session persists.

    Returns True when the choice was stored. Every other case drops it.
    """
    value = strip_first_message_choice(msg.metadata)
    if not isinstance(value, dict) or not user_turn:
        return False
    if (
        msg.channel != "websocket"
        or session_key != webui_session_key(msg.chat_id)
        or msg.metadata.get("shared_room") is True
        or session.metadata.get("shared_room") is True
        or not session.policy.persist
        or session.messages
        or CHAT_MODEL_METADATA_KEY in session.metadata
    ):
        return False
    choice = chat_model_from_metadata({CHAT_MODEL_METADATA_KEY: value})
    if choice is None:
        return False
    session.metadata[CHAT_MODEL_METADATA_KEY] = chat_model_metadata_value(choice)
    return True
