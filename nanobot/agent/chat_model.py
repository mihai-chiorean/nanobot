"""Apply a chat's model choice to one turn behind an inference gateway.

Only used when the turn's provider talks to an inference gateway (the
``inferenceGateway`` provider flag); with the flag off nothing here runs and
turns use the configured model exactly as before. Resolution rules live in
``nanobot.session.chat_model``.

The thinking switch maps onto the reasoning profiles: on is ``think``, off is
``fast`` (which only means "thinking off"). With no preference the turn's
reasoning profile is left exactly as it is without a chat choice.
"""

from __future__ import annotations

from nanobot.agent.reasoning_policy import ReasoningProfile, generation_profile
from nanobot.session.chat_model import ChatModelResolution
from nanobot.utils.llm_runtime import LLMRuntime


def apply_chat_thinking(
    base_runtime: LLMRuntime,
    profile_result: tuple[LLMRuntime, str | None, bool],
    resolution: ChatModelResolution | None,
) -> tuple[LLMRuntime, str | None, bool]:
    """Apply the chat's thinking switch on top of the turn's profile decision.

    ``profile_result`` is what the reasoning-profile binding produced from the
    turn metadata. An explicit on/off choice replaces it; with no preference
    it is kept exactly as is (same generation settings and escalation).
    """
    if resolution is None or not resolution.interactive or resolution.thinking is None:
        return profile_result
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
