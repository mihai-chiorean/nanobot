"""A new chat's model choice, carried by its first message (MIT-2407).

A chat has no session until its first message, so ``POST
/api/webui/chat-model`` cannot set its model before then (404
``chat_not_found``). Instead the WebSocket ``message`` envelope may carry::

    "chat_model": {"model": "<gateway id>" | null, "thinking": true | false | null}

with the POST body's key semantics: a missing key keeps that part, null
clears it. ``"chat_model": null`` is the same as no field.

When it applies:

* Only to a message that creates the chat's session: no stored session
  exists when the message is checked. For an existing chat the field is
  ignored (the POST route changes an existing chat), and so it is in a
  shared room (rooms always use the default model) and in a temporary chat.
* The choice is checked exactly as the POST route checks it
  (``parse_choice`` and ``apply_choice`` over the same cached model list). A
  refused choice refuses the whole message: ``message.ack`` with ``status``
  ``rejected``, ``error`` the POST error code and ``detail`` its sentence.
  Nothing is stored, no receipt is left open and no turn runs.

How it stays durable: the checked choice, in its stored form
(``chat_model_metadata_value``), rides in the inbound message metadata under
``FIRST_MESSAGE_CHAT_MODEL_META``, which is minted only here, after the
check. That metadata is what the durable chat inbox stores with the receipt,
so the choice is on disk from the moment the message is accepted. It is
written into the session (``apply_first_message_choice``) before the message
is published, both on the live path and when the start-up inbox sweep
redelivers an unfinished receipt, and the key is removed from the published
message. Applying writes the choice only when the session has no
``CHAT_MODEL_METADATA_KEY`` yet, so a redelivery after the choice was stored,
or after the owner changed it with the POST route, changes nothing.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, cast

from loguru import logger

from nanobot.session.chat_model import (
    CHAT_MODEL_METADATA_KEY,
    chat_model_metadata_value,
)
from nanobot.webui.chat_model_api import (
    _UNSET,  # pyright: ignore[reportPrivateUsage]
    ChatModelError,
    apply_choice,
    parse_choice,
)

if TYPE_CHECKING:
    from nanobot.session.manager import SessionManager

FIRST_MESSAGE_CHAT_MODEL_FIELD = "chat_model"
"""The optional ``message`` envelope field."""

FIRST_MESSAGE_CHAT_MODEL_META = "_ziggy_first_message_chat_model"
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


def apply_first_message_choice(
    sessions: SessionManager,
    session_key: str,
    value: dict[str, Any],
) -> bool:
    """Store a first message's checked choice; True when it was written.

    Written durably (fsync) and only when the session holds no choice key yet,
    so applying the same message twice, or after the owner's own change,
    is a no-op. Creates the session when it does not exist.
    """
    with sessions.locked_session_files():
        record = sessions.read_session_metadata(session_key)
        if record is None:
            session = sessions.get_or_create(session_key)
            if CHAT_MODEL_METADATA_KEY in session.metadata:
                return False
            session.metadata[CHAT_MODEL_METADATA_KEY] = dict(value)
            sessions.save(session, fsync=True)
            return True
        written = False

        def merge(current: dict[str, Any]) -> dict[str, Any]:
            nonlocal written
            if CHAT_MODEL_METADATA_KEY in current:
                return {}
            written = True
            return {CHAT_MODEL_METADATA_KEY: dict(value)}

        sessions.merge_session_metadata(session_key, merge, fsync=True)
        return written


def pop_first_message_choice(metadata: dict[str, Any]) -> dict[str, Any] | None:
    """Remove the carried choice from inbound ``metadata`` and return it."""
    value = metadata.pop(FIRST_MESSAGE_CHAT_MODEL_META, None)
    return cast(dict[str, Any], value) if isinstance(value, dict) else None
