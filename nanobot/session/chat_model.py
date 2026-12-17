"""A chat's own model choice, stored in session metadata.

Behind an inference gateway the owner can pick, per chat, which of the
gateway's models answers and whether it thinks first. The choice lives in the
chat's session metadata under a reserved key, so it follows the chat across
devices and survives a restart::

    "_ziggy_chat_model": {"model": "<gateway id>" | null, "thinking": true | false | null}

``model`` null means the default model; ``thinking`` null means no
preference (the model's own default). A chat that never chose has no key, or
the key set to null after the choice was cleared. Reading is tolerant: a
malformed stored value reads as "no choice" instead of failing the turn.

``resolve_chat_model`` turns a choice and the gateway's cached model list into
the model one turn runs on; the turn (``nanobot.agent.chat_model``) and the
``/api/webui/chat-model`` route both use it, so they always agree:

* The default is the entry the gateway marks ``default`` in its list. With no
  usable list, it is the configured model. A session with its own model
  preset keeps that preset as its default.
* A chat's choice applies to the owner's interactive chat turns only
  (``Scope.INTERACTIVE``). Shared-room chats (``Scope.ROOM``) and scheduled,
  Work and other background turns (``Scope.OTHER``) run on the default.
* A chosen id that is missing from a good list stays stored, and the turn runs
  on the default (``reason == "model_removed"``). With no list at all, the
  chosen id is sent and the gateway decides.
* A model the list marks as unable to think gets no thinking choice.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any, cast

from nanobot.providers.gateway_models import default_model_id
from nanobot.providers.inference_gateway import bounded_token_count

CHAT_MODEL_METADATA_KEY = "_ziggy_chat_model"
"""Reserved session-metadata key (next to ``_nanobot_model_preset``)."""

MODEL_ID_MAX_BYTES = 128


@dataclass(frozen=True, slots=True)
class ChatModelChoice:
    """What the owner picked for one chat. Both fields None means no choice."""

    model: str | None = None
    thinking: bool | None = None

    @property
    def empty(self) -> bool:
        return self.model is None and self.thinking is None


def _stored_model(value: object) -> str | None:
    if not isinstance(value, str) or not value or value != value.strip():
        return None
    if len(value.encode("utf-8", errors="replace")) > MODEL_ID_MAX_BYTES:
        return None
    if any(not ch.isprintable() or ch.isspace() for ch in value):
        return None
    return value


def chat_model_from_metadata(metadata: object) -> ChatModelChoice | None:
    """The stored choice in session ``metadata``, or None when there is none."""
    if not isinstance(metadata, Mapping):
        return None
    raw = cast(Mapping[str, Any], metadata).get(CHAT_MODEL_METADATA_KEY)
    if not isinstance(raw, Mapping):
        return None
    record = cast(Mapping[str, Any], raw)
    thinking = record.get("thinking")
    choice = ChatModelChoice(
        model=_stored_model(record.get("model")),
        thinking=thinking if isinstance(thinking, bool) else None,
    )
    return None if choice.empty else choice


def chat_model_metadata_value(choice: ChatModelChoice | None) -> dict[str, Any] | None:
    """The value to store under ``CHAT_MODEL_METADATA_KEY`` (None clears it)."""
    if choice is None or choice.empty:
        return None
    return {"model": choice.model, "thinking": choice.thinking}


REASON_DEFAULT = "default"
REASON_MODEL_REMOVED = "model_removed"
REASON_ROOM_CHAT = "room_chat"


class Scope(Enum):
    INTERACTIVE = "interactive"
    ROOM = "room"
    OTHER = "other"


def _entries(models: Sequence[Mapping[str, Any]] | None) -> tuple[Mapping[str, Any], ...]:
    return tuple(models or ())


def find_entry(
    models: Sequence[Mapping[str, Any]],
    model_id: str,
) -> Mapping[str, Any] | None:
    """The list entry for ``model_id``: exact id, else one unique case-folded match."""
    folded: list[Mapping[str, Any]] = []
    for entry in models:
        entry_id = entry.get("id")
        if entry_id == model_id:
            return entry
        if isinstance(entry_id, str) and entry_id.casefold() == model_id.casefold():
            folded.append(entry)
    return folded[0] if len(folded) == 1 else None


def thinking_supported(entry: Mapping[str, Any] | None) -> bool | None:
    if entry is None:
        return None
    thinking = entry.get("thinking")
    if not isinstance(thinking, Mapping):
        return False
    return cast(Mapping[str, Any], thinking).get("supported") is True


def _thinking_default(entry: Mapping[str, Any]) -> bool:
    thinking = entry.get("thinking")
    if not isinstance(thinking, Mapping):
        return False
    return cast(Mapping[str, Any], thinking).get("default") is True


def max_prompt_tokens(entry: Mapping[str, Any] | None) -> int | None:
    if entry is None:
        return None
    capabilities = entry.get("capabilities")
    if not isinstance(capabilities, Mapping):
        return None
    return bounded_token_count(cast(Mapping[str, Any], capabilities).get("max_prompt_tokens"))


@dataclass(frozen=True, slots=True)
class ChatModelResolution:
    """The model one turn (or the route's ``effective`` block) resolves to.

    ``model`` is the id to send. ``thinking`` is the chat's thinking choice
    when it applies to this turn (None: no preference, or not this turn's
    business). ``reason`` is None when the chat's own choice is used, else
    ``default``, ``model_removed`` or ``room_chat``. ``requested_model`` is the
    stored id a ``model_removed`` turn could not use. ``entry`` is the list
    entry of ``model`` when the list names it.
    """

    model: str | None
    scope: Scope
    thinking: bool | None = None
    reason: str | None = None
    requested_model: str | None = None
    entry: Mapping[str, Any] | None = None

    @property
    def interactive(self) -> bool:
        return self.scope is Scope.INTERACTIVE

    @property
    def max_prompt_tokens(self) -> int | None:
        return max_prompt_tokens(self.entry)

    @property
    def effective_thinking(self) -> bool | None:
        """Whether the model will think, when that is known."""
        supported = thinking_supported(self.entry)
        if supported is False:
            return False
        if self.thinking is not None:
            return self.thinking
        if self.entry is not None:
            return _thinking_default(self.entry)
        return None


def resolve_chat_model(
    choice: ChatModelChoice | None,
    models: Sequence[Mapping[str, Any]] | None,
    *,
    configured_model: str | None,
    scope: Scope,
    keep_configured: bool = False,
) -> ChatModelResolution:
    """Resolve one turn's model. ``models`` is the cached list (empty or None: none).

    ``keep_configured`` makes ``configured_model`` the default even when the
    list names one: a session with its own model preset keeps that preset
    unless the chat chose a model.
    """
    listed = _entries(models)
    default_id = default_model_id(listed) if listed and not keep_configured else None
    default = default_id or configured_model

    def _on_default(reason: str, requested: str | None = None) -> ChatModelResolution:
        entry = find_entry(listed, default) if listed and default else None
        thinking = None
        if scope is Scope.INTERACTIVE and choice is not None:
            thinking = choice.thinking
            if thinking_supported(entry) is False:
                thinking = None
        return ChatModelResolution(
            model=default,
            scope=scope,
            thinking=thinking,
            reason=reason,
            requested_model=requested,
            entry=entry,
        )

    if scope is Scope.ROOM:
        return ChatModelResolution(
            model=default,
            scope=scope,
            reason=REASON_ROOM_CHAT,
            entry=find_entry(listed, default) if listed and default else None,
        )
    if scope is not Scope.INTERACTIVE:
        return ChatModelResolution(
            model=default,
            scope=scope,
            reason=REASON_DEFAULT,
            entry=find_entry(listed, default) if listed and default else None,
        )
    if choice is None or choice.model is None:
        return _on_default(REASON_DEFAULT)
    if not listed:
        # No good list was ever fetched: send the stored id and let the
        # gateway answer for it.
        return ChatModelResolution(model=choice.model, scope=scope, thinking=choice.thinking)
    entry = find_entry(listed, choice.model)
    if entry is None:
        return _on_default(REASON_MODEL_REMOVED, requested=choice.model)
    thinking = choice.thinking if thinking_supported(entry) is not False else None
    return ChatModelResolution(
        model=cast(str, entry["id"]),
        scope=scope,
        thinking=thinking,
        entry=entry,
    )


def prompt_cap_tokens(
    resolution: ChatModelResolution | None,
    context_window_tokens: int | None,
) -> int | None:
    """The model's prompt limit when it is below the configured window."""
    if resolution is None:
        return None
    limit = resolution.max_prompt_tokens
    if limit is None:
        return None
    if context_window_tokens and limit >= context_window_tokens:
        return None
    return limit
