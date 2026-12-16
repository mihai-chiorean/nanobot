"""Request and response details for a deployment behind an inference gateway.

Some deployments put an inference gateway between the runtime and the model
servers. The gateway exposes model ids (for example ``auto``, ``fast`` or
``code``), routes each request to a backend, may pause a model, and reports
where a request went. A provider is told it talks to such a gateway by the
``inferenceGateway`` flag on its provider config; with the flag off none of
this is used and requests are unchanged.

What the runtime adds with the flag on:

* ``X-Ziggy-Session``: sha256 hex of the session key, so the gateway can keep
  one conversation on one backend. The raw key is never sent.
* ``X-Ziggy-Scheduling-Class``: ``foreground`` or ``background``.
* ``chat_template_kwargs.enable_thinking`` when the turn sets a reasoning
  effort; with no effort the gateway applies the model's own default.

What the runtime reads back:

* ``X-Ziggy-Routed-Model``: the backend model that answered.
* A ``model_unavailable`` error body (sent with HTTP 503 and ``Retry-After``):
  the requested model is paused or down. It is not retried and does not go to
  fallback models; the user gets a plain sentence built from the gateway's
  human ``status_reason``.

Every field the gateway sends is optional here and parsed tolerantly: an
unknown ``status`` value, a missing field or a wrong type never raises.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, cast

SESSION_HEADER = "X-Ziggy-Session"
ROUTED_MODEL_HEADER = "X-Ziggy-Routed-Model"
SCHEDULING_CLASS_HEADER = "X-Ziggy-Scheduling-Class"

MODEL_UNAVAILABLE = "model_unavailable"
"""Error code in the gateway body, and the error kind the runtime reports."""

_MAX_FIELD_CHARS = 200


def session_header_value(session_id: str) -> str:
    """Return the opaque value for ``X-Ziggy-Session``."""
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def _clean_text(value: object) -> str | None:
    """Return printable, bounded text, or ``None`` for anything unusable."""
    if not isinstance(value, str):
        return None
    text = "".join(ch if ch.isprintable() else " " for ch in value)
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
    )


def _format_until(value: str | None) -> str | None:
    if not value:
        return None
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    when = when.astimezone(timezone.utc)
    return f"{when:%H:%M} UTC on {when:%b} {when.day}"


def model_unavailable_message(info: ModelUnavailable | None) -> str:
    """Return the plain sentence shown to the user for this failure."""
    if info is None:
        info = ModelUnavailable()
    name = f'The model "{info.model}"' if info.model else "The model"
    status = (info.status or "").lower()
    until = _format_until(info.status_until)
    if status == "paused":
        head = f"{name} is paused until {until}" if until else f"{name} is paused for now"
    elif status == "down":
        head = f"{name} is offline right now"
    else:
        head = f"{name} is not available right now"
    reason = info.status_reason
    if reason:
        reason = reason.rstrip(".")
        head = f"{head}: {reason}"
    return f"{head}. Please try again later."
