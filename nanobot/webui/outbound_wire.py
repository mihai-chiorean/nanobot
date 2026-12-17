"""Encode typed outbound events for the WebUI wire protocol."""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, NotRequired, TypeAlias, TypedDict, cast

from nanobot.bus.outbound_events import (
    ContextCompactionEvent,
    RecoveryStateEvent,
    RetryStatusEvent,
    TurnEndEvent,
)
from nanobot.events import AgentEvent
from nanobot.webui.metadata import WEBUI_TURN_METADATA_KEY

_JSONValue: TypeAlias = (
    str | int | float | bool | None | list["_JSONValue"] | dict[str, "_JSONValue"]
)

_TOOL_EVENT_BINARY_OMISSION = "[binary content omitted from WebUI]"


def _is_base64_data_url(value: str) -> bool:
    candidate = value.lstrip()
    return candidate[:5].casefold() == "data:" and ";base64," in candidate[:256].casefold()


def _project_tool_event_value(value: object) -> _JSONValue:
    """Copy one dynamic value while removing inline binary payloads."""
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, str):
        if _is_base64_data_url(value):
            return _TOOL_EVENT_BINARY_OMISSION
        return value
    if isinstance(value, dict):
        data = cast(dict[object, object], value)
        return {
            str(key): _project_tool_event_value(item)
            for key, item in data.items()
        }
    if isinstance(value, list):
        return [_project_tool_event_value(item) for item in cast(list[object], value)]
    if isinstance(value, tuple):
        return [_project_tool_event_value(item) for item in cast(tuple[object, ...], value)]
    return str(value)


def project_tool_events(events: list[dict[str, Any]]) -> list[dict[str, _JSONValue]]:
    """Build WebUI-safe tool events without mutating model-facing results."""
    projected_events: list[dict[str, _JSONValue]] = []
    for event in events:
        projected = _project_tool_event_value(cast(object, event))
        if not isinstance(projected, dict):
            continue
        projected_events.append(projected)
    return projected_events


class _ChatWirePayload(TypedDict):
    chat_id: str
    turn_id: NotRequired[str]


class RecoveryStateWirePayload(_ChatWirePayload):
    event: Literal["recovery_state"]
    status: str
    recovery_id: str
    attempts: int
    reason: NotRequired[str]
    can_continue: NotRequired[bool]


class RetryStatusWirePayload(_ChatWirePayload):
    event: Literal["retry_status"]
    state: str
    attempt: int
    max_attempts: NotRequired[int]
    error_kind: str
    retry_after_s: NotRequired[float]


class TurnEndUsedEntry(TypedDict):
    family: str
    label: str
    private: bool
    calls: int
    errors: int


class TurnEndWirePayload(_ChatWirePayload):
    event: Literal["turn_end"]
    latency_ms: NotRequired[int]
    goal_state: NotRequired[dict[str, Any]]
    usage: NotRequired[dict[str, int]]
    round_usages: NotRequired[list[dict[str, int]]]
    context_window_tokens: NotRequired[int]
    outcome: NotRequired[str]
    failure_kind: NotRequired[str]
    failure_error_kind: NotRequired[str]
    failure_attempts: NotRequired[int]
    failure_message: NotRequired[str]
    # TP-09 (MIT-1870): only present when the turn ran at least one tool.
    used: NotRequired[list[TurnEndUsedEntry]]
    other_steps: NotRequired[int]
    # MIT-2368: owner connections only; stripped before the transcript write.
    ask_state: NotRequired[dict[str, Any]]
    # MIT-2378: present with ``failure_error_kind`` of the same name.
    model_unavailable: NotRequired[dict[str, Any]]
    prompt_too_long: NotRequired[dict[str, Any]]


class TurnModelUpdatedWirePayload(_ChatWirePayload):
    event: Literal["turn_model_updated"]
    model_name: str
    model_preset: NotRequired[str]
    context_window_tokens: NotRequired[int]
    fallback: NotRequired[bool]
    # MIT-2378: the chat's chosen model, when this turn could not use it.
    requested_model: NotRequired[str]
    fallback_reason: NotRequired[str]


class ContextCompactionWirePayload(_ChatWirePayload):
    event: Literal["context_compaction"]
    compaction_id: str
    phase: Literal["started", "succeeded", "failed", "cancelled"]


WebUIWirePayload: TypeAlias = (
    RetryStatusWirePayload | ContextCompactionWirePayload | RecoveryStateWirePayload | TurnEndWirePayload
)
WebUIWirePersistence: TypeAlias = Literal[
    "transient",
    "turn_activity",
    "turn_complete",
]


def encode_recovery_state(
    chat_id: str,
    event: RecoveryStateEvent,
) -> RecoveryStateWirePayload:
    """Project one transient recovery transition onto its stable wire shape."""
    payload: RecoveryStateWirePayload = {
        "event": "recovery_state",
        "chat_id": chat_id,
        "status": event.status,
        "recovery_id": event.recovery_id,
        "attempts": event.attempts,
    }
    if event.reason:
        payload["reason"] = event.reason
    if event.can_continue is not None:
        payload["can_continue"] = event.can_continue
    return payload


def encode_context_compaction(
    chat_id: str,
    event: ContextCompactionEvent,
) -> ContextCompactionWirePayload:
    """Project one summary-free compaction transition onto its stable wire shape."""
    payload: ContextCompactionWirePayload = {
        "event": "context_compaction",
        "chat_id": chat_id,
        "compaction_id": event.compaction_id,
        "phase": event.phase,
    }
    return payload


@dataclass(frozen=True)
class NotificationProjection:
    """Allowlisted public payload and its durability policy."""

    payload: WebUIWirePayload
    persistence: WebUIWirePersistence = "transient"
    deliver_offline: bool = False
    attach_turn_metadata: bool = False


