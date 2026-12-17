"""Request and response details for a deployment behind an inference gateway.

Some deployments put an inference gateway between the runtime and the model
servers. The gateway exposes model ids (for example ``chat``, ``code``, ``fast`` or
``vision``), routes each request to a backend, may pause a model, and reports
where a request went. A provider is told it talks to such a gateway by the
``inferenceGateway`` flag on its provider config; with the flag off none of
this is used and requests are unchanged.

What the runtime adds with the flag on:

* ``X-Ziggy-Session``: sha256 hex of the session key, so the gateway can keep
  one conversation on one backend. The raw key is never sent.
* ``X-Ziggy-Scheduling-Class``: ``foreground`` or ``background``.
* ``chat_template_kwargs.enable_thinking`` when the turn sets a reasoning
  effort and the gateway's model list (``nanobot.providers.gateway_models``)
  says the requested id supports thinking, and no wire ``reasoning_effort``
  field; with no effort the gateway applies the model's own default. An id
  the list marks as not supporting thinking gets neither field. When the list
  is not available yet, or does not name the id, the virtual names in
  ``GATEWAY_VIRTUAL_MODEL_IDS`` get the flag and every other id keeps the
  exact body it gets with the flag off at the same base URL.

What the runtime reads back:

* ``X-Ziggy-Routed-Model``: the backend model that answered.
* A ``model_unavailable`` error body (sent with HTTP 503 and ``Retry-After``):
  the requested model is paused or down. It is not retried and does not go to
  fallback models; the user gets a plain sentence built from the gateway's
  human ``status_reason``.
* A ``prompt_too_long`` error body (HTTP 413): the prompt is over the
  model's prompt limit. It is not retried by the provider and does not go to
  fallback models; the runner trims the request to the reported limit and
  sends it to the same model id once more (``nanobot.agent.runner``), and a
  second refusal ends the turn with ``prompt_too_long_message``.

Every field the gateway sends is optional here and parsed tolerantly: an
unknown ``status`` value, a missing field or a wrong type never raises.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, cast

from nanobot.utils.markdown_text import markdown_inline_literal

SESSION_HEADER = "X-Ziggy-Session"
ROUTED_MODEL_HEADER = "X-Ziggy-Routed-Model"
SCHEDULING_CLASS_HEADER = "X-Ziggy-Scheduling-Class"

GATEWAY_VIRTUAL_MODEL_IDS = frozenset({"chat", "fast", "code", "vision"})
"""Gateway virtual names that take the thinking flag when the model list
cannot say (not fetched yet, or the id is not in it)."""

MODEL_UNAVAILABLE = "model_unavailable"
"""Error code in the gateway body, and the error kind the runtime reports."""

PROMPT_TOO_LONG = "prompt_too_long"
"""Error code in the gateway's 413 body."""

_MAX_FIELD_CHARS = 200


def session_header_value(session_id: str) -> str:
    """Return the opaque value for ``X-Ziggy-Session``."""
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def _clean_text(value: object) -> str | None:
    """Return printable, bounded text, or ``None`` for anything unusable."""
    if not isinstance(value, str):
        return None
    # Bound the work on a huge value before looking at every character.
    text = "".join(
        ch if ch.isprintable() else " " for ch in value[: _MAX_FIELD_CHARS * 4]
    )
    text = " ".join(text.split())
    if not text:
        return None
    if len(text) > _MAX_FIELD_CHARS:
        text = text[: _MAX_FIELD_CHARS - 1].rstrip() + "…"
    return text


def routed_model_from_headers(headers: object) -> str | None:
    """Read ``X-Ziggy-Routed-Model`` from a response header mapping."""
    getter = getattr(headers, "get", None)
    if not callable(getter):
        return None
    try:
        raw = getter(ROUTED_MODEL_HEADER)
        if raw is None:
            raw = getter(ROUTED_MODEL_HEADER.lower())
    except Exception:
        return None
    return _clean_text(raw)


@dataclass(frozen=True, slots=True)
class ModelUnavailable:
    """The gateway refused a request because the model is not serving.

    ``status`` is passed through as sent; the gateway may add values beyond
    ``paused`` and ``down`` and callers must treat unknown ones as
    "not available".
    """

    model: str | None = None
    status: str | None = None
    status_reason: str | None = None
    status_until: str | None = None
    status_code: str | None = None
    """Machine code for the status (``training``, ``swapped``, ...); new
    codes may appear."""


def _error_object(payload: object) -> Mapping[str, Any] | None:
    if not isinstance(payload, Mapping):
        return None
    data = cast(Mapping[str, Any], payload)
    inner = data.get("error")
    if isinstance(inner, Mapping):
        return cast(Mapping[str, Any], inner)
    # The OpenAI SDK hands over the inner ``error`` object as the body.
    return data


