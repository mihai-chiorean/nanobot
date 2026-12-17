"""Payloads for ``GET`` and ``POST /api/webui/chat-model``: one chat's model.

Behind an inference gateway the owner can pick, per chat, which gateway model
answers and whether it thinks first (``nanobot.session.chat_model``). Both
methods answer with the chat's stored choice and what its next turn will use::

    {
      "chat_id": "<id>",
      "model": "<stored gateway id>" | null,
      "thinking": true | false | null,
      "effective": {
        "model": "<id the next turn sends>" | null,
        "thinking": true | false | null,
        "reason": null | "default" | "session_preset" | "model_removed" | "room_chat"
      },
      "settable": true | false
    }

``effective.thinking`` is whether the model will think, when the list says
(null when unknown). ``settable`` is false for a shared-room chat, which
always runs on the default. ``session_preset``: the chat has its own model
preset and no chosen model, so it keeps the preset (``effective.model`` is
null here; the preset names the model).

``POST`` takes ``{"chat_id": ..., "model": <id> | null, "thinking": <bool> | null}``.
A null clears that part of the choice; a missing key leaves it as it is.
Errors are JSON ``{"error": "<code>", "message": "<sentence>"}``:
400 ``invalid_request``, 400 ``unknown_model``, 400 ``thinking_unsupported``,
400 ``model_incompatible`` (the list says the model cannot take tool
definitions, which every agent turn sends), 404 ``chat_not_found``, 409 ``room_chat`` and 503 ``models_unavailable`` (a
choice was sent but no model list was ever fetched, so it cannot be checked).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, cast

from nanobot.providers.gateway_models import default_model_id
from nanobot.session.chat_model import (
    REASON_DEFAULT,
    ChatModelChoice,
    Scope,
    find_entry,
    resolve_chat_model,
    thinking_supported,
)

CHAT_MODEL_PATH = "/api/webui/chat-model"
MAX_BODY_BYTES = 4096
MODEL_ID_MAX_BYTES = 128

REASON_SESSION_PRESET = "session_preset"

_UNSET = object()


def _tools_supported(entry: Mapping[str, Any]) -> bool:
    capabilities = entry.get("capabilities")
    if not isinstance(capabilities, Mapping):
        return True
    return cast(Mapping[str, Any], capabilities).get("tools") is not False


class ChatModelError(Exception):
    """A refused request: HTTP status, stable code and one plain sentence."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message

    def body(self) -> dict[str, str]:
        return {"error": self.code, "message": self.message}


def chat_model_payload(
    chat_id: str,
    choice: ChatModelChoice | None,
    models: Sequence[Mapping[str, Any]] | None,
    *,
    configured_model: str | None,
    room: bool,
    model_preset: str | None = None,
) -> dict[str, Any]:
    """The route's answer for one chat (both methods)."""
    resolution = resolve_chat_model(
        choice,
        models,
        configured_model=None if model_preset else configured_model,
        scope=Scope.ROOM if room else Scope.INTERACTIVE,
        keep_configured=model_preset is not None,
    )
    reason = resolution.reason
    if model_preset is not None and reason == REASON_DEFAULT:
        reason = REASON_SESSION_PRESET
    return {
        "chat_id": chat_id,
        "model": choice.model if choice is not None else None,
        "thinking": choice.thinking if choice is not None else None,
        "effective": {
            "model": resolution.model,
            "thinking": resolution.effective_thinking,
            "reason": reason,
        },
        "settable": not room,
    }


def _model_id(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value.encode("utf-8", errors="replace")) > MODEL_ID_MAX_BYTES
        or any(not ch.isprintable() or ch.isspace() for ch in value)
    ):
        raise ChatModelError(400, "invalid_request", "model must be a model id or null.")
    return value


def parse_set_body(body: object) -> tuple[str, object, object]:
    """Split a POST body into chat id, model and thinking (``_UNSET`` if absent)."""
    if not isinstance(body, Mapping):
        raise ChatModelError(400, "invalid_request", "The body must be a JSON object.")
    data = cast(Mapping[str, Any], body)
    chat_id = data.get("chat_id")
    if not isinstance(chat_id, str) or not chat_id:
        raise ChatModelError(400, "invalid_request", "chat_id is required.")
    model, thinking = parse_choice(data)
    return chat_id, model, thinking


def parse_choice(data: Mapping[str, Any]) -> tuple[object, object]:
    """The ``model`` and ``thinking`` keys of a choice (``_UNSET`` if absent).

    Shared by the POST body and a first message's ``chat_model`` object
    (``nanobot.webui.first_message_model``), so both read keys the same way.
    """
    model: object = _UNSET
    if "model" in data:
        model = None if data["model"] is None else _model_id(data["model"])
    thinking: object = _UNSET
    if "thinking" in data:
        thinking = data["thinking"]
        if thinking is not None and not isinstance(thinking, bool):
            raise ChatModelError(400, "invalid_request", "thinking must be true, false or null.")
    return model, thinking


def apply_choice(
    current: ChatModelChoice | None,
    model: object,
    thinking: object,
    models: Sequence[Mapping[str, Any]] | None,
) -> ChatModelChoice:
    """Validate a POST against the model list and return the new choice.

    ``model`` and ``thinking`` are the parsed values, or ``_UNSET`` to keep
    the current part. A model must be in the list (stored by its listed id).
    Thinking on or off must be supported by the model it applies to (the
    chosen one, else the list's default). When only the model changes and the
    new one cannot think, a stored thinking choice is dropped.
    """
    listed = tuple(models or ())
    new_model = (current.model if current else None) if model is _UNSET else cast(str | None, model)
    new_thinking = (
        (current.thinking if current else None)
        if thinking is _UNSET
        else cast(bool | None, thinking)
    )
    needs_list = (model is not _UNSET and model is not None) or (
        thinking is not _UNSET and thinking is not None
    )
    if needs_list and not listed:
        raise ChatModelError(
            503,
            "models_unavailable",
            "The model list is not available right now, so the choice cannot be checked.",
        )
    if model is not _UNSET and model is not None:
        entry = find_entry(listed, cast(str, model))
        if entry is None:
            raise ChatModelError(400, "unknown_model", "That model is not in the model list.")
        if not _tools_supported(entry):
            raise ChatModelError(
                400,
                "model_incompatible",
                "This model cannot use tools, which every chat turn needs.",
            )
        new_model = cast(str, entry["id"])
    target_id = new_model or default_model_id(listed)
    target = find_entry(listed, target_id) if listed and target_id else None
    if new_thinking is not None and thinking_supported(target) is False:
        if thinking is not _UNSET:
            raise ChatModelError(
                400,
                "thinking_unsupported",
                "This model cannot switch thinking on or off.",
            )
        new_thinking = None
    return ChatModelChoice(model=new_model, thinking=new_thinking)
