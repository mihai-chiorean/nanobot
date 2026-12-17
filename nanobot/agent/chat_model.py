"""Apply a chat's model choice to one turn behind an inference gateway.

Only used when the turn's provider talks to an inference gateway (the
``inferenceGateway`` provider flag); with the flag off nothing here runs and
turns use the configured model exactly as before. Resolution rules live in
``nanobot.session.chat_model``.

The thinking switch maps onto the reasoning profiles: on is ``think``, off is
``fast`` (which only means "thinking off"); no preference clears the reasoning
effort so the request carries no thinking flag and the model's own default
applies.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from typing import Any

from nanobot.agent.reasoning_policy import (
    ReasoningProfile,
    generation_profile,
    parse_reasoning_profile,
)
from nanobot.providers.base import GenerationSettings
from nanobot.session.chat_model import ChatModelResolution
from nanobot.utils.llm_runtime import LLMRuntime


def apply_chat_thinking(
    base_runtime: LLMRuntime,
    profile_result: tuple[LLMRuntime, str | None, bool],
    resolution: ChatModelResolution | None,
    request_metadata: Mapping[str, Any] | None,
) -> tuple[LLMRuntime, str | None, bool]:
    """Apply the chat's thinking switch on top of the turn's profile decision.

    ``profile_result`` is what the reasoning-profile binding produced from the
    turn metadata. An explicit on/off choice replaces it. With no preference,
    an older client's explicit non-auto profile or raw effort still wins;
    otherwise (``auto`` or nothing) the effort is cleared so the request
    carries no thinking flag and the model's own default applies.
    """
    if resolution is None or not resolution.interactive:
        return profile_result
    if resolution.thinking is not None:
        profile = ReasoningProfile.THINK if resolution.thinking else ReasoningProfile.FAST
        generation = generation_profile(profile)
        return (
            base_runtime.with_generation_overrides(
                temperature=generation.temperature,
                max_tokens=generation.max_tokens,
                reasoning_effort=generation.reasoning_effort,
            ),
            generation.name.value,
            False,
        )
    metadata = request_metadata if isinstance(request_metadata, Mapping) else {}
    if "reasoning_effort" in metadata or "max_tokens" in metadata:
        return profile_result
    requested = parse_reasoning_profile(metadata.get("reasoning_profile"))
    if requested is not None and requested is not ReasoningProfile.AUTO:
        return profile_result
    generation = base_runtime.generation
    return (
        dataclasses.replace(
            base_runtime,
            generation=GenerationSettings(
                temperature=generation.temperature,
                max_tokens=generation.max_tokens,
                reasoning_effort=None,
            ),
        ),
        None,
        False,
    )
