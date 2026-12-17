"""Request-local scheduling metadata for OpenAI-compatible model gateways."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Any, Literal

SchedulingClass = Literal["foreground", "background"]

_current_scheduling_class: ContextVar[SchedulingClass] = ContextVar(
    "model_scheduling_class",
    default="foreground",
)


#: Work modes whose model calls are background load for the admission gateway.
BACKGROUND_WORK_MODES = frozenset({"background", "scheduled"})


def scheduling_class_for_turn(metadata: Mapping[str, Any] | None) -> SchedulingClass:
    """Classify a turn from its inbound metadata.

    A background or scheduled Work run is ``background``; everything else --
    including a turn with no metadata -- is interactive ``foreground``.
    """
    if isinstance(metadata, Mapping) and metadata.get("work_mode") in BACKGROUND_WORK_MODES:
        return "background"
    return "foreground"


def current_scheduling_class() -> SchedulingClass:
    """Return the class inherited by model calls in the current task context."""
    return _current_scheduling_class.get()


def set_scheduling_class(value: SchedulingClass) -> Token[SchedulingClass]:
    """Bind a validated scheduling class for one request tree."""
    if value not in ("foreground", "background"):
        raise ValueError("invalid scheduling class")
    return _current_scheduling_class.set(value)


def reset_scheduling_class(token: Token[SchedulingClass]) -> None:
    """Restore the scheduling context associated with *token*."""
    _current_scheduling_class.reset(token)


_current_turn_allowed_tools: ContextVar[frozenset[str] | None] = ContextVar(
    "turn_allowed_tools",
    default=None,
)


def current_turn_allowed_tools() -> frozenset[str] | None:
    """Return the tool allowlist inherited by model calls in this task context.

    ``None`` means the turn is not skill-scoped. A set means the turn was
    admitted with an ``allowed-tools`` ceiling (MIT-1827): providers must not
    append hosted tools outside it, because hosted tools run on the provider's
    side and never pass the registry's ``prepare_call`` gate.
    """
    return _current_turn_allowed_tools.get()


def set_turn_allowed_tools(allowed: frozenset[str] | None) -> Token[frozenset[str] | None]:
    """Bind the running turn's tool allowlist for one request tree."""
    return _current_turn_allowed_tools.set(allowed)


def reset_turn_allowed_tools(token: Token[frozenset[str] | None]) -> None:
    """Restore the allowlist context associated with *token*."""
    _current_turn_allowed_tools.reset(token)


_pinned_fallback_route: ContextVar[str | None] = ContextVar(
    "pinned_fallback_route",
    default=None,
)


def pinned_fallback_route() -> str | None:
    """The fallback candidate a retry must go to, if one is pinned (MIT-2378)."""
    return _pinned_fallback_route.get()


@contextmanager
def pin_fallback_route(model: str | None) -> Iterator[None]:
    """Send this request tree's model calls to one fallback candidate only.

    Used for the single trimmed retry after a fallback candidate refused a
    prompt as too long: the retry goes to that candidate, not back to the
    primary and not on to the next candidate. ``None`` pins nothing.
    """
    token = _pinned_fallback_route.set(model)
    try:
        yield
    finally:
        _pinned_fallback_route.reset(token)