def project_notification(
    chat_id: str, event: AgentEvent | None, metadata: Mapping[str, object] | None = None,
) -> NotificationProjection | None:
    """Keep notification serialization and persistence decisions at one boundary."""
    if isinstance(event, ContextCompactionEvent):
        return NotificationProjection(
            encode_context_compaction(chat_id, event),
            persistence="transient" if event.phase == "started" else "turn_activity",
            deliver_offline=True,
            attach_turn_metadata=True,
        )
    if isinstance(event, RetryStatusEvent):
        return NotificationProjection(encode_retry_status(chat_id, event, metadata))
    if isinstance(event, RecoveryStateEvent):
        return NotificationProjection(encode_recovery_state(chat_id, event))
    return None


def encode_retry_status(
    chat_id: str,
    event: RetryStatusEvent,
    metadata: Mapping[str, object] | None = None,
) -> RetryStatusWirePayload:
    """Project one transient retry transition onto its stable wire shape."""
    payload: RetryStatusWirePayload = {
        "event": "retry_status",
        "chat_id": chat_id,
        "state": event.state,
        "attempt": event.attempt,
        "error_kind": event.error_kind,
    }
    turn_id = (metadata or {}).get(WEBUI_TURN_METADATA_KEY)
    if isinstance(turn_id, str) and turn_id:
        payload["turn_id"] = turn_id
    if event.max_attempts is not None:
        payload["max_attempts"] = event.max_attempts
    if event.next_retry_at is not None:
        payload["retry_after_s"] = max(0.0, event.next_retry_at - time.time())
    return payload
def encode_turn_end(
    chat_id: str,
    event: TurnEndEvent,
    metadata: Mapping[str, object] | None = None,
) -> TurnEndWirePayload:
    """Project a completed turn without leaking internal metadata onto the wire."""
    payload: TurnEndWirePayload = {
        "event": "turn_end",
        "chat_id": chat_id,
    }
    turn_id = (metadata or {}).get(WEBUI_TURN_METADATA_KEY)
    if isinstance(turn_id, str) and turn_id:
        payload["turn_id"] = turn_id
    if event.latency_ms is not None:
        payload["latency_ms"] = int(event.latency_ms)
    if event.goal_state is not None:
        payload["goal_state"] = event.goal_state
    if event.usage is not None:
        payload["usage"] = event.usage.to_turn_dict()
    if event.round_usages:
        payload["round_usages"] = [item.to_turn_dict() for item in event.round_usages]
    if event.context_window_tokens is not None:
        payload["context_window_tokens"] = int(event.context_window_tokens)
    if event.outcome != "completed":
        payload["outcome"] = event.outcome
    if event.failure_kind is not None:
        payload["failure_kind"] = event.failure_kind
    if event.failure_error_kind is not None:
        payload["failure_error_kind"] = event.failure_error_kind
    if event.failure_attempts is not None:
        payload["failure_attempts"] = int(event.failure_attempts)
    if event.failure_message is not None:
        payload["failure_message"] = event.failure_message
    # TP-09 (MIT-1870): the "Used:" line. Present only when the turn actually
    # ran tools (a listed family upserted, or an unlisted built-in step).
    if event.used:
        payload["used"] = [
            {
                "family": str(entry["family"]),
                "label": str(entry["label"]),
                "private": bool(entry["private"]),
                "calls": int(entry["calls"]),
                "errors": int(entry["errors"]),
            }
            for entry in event.used
        ]
    if event.other_steps:
        payload["other_steps"] = int(event.other_steps)
    if event.ask_state is not None:
        payload["ask_state"] = event.ask_state
    detail = event.failure_detail
    if detail is not None and event.failure_error_kind in _GATEWAY_FAILURE_FIELDS:
        fields = _GATEWAY_FAILURE_FIELDS[event.failure_error_kind]
        payload[event.failure_error_kind] = {key: detail.get(key) for key in fields}  # type: ignore[literal-required]
    return payload


_GATEWAY_FAILURE_FIELDS: dict[str, tuple[str, ...]] = {
    "model_unavailable": (
        "model",
        "display_name",
        "status",
        "status_code",
        "status_reason",
        "status_until",
    ),
    "prompt_too_long": ("model", "display_name", "max_prompt_tokens", "prompt_tokens"),
}
"""The public fields ``turn_end`` carries for each inference gateway refusal."""


def encode_turn_model_updated(
    chat_id: str,
    *,
    model_name: str,
    model_preset: Any = None,
    context_window_tokens: Any = None,
    fallback: bool = False,
    requested_model: Any = None,
    fallback_reason: Any = None,
) -> TurnModelUpdatedWirePayload:
    """Project which model handles one chat's current request.

    Every field past ``model_name`` is optional and omitted when unset, so a
    client that knows only the original fields sees exactly what it did.
    """
    payload: TurnModelUpdatedWirePayload = {
        "event": "turn_model_updated",
        "chat_id": chat_id,
        "model_name": model_name.strip(),
    }
    if isinstance(model_preset, str) and model_preset.strip():
        payload["model_preset"] = model_preset.strip()
    if (
        isinstance(context_window_tokens, int)
        and not isinstance(context_window_tokens, bool)
        and context_window_tokens > 0
    ):
        payload["context_window_tokens"] = context_window_tokens
    if fallback:
        payload["fallback"] = True
    if isinstance(requested_model, str) and requested_model:
        payload["requested_model"] = requested_model
    if isinstance(fallback_reason, str) and fallback_reason:
        payload["fallback_reason"] = fallback_reason
    return payload