def parse_model_unavailable(payload: object) -> ModelUnavailable | None:
    """Return the details of a ``model_unavailable`` error body, else ``None``.

    Accepts the full body (``{"error": {...}}``) or the inner error object.
    """
    error = _error_object(payload)
    if error is None:
        return None
    code = error.get("code")
    if not isinstance(code, str) or code.strip().lower() != MODEL_UNAVAILABLE:
        return None
    return ModelUnavailable(
        model=_clean_text(error.get("model")),
        status=_clean_text(error.get("status")),
        status_reason=_clean_text(error.get("status_reason")),
        status_until=_clean_text(error.get("status_until")),
        status_code=_clean_text(error.get("status_code")),
    )


@dataclass(frozen=True, slots=True)
class PromptTooLong:
    """The gateway refused a prompt longer than the model accepts.

    ``max_prompt_tokens`` is the model's limit and ``prompt_tokens`` the
    backend's own count of the refused prompt, in the same tokenizer, so the
    two compare directly. Either is None when missing or not a positive int.
    """

    model: str | None = None
    max_prompt_tokens: int | None = None
    prompt_tokens: int | None = None


MAX_TOKEN_COUNT = 10_000_000
"""Largest token count read from the gateway. No model's prompt comes near
it, so anything larger is a malformed body, not a limit to compute with."""


def bounded_token_count(value: object) -> int | None:
    """A positive token count up to ``MAX_TOKEN_COUNT``, else None."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 < value <= MAX_TOKEN_COUNT else None


def with_prompt_margin(tokens: int) -> int:
    """``tokens`` less a 10% margin, in integer arithmetic (at least 1)."""
    return max(1, tokens * 9 // 10)


_token_count = bounded_token_count


def parse_prompt_too_long(payload: object) -> PromptTooLong | None:
    """Return the details of a ``prompt_too_long`` error body, else ``None``.

    Accepts the full body (``{"error": {...}}``) or the inner error object;
    an older string ``error`` value is not this error.
    """
    error = _error_object(payload)
    if error is None:
        return None
    code = error.get("code")
    if not isinstance(code, str) or code.strip().lower() != PROMPT_TOO_LONG:
        return None
    return PromptTooLong(
        model=_clean_text(error.get("model")),
        max_prompt_tokens=_token_count(error.get("max_prompt_tokens")),
        prompt_tokens=_token_count(error.get("prompt_tokens")),
    )


_GENERIC_MESSAGE = "The model is not available right now. Please try again later."


def _format_until(value: str | None) -> str | None:
    if not value:
        return None
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        # Edge-of-range values (year 9999 west of UTC, year 1 east of it)
        # parse but overflow here.
        when = when.astimezone(timezone.utc)
        return f"{when:%H:%M} UTC on {when:%b} {when.day}"
    except (ValueError, OverflowError, TypeError):
        return None


def _literal(value: object) -> str | None:
    """Gateway text as literal Markdown: one bounded line, syntax escaped."""
    text = _clean_text(value)
    if text is None:
        return None
    return markdown_inline_literal(text.rstrip("."), _MAX_FIELD_CHARS)


def _compose(info: object) -> str:
    if not isinstance(info, ModelUnavailable):
        info = ModelUnavailable()
    model = _literal(info.model)
    name = f'The model "{model}"' if model else "The model"
    status = (_clean_text(info.status) or "").lower()
    until = _format_until(_clean_text(info.status_until))
    if status == "paused":
        head = f"{name} is paused until {until}" if until else f"{name} is paused for now"
    elif status == "down":
        head = f"{name} is offline right now"
    else:
        head = f"{name} is not available right now"
    reason = _literal(info.status_reason)
    if reason:
        head = f"{head}: {reason}"
    return f"{head}. Please try again later."


def prompt_too_long_message(info: PromptTooLong | None) -> str:
    """Return the plain sentence shown when a trimmed prompt is still too long.

    Total, like ``model_unavailable_message``: any value yields a sentence.
    """
    try:
        model = _literal(info.model) if isinstance(info, PromptTooLong) else None
    except Exception:
        model = None
    name = f'the model "{model}"' if model else "this model"
    return (
        f"This conversation is too long for {name}, even after leaving out older "
        "messages. Start a new chat, or pick a model that accepts longer conversations."
    )


def model_unavailable_message(info: ModelUnavailable | None) -> str:
    """Return the plain sentence shown to the user for this failure.

    Total: any field value, of any type, yields a sentence. The model id and
    reason come from the gateway and are rendered as literal text because
    chat surfaces render Markdown.
    """
    try:
        return _compose(info)
    except Exception:
        return _GENERIC_MESSAGE
