"""Model-message governance and compaction for agent runner requests.

This module owns model-facing message shaping, request pressure, H/delta
compaction state, and tool-result content normalization. It may return copied
messages or persisted-result placeholders, but it must not mutate an existing
session history list in place.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from loguru import logger

from nanobot.agent.context import TranscriptInput
from nanobot.events import NO_EVENTS, ContextCompactionEvent, EventSink
from nanobot.providers.base import (
    LLMResponse,
    LLMUsage,
    ProviderCallContext,
    ProviderConversationState,
)
from nanobot.providers.conversation_state import (
    ProviderConversationStateController,
    allows_conversation_message_merge,
)
from nanobot.runtime_context import (
    RUNTIME_CONTEXT_MESSAGE_META,
    detach_runtime_context,
    reattach_runtime_context,
)
from nanobot.session.ask_ledger import ASK_USER_TOOL_NAME
from nanobot.session.history_visibility import is_hidden_history_message
from nanobot.session.summary import (
    SUMMARY_CONTINUATION_TEXT,
    SessionSummaryCheckpoint,
)
from nanobot.utils.helpers import (
    estimate_message_tokens,
    estimate_prompt_tokens_chain,
    find_legal_message_start,
    maybe_persist_tool_result,
    truncate_text,
)
from nanobot.utils.runtime import ensure_nonempty_tool_result

if TYPE_CHECKING:
    from nanobot.agent.tools.registry import ToolRegistry
    from nanobot.providers.base import LLMProvider

TranscriptBuilder = Callable[[TranscriptInput], list[dict[str, Any]]]
HistoryConsolidator = Callable[
    [list[dict[str, Any]], str | None],
    Awaitable[str | None],
]
ProviderCompactionConsolidator = Callable[
    [ProviderConversationState, list[dict[str, Any]], str | None],
    Awaitable[str | None],
]

SNIP_SAFETY_BUFFER = 1024
# read_file has its own bound; exempt it to avoid persist->read->persist loops.
TOOL_RESULT_OFFLOAD_EXEMPT_TOOLS = frozenset({"read_file"})
BACKFILL_CONTENT = "[Tool result unavailable — call was interrupted or lost]"
# MIT-2370: the result shown for the open ``ask_user`` question (the one the
# user's next plain reply answers): it is not lost, it has no answer yet.
ASK_USER_WAITING_CONTENT = "[Waiting for the user's answer: the user has not replied to this question yet.]"
PLACEHOLDER_TEXTS = frozenset({
    "[Previous assistant message omitted.]",
})


class ContextWindowExceededError(RuntimeError):
    """Raised before a locally fitted request that still exceeds its budget."""

    def __init__(
        self,
        *,
        session_key: str | None,
        estimated_tokens: int,
        input_budget: int,
        source: str,
    ) -> None:
        self.session_key = session_key
        self.estimated_tokens = estimated_tokens
        self.input_budget = input_budget
        self.source = source
        super().__init__(
            "Model input still exceeds the local context budget after request fitting "
            f"for {session_key or 'default'}: {estimated_tokens}/{input_budget} via {source}"
        )


def _request_extends_measured(
    measured: list[dict[str, Any]],
    current: list[dict[str, Any]],
) -> bool:
    """Return whether measured messages are an unchanged prefix of the request."""
    return len(current) >= len(measured) and all(
        current[index] == measured[index] for index in range(len(measured))
    )


def _tool_call_name_is_valid(tool_call: Any) -> bool:
    """Whether a persisted OpenAI-style tool_call carries a usable name.

    Mirrors ``ToolCallRequest.has_valid_name`` for the dict shape stored in
    message history: a degenerate call with ``name=None`` / ``""`` cannot be
    executed and is rejected by upstream APIs if replayed.
    """
    if not isinstance(tool_call, dict):
        return False
    tool_call_data = cast(dict[str, Any], tool_call)
    fn = tool_call_data.get("function")
    name = cast(dict[str, Any], fn).get("name") if isinstance(fn, dict) else tool_call_data.get("name")
    return isinstance(name, str) and bool(name)


@dataclass(slots=True)
class ContextGovernanceConfig:
    provider: LLMProvider
    model: str
    tools: ToolRegistry
    workspace: Path | None
    session_key: str | None
    max_tool_result_chars: int
    context_window_tokens: int | None = None
    max_tokens: int | None = None
    # MIT-2370: the open ``ask_user`` call (``ask_ledger.open_ask_call``),
    # decided from the stored session where its timestamps are known.
    open_ask_call_id: str | None = None
    # MIT-2378: an input budget that replaces the one derived from the
    # context window. Only set on the derived config used to fit a request to
    # a model's prompt limit (``fit_to_prompt_cap``); compaction never sees it.
    input_budget_tokens: int | None = None


@dataclass(slots=True)
class ContextCompactionState:
    """Track accepted provider input H separately from the unsent delta."""

    raw_messages: list[dict[str, Any]]
    accepted_messages: list[dict[str, Any]]
    raw_accepted_boundary: int
    active_summary: str | None
    transcript_input: TranscriptInput
    transcript_builder: TranscriptBuilder
    consolidate_history: HistoryConsolidator
    consolidate_provider_compaction: ProviderCompactionConsolidator | None
    summary_checkpoint: SessionSummaryCheckpoint | None = None

    @classmethod
    def from_transcript(
        cls,
        transcript_input: TranscriptInput,
        transcript_builder: TranscriptBuilder,
        consolidate_history: HistoryConsolidator | None,
        consolidate_provider_compaction: ProviderCompactionConsolidator | None,
    ) -> tuple[list[dict[str, Any]], ContextCompactionState | None]:
        """Build the raw transcript and its initial H/delta boundary."""
        messages = list(transcript_builder(transcript_input))
        if consolidate_history is None:
            return messages, None
        accepted_history_boundary = 1 + len(transcript_input.history)
        return messages, cls(
            raw_messages=messages,
            accepted_messages=deepcopy(messages[:accepted_history_boundary]),
            raw_accepted_boundary=accepted_history_boundary,
            active_summary=(
                transcript_input.session_summary["text"]
                if transcript_input.session_summary is not None
                else None
            ),
            transcript_input=transcript_input,
            transcript_builder=transcript_builder,
            consolidate_history=consolidate_history,
            consolidate_provider_compaction=consolidate_provider_compaction,
        )

    def request_messages(
        self,
        raw_messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        return [
            *deepcopy(self.accepted_messages),
            *deepcopy(raw_messages[self.raw_accepted_boundary:]),
        ]

    def delta_after_accepted(
        self,
        request_messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        return deepcopy(request_messages[len(self.accepted_messages):])

    def accept_request(
        self,
        model_messages: list[dict[str, Any]],
        *,
        raw_boundary: int,
    ) -> None:
        """Advance H after the provider has received one request."""
        self.accepted_messages = deepcopy(model_messages)
        self.raw_accepted_boundary = raw_boundary


@dataclass(slots=True)
class ModelRequestState:
    """Context state shared by every provider request in one runner turn."""

    config: ContextGovernanceConfig
    conversation: ProviderConversationStateController
    usage: LLMUsage | None = None
    messages: list[dict[str, Any]] | None = None
    tool_definitions: list[dict[str, Any]] | None = None
    compaction: ContextCompactionState | None = None
    provider_compaction_applied: bool = False
    compacted_tool_results: set[str] = field(default_factory=set)
    events: EventSink = NO_EVENTS
    # MIT-2378: the most prompt tokens (by the runtime's own estimate) any
    # request of this turn may carry, for a model whose prompt limit is below
    # the configured window. Requests over it are trimmed for the model only:
    # the stored transcript, its compaction budget and any summary are left
    # alone. ``prompt_trimmed`` records that a request was trimmed.
    prompt_cap_tokens: int | None = None
    prompt_trimmed: bool = False


class ContextGovernor:
    """Own model-request context while preserving persisted history."""

    @staticmethod
    def _merge_message_content(left: Any, right: Any) -> str | list[dict[str, Any]]:
        if isinstance(left, str) and isinstance(right, str):
            return f"{left}\n\n{right}" if left else right

        def _to_blocks(value: Any) -> list[dict[str, Any]]:
            if isinstance(value, list):
                return [
                    cast(dict[str, Any], item)
                    if isinstance(item, dict)
                    else {"type": "text", "text": str(item)}
                    for item in cast(list[Any], value)
                ]
            if value is None:
                return []
            return [{"type": "text", "text": str(value)}]

        return _to_blocks(left) + _to_blocks(right)

    @classmethod
    def _merge_adjacent_user_messages_for_model(
        cls,
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Merge adjacent visible user messages only in the model-facing copy."""
        prepared: list[dict[str, Any]] = []
        for source in messages:
            injection = deepcopy(source)
            if (
                prepared
                and injection.get("role") == "user"
                and prepared[-1].get("role") == "user"
                and injection.get("content") != SUMMARY_CONTINUATION_TEXT
                and prepared[-1].get("content") != SUMMARY_CONTINUATION_TEXT
                and not is_hidden_history_message(injection)
                and not is_hidden_history_message(prepared[-1])
                and allows_conversation_message_merge(injection)
                and allows_conversation_message_merge(prepared[-1])
            ):
                merged = dict(prepared[-1])
                left_meta = merged.get("_meta")
                right_meta = injection.get("_meta")
                left_meta_dict = (
                    cast(dict[str, Any], left_meta) if isinstance(left_meta, dict) else None
                )
                right_meta_dict = (
                    cast(dict[str, Any], right_meta) if isinstance(right_meta, dict) else None
                )
                left_marker = (
                    left_meta_dict.get(RUNTIME_CONTEXT_MESSAGE_META)
                    if left_meta_dict is not None
                    else None
                )
                right_marker = (
                    right_meta_dict.get(RUNTIME_CONTEXT_MESSAGE_META)
                    if right_meta_dict is not None
                    else None
                )
                left_marker_dict = (
                    cast(dict[str, Any], left_marker) if isinstance(left_marker, dict) else None
                )
                right_marker_dict = (
                    cast(dict[str, Any], right_marker) if isinstance(right_marker, dict) else None
                )
                empty_sources: list[str] = []
                empty_blocks: list[dict[str, Any]] = []
                detached_left = (
                    detach_runtime_context(merged.get("content"), left_marker_dict)
                    if left_marker_dict is not None
                    else (merged.get("content"), empty_sources, empty_blocks)
                )
                detached_right = (
                    detach_runtime_context(injection.get("content"), right_marker_dict)
                    if right_marker_dict is not None
                    else (injection.get("content"), empty_sources, empty_blocks)
                )
                if detached_left is not None and detached_right is not None:
                    left_content, left_sources, left_blocks = detached_left
                    right_content, right_sources, right_blocks = detached_right
                    merged_content = cls._merge_message_content(left_content, right_content)
                    context_blocks = [*left_blocks, *right_blocks]
                    if context_blocks:
                        merged_content, marker = reattach_runtime_context(
                            merged_content,
                            [*left_sources, *right_sources],
                            context_blocks,
                        )
                        internal_meta = (
                            dict(left_meta_dict) if left_meta_dict is not None else {}
                        )
                        if right_meta_dict is not None:
                            for key, value in right_meta_dict.items():
                                internal_meta.setdefault(key, value)
                        internal_meta[RUNTIME_CONTEXT_MESSAGE_META] = marker
                        merged["_meta"] = internal_meta
                    merged["content"] = merged_content
                else:
                    merged["content"] = cls._merge_message_content(
                        merged.get("content"),
                        injection.get("content"),
                    )
                prepared[-1] = merged
                continue
            prepared.append(injection)
        return prepared

    def prepare_messages_for_model(
        self,
        config: ContextGovernanceConfig,
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Build the normalized model-facing copy of a raw transcript."""
        governed = self.prepare_for_model(config, messages)
        return self._merge_adjacent_user_messages_for_model(governed)

    def prepare_for_model(
        self,
        config: ContextGovernanceConfig,
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        updated = self.strip_placeholder_assistant_messages(messages)
        updated = self.strip_malformed_tool_calls(updated)
        updated = self.drop_orphan_tool_results(updated)
        updated = self.backfill_missing_tool_results(
            updated,
            open_ask_call_id=config.open_ask_call_id,
        )
        return self.apply_tool_result_budget(config, updated)

    def fit_to_budget(
        self,
        config: ContextGovernanceConfig,
        messages: list[dict[str, Any]],
        *,
        tool_definitions: list[dict[str, Any]] | None,
        strict: bool = True,
    ) -> list[dict[str, Any]]:
        """Fit a model-facing copy while keeping the source transcript intact.

        ``strict=False`` returns the best fit even when the system prompt, the
        tools and the newest turn alone are over budget, instead of raising.
        """
        updated = self.snip_history(
            config,
            messages,
            tool_definitions=tool_definitions,
            force=True,
        )
        updated = self.drop_orphan_tool_results(updated)
        updated = self.backfill_missing_tool_results(
            updated,
            open_ask_call_id=config.open_ask_call_id,
        )
        if not strict:
            return updated
        return self.ensure_request_fits(
            config,
            updated,
            tool_definitions=tool_definitions,
        )

    def fit_to_prompt_cap(
        self,
        config: ContextGovernanceConfig,
        messages: list[dict[str, Any]],
        *,
        tool_definitions: list[dict[str, Any]] | None,
        cap_tokens: int,
    ) -> list[dict[str, Any]] | None:
        """Trim a request to ``cap_tokens`` for a model with a small prompt limit.

        The same history snip as ``fit_to_budget`` (older turns go first, tool
        calls stay paired with their results, the newest user turn is always
        kept), against ``cap_tokens`` instead of the context window's budget.
        Returns None when the request already fits. Never raises for size: when
        even the newest turn is over the cap, the smallest legal request is
        returned and the model decides.
        """
        estimated, _source = estimate_prompt_tokens_chain(
            config.provider,
            config.model,
            messages,
            tool_definitions,
        )
        if estimated <= cap_tokens:
            return None
        capped = replace(config, input_budget_tokens=max(1, cap_tokens))
        return self.fit_to_budget(
            capped,
            messages,
            tool_definitions=tool_definitions,
            strict=False,
        )

    def ensure_request_fits(
        self,
        config: ContextGovernanceConfig,
        messages: list[dict[str, Any]],
        *,
        tool_definitions: list[dict[str, Any]] | None,
    ) -> list[dict[str, Any]]:
        """Validate an exact model request without dropping any messages."""
        if not config.context_window_tokens:
            return messages
        budget = self.input_budget(config)
        estimated, source = estimate_prompt_tokens_chain(
            config.provider,
            config.model,
            messages,
            tool_definitions,
        )
        if budget > 0 and estimated <= budget:
            return messages
        raise ContextWindowExceededError(
            session_key=config.session_key,
            estimated_tokens=estimated,
            input_budget=budget,
            source=source,
        )

    def request_pressure(
        self,
        config: ContextGovernanceConfig,
        messages: list[dict[str, Any]],
        usage: LLMUsage | None,
        *,
        usage_matches_messages: bool,
        usage_prefixes_messages: bool,
        tool_definitions: list[dict[str, Any]] | None,
        request_context_tokens: int | None = None,
    ) -> tuple[int, str] | None:
        """Return the authoritative measurement when a request is pressured.

        ``usage_prefixes_messages`` says the request that *usage* was reported
        for is still an unchanged prefix of *messages*. The provider's own
        count for that prefix is then a lower bound for this request, and it
        replaces a local estimate that is lower: a local tokenizer can count
        fewer tokens than the model's, and the trigger would never fire.
        """
        if not config.context_window_tokens:
            return None
        budget = self.input_budget(config)
        if request_context_tokens is not None:
            measured = request_context_tokens
            source = "resumed provider state plus pending messages"
        elif (
            usage_matches_messages
            and usage is not None
            and usage.context_tokens is not None
        ):
            measured = usage.context_tokens
            source = "matching provider usage"
        else:
            measured, source = estimate_prompt_tokens_chain(
                config.provider,
                config.model,
                messages,
                tool_definitions,
            )
            if (
                usage_prefixes_messages
                and usage is not None
                and usage.reported_tokens > 0
                and usage.context_tokens is not None
                and usage.context_tokens > measured
            ):
                measured = usage.context_tokens
                source = "prior provider usage plus pending messages"
        if budget > 0 and measured < budget:
            return None
        return measured, source

    @staticmethod
    def _summary_transcript(
        compaction: ContextCompactionState,
        summary: str,
    ) -> list[dict[str, Any]]:
        """Rebuild only the stable system prefix around a replacement summary."""
        return compaction.transcript_builder(
            replace(
                compaction.transcript_input,
                history=[],
                current_message=None,
                media=None,
                session_summary={
                    "text": summary,
                    "last_active": datetime.now().astimezone().isoformat(),
                },
                runtime_context_blocks=None,
            )
        )

    async def summarize_provider_compaction(
        self,
        state: ModelRequestState,
        response: LLMResponse,
        *,
        current_request_boundary: int | None,
    ) -> None:
        """Materialize the exact input replaced by provider-native compaction."""
        compaction = state.compaction
        if response.provider_compaction_applied:
            # Native compaction can omit results while the local transcript keeps
            # their full text. They no longer prove what the model can read.
            replaced_messages = (
                compaction.accepted_messages
                if response.provider_compaction_scope == "prior_context" and compaction is not None
                else state.messages or []
            )
            state.compacted_tool_results.update(
                message["tool_call_id"] for message in replaced_messages
                if message.get("role") == "tool"
                and isinstance(message.get("tool_call_id"), str)
            )
        if (
            not response.provider_compaction_applied
            or response.provider_compaction_state is None
            or compaction is None
            or compaction.consolidate_provider_compaction is None
        ):
            return

        if response.provider_compaction_scope == "prior_context":
            accepted_messages = compaction.accepted_messages
            transcript_boundary = compaction.raw_accepted_boundary
        elif (
            response.provider_compaction_scope == "current_request"
            and state.messages is not None
            and current_request_boundary is not None
        ):
            accepted_messages = state.messages
            transcript_boundary = current_request_boundary
        else:
            logger.warning(
                "Ignoring provider compaction with missing request-boundary scope for {}",
                state.config.session_key or "default",
            )
            return

        compaction_id = uuid4().hex
        await state.events.emit(
            ContextCompactionEvent(compaction_id=compaction_id, phase="started"),
        )
        try:
            summary = await compaction.consolidate_provider_compaction(
                response.provider_compaction_state,
                deepcopy(accepted_messages),
                compaction.active_summary,
            )
        except (Exception, asyncio.CancelledError) as exc:
            await state.events.emit(
                ContextCompactionEvent(
                    compaction_id=compaction_id,
                    phase="cancelled" if isinstance(exc, asyncio.CancelledError) else "failed",
                ),
            )
            raise
        if not summary:
            await state.events.emit(
                ContextCompactionEvent(compaction_id=compaction_id, phase="failed"),
            )
            return
        compaction.active_summary = summary
        compaction.summary_checkpoint = SessionSummaryCheckpoint(
            summary=summary,
            transcript_boundary=transcript_boundary,
        )
        await state.events.emit(
            ContextCompactionEvent(
                compaction_id=compaction_id,
                phase="succeeded",
            ),
        )

    async def _compact_request_history(
        self,
        state: ModelRequestState,
        compaction: ContextCompactionState,
        messages: list[dict[str, Any]],
        pressure: tuple[int, str],
        *,
        tool_definitions: list[dict[str, Any]] | None,
    ) -> list[dict[str, Any]]:
        """Replace accepted history H with a checkpoint while preserving delta."""
        measured, _source = pressure
        compaction_id = uuid4().hex
        await state.events.emit(
            ContextCompactionEvent(compaction_id=compaction_id, phase="started"),
        )
        try:
            delta_messages = compaction.delta_after_accepted(messages)
            consolidation_prefix = self.prepare_messages_for_model(
                state.config,
                compaction.accepted_messages,
            )
            summary = await compaction.consolidate_history(
                deepcopy(consolidation_prefix),
                compaction.active_summary,
            )
            if not summary:
                raise ContextWindowExceededError(
                    session_key=state.config.session_key,
                    estimated_tokens=measured,
                    input_budget=self.input_budget(state.config),
                    source=_source,
                )

            compaction.active_summary = summary
            # Fresh user input defines the next task. Only ongoing work without
            # new user input needs a temporary instruction to resume after H is replaced.
            continuation = (
                []
                if any(message.get("role") == "user" for message in delta_messages)
                else [{"role": "user", "content": SUMMARY_CONTINUATION_TEXT}]
            )
            prepared = self.prepare_messages_for_model(
                state.config,
                [
                    *self._summary_transcript(compaction, summary),
                    *continuation,
                    *delta_messages,
                ],
            )
            # Responses-style state is append-only. Replacing H with a
            # checkpoint requires a fresh request; a successful response may
            # establish a new provider-owned state at the rewritten boundary.
            state.conversation.replace_transcript(compaction.raw_messages)
            state.usage = None
            prepared = self.ensure_request_fits(
                state.config,
                prepared,
                tool_definitions=tool_definitions,
            )
            compaction.summary_checkpoint = SessionSummaryCheckpoint(
                summary=summary,
                transcript_boundary=compaction.raw_accepted_boundary,
            )
        except (Exception, asyncio.CancelledError) as exc:
            await state.events.emit(
                ContextCompactionEvent(
                    compaction_id=compaction_id,
                    phase="cancelled" if isinstance(exc, asyncio.CancelledError) else "failed",
                ),
            )
            raise
        await state.events.emit(
            ContextCompactionEvent(
                compaction_id=compaction_id,
                phase="succeeded",
            ),
        )
        return prepared

    async def prepare_request(
        self,
        state: ModelRequestState,
        messages: list[dict[str, Any]],
        *,
        tool_definitions: list[dict[str, Any]] | None,
        transcript: list[dict[str, Any]] | None = None,
    ) -> tuple[list[dict[str, Any]], ProviderCallContext | None]:
        """Prepare, compact or fit, and record the exact provider payload."""
        prepared = self.prepare_messages_for_model(state.config, messages)
        model_messages: list[dict[str, Any]] | None = prepared
        supplemental_messages: list[dict[str, Any]] | None = None
        request_context_tokens = None
        if transcript is not None:
            if tool_definitions is None:
                model_messages = None
                supplemental_messages = [prepared[-1]]
            request_context_tokens = state.conversation.estimate_request_context_tokens(
                transcript,
                model_messages=model_messages,
                supplemental_messages=supplemental_messages,
                tool_definitions=tool_definitions,
            )
        usage_matches_messages = (
            state.messages is not None
            and prepared == state.messages
            and tool_definitions == state.tool_definitions
        )
        # Append-only growth since the last measured request: every local
        # rewrite (compaction, message merge, result normalization) breaks the
        # prefix and leaves the local estimate alone.
        usage_prefixes_messages = (
            state.messages is not None
            and tool_definitions == state.tool_definitions
            and _request_extends_measured(state.messages, prepared)
        )
        request_was_fitted = False
        compaction = state.compaction
        if compaction is None:
            pressure = self.request_pressure(
                state.config,
                prepared,
                state.usage,
                usage_matches_messages=usage_matches_messages,
                usage_prefixes_messages=usage_prefixes_messages,
                tool_definitions=tool_definitions,
                request_context_tokens=request_context_tokens,
            )
            if pressure is not None:
                compaction_id = uuid4().hex
                await state.events.emit(
                    ContextCompactionEvent(compaction_id=compaction_id, phase="started"),
                )
                try:
                    prepared = self.fit_to_budget(
                        state.config,
                        prepared,
                        tool_definitions=tool_definitions,
                    )
                except Exception:
                    await state.events.emit(
                        ContextCompactionEvent(compaction_id=compaction_id, phase="failed"),
                    )
                    raise
                await state.events.emit(
                    ContextCompactionEvent(compaction_id=compaction_id, phase="succeeded"),
                )
                request_was_fitted = True
        else:
            pressure = self.request_pressure(
                state.config,
                prepared,
                state.usage,
                usage_matches_messages=usage_matches_messages,
                usage_prefixes_messages=usage_prefixes_messages,
                tool_definitions=tool_definitions,
                request_context_tokens=request_context_tokens,
            )
            if pressure is not None:
                prepared = await self._compact_request_history(
                    state,
                    compaction,
                    messages,
                    pressure,
                    tool_definitions=tool_definitions,
                )
                model_messages = prepared
                supplemental_messages = None
        if state.prompt_cap_tokens is not None:
            # MIT-2378: the turn's model accepts fewer prompt tokens than the
            # configured window. Trim this request for it alone; compaction
            # above kept working against the configured window, so nothing is
            # summarized or persisted because of the smaller model.
            capped = self.fit_to_prompt_cap(
                state.config,
                prepared,
                tool_definitions=tool_definitions,
                cap_tokens=state.prompt_cap_tokens,
            )
            if capped is not None:
                prepared = capped
                request_was_fitted = True
                state.prompt_trimmed = True
        provider_context = (
            state.conversation.prepare_request(
                transcript,
                context_window_tokens=state.config.context_window_tokens,
                model_messages=model_messages,
                supplemental_messages=supplemental_messages,
                resume_state=not request_was_fitted,
            )
            if transcript is not None
            else state.conversation.independent_request_context(
                context_window_tokens=state.config.context_window_tokens,
            )
        )
        if state.events.publish is not None:
            provider_context = replace(
                provider_context or ProviderCallContext(), events=state.events,
            )
        state.messages = deepcopy(prepared)
        state.tool_definitions = deepcopy(tool_definitions)
        return prepared, provider_context

    @staticmethod
    def input_budget(config: ContextGovernanceConfig) -> int:
        if config.input_budget_tokens is not None:
            return config.input_budget_tokens
        if not config.context_window_tokens:
            return 0

        provider_max_tokens = getattr(
            getattr(config.provider, "generation", None),
            "max_tokens",
            4096,
        )
        max_output = config.max_tokens if isinstance(config.max_tokens, int) else (
            provider_max_tokens if isinstance(provider_max_tokens, int) else 4096
        )
        budget = config.context_window_tokens - max_output - SNIP_SAFETY_BUFFER
        return budget if budget > 0 else 0

    @staticmethod
    def normalize_tool_result(
        config: ContextGovernanceConfig,
        tool_call_id: str,
        tool_name: str,
        result: Any,
    ) -> Any:
        result = ensure_nonempty_tool_result(tool_name, result)
        if tool_name in TOOL_RESULT_OFFLOAD_EXEMPT_TOOLS:
            return result

        def persist_text(text: str, call_id: str) -> str:
            content = maybe_persist_tool_result(
                config.workspace,
                config.session_key,
                call_id,
                text,
                max_chars=config.max_tool_result_chars,
            )
            # Persisted references must retain their complete paths.
            return truncate_text(content, config.max_tool_result_chars) if config.workspace is None else content

        original_result: object = result
        try:
            if isinstance(result, str):
                return persist_text(result, tool_call_id)
            if isinstance(result, list):
                result = cast(list[object], result)
                blocks: list[dict[str, Any]] = []
                for raw_block in result:
                    if not isinstance(raw_block, dict):
                        return result
                    block = cast(dict[str, Any], raw_block)
                    if not isinstance(block.get("type"), str):
                        return result
                    if block["type"] == "text" and not isinstance(block.get("text"), str):
                        return result
                    blocks.append(block)
                # Image redaction must not change how neighboring text is normalized.
                return [
                    {**block, "text": persist_text(block["text"], f"{tool_call_id}_text_{index}")}
                    if block["type"] == "text" else block
                    for index, block in enumerate(blocks)
                ]
        except Exception:
            logger.exception(
                "Tool result persist failed for {} in {}; using raw result",
                tool_call_id,
                config.session_key or "default",
            )
            return truncate_text(result, config.max_tool_result_chars) if isinstance(result, str) else original_result
        return result

    @staticmethod
    def strip_placeholder_assistant_messages(
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Remove assistant messages that are compaction placeholders.

        Messages like ``[Previous assistant message omitted.]`` carry no useful
        context for the model and can cause it to repeatedly attempt tool calls
        that previously failed, producing malformed responses in a loop.
        Consecutive same-role messages that result from removal are handled
        downstream by the provider's merge-consecutive logic. Only the
        model-facing copy is repaired; the persisted transcript is untouched
        (a copy is returned, or the same list object when nothing changes).
        """
        updated: list[dict[str, Any]] | None = None
        for idx, msg in enumerate(messages):
            if msg.get("role") != "assistant":
                if updated is not None:
                    updated.append(msg)
                continue
            content = msg.get("content", "")
            text = content if isinstance(content, str) else ""
            is_placeholder = text.strip() in PLACEHOLDER_TEXTS
            has_tool_calls = bool(msg.get("tool_calls"))
            if is_placeholder and not has_tool_calls:
                if updated is None:
                    updated = list(messages[:idx])
                logger.debug(
                    "Stripping placeholder assistant message from history: {!r}",
                    text[:60],
                )
                continue
            if updated is not None:
                updated.append(msg)
        if updated is None:
            return messages
        return updated

    @staticmethod
    def strip_malformed_tool_calls(
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Drop persisted assistant tool_calls whose name is missing/non-string.

        A degenerate tool call (``name=None`` or ``""``) that slipped into the
        saved history before this guard existed gets replayed on every turn and
        makes upstream APIs reject the whole request
        (``messages.content.N.tool_use.name: Input should be a valid string``),
        permanently wedging the session. Removing the bad call here lets the
        existing orphan-result cleanup drop its now-dangling tool result, so a
        polluted session self-heals on its next turn. The persisted transcript
        is left untouched; only the model-facing copy is repaired (a copy is
        returned, or the same list object when nothing changes).
        """
        updated: list[dict[str, Any]] | None = None
        for idx, msg in enumerate(messages):
            if msg.get("role") != "assistant":
                if updated is not None:
                    updated.append(msg)
                continue
            calls = msg.get("tool_calls")
            if not calls:
                if updated is not None:
                    updated.append(msg)
                continue
            kept = [tc for tc in cast(list[Any], calls) if _tool_call_name_is_valid(tc)]
            if len(kept) == len(calls):
                if updated is not None:
                    updated.append(msg)
                continue
            if updated is None:
                updated = [dict(m) for m in messages[:idx]]
            logger.warning(
                "Stripping {} malformed tool_call(s) with missing/non-string "
                "name from assistant history before request",
                len(calls) - len(kept),
            )
            repaired = dict(msg)
            if kept:
                repaired["tool_calls"] = kept
            else:
                repaired.pop("tool_calls", None)
            # An assistant turn with neither content nor any valid tool call is
            # itself invalid upstream; drop it entirely in that case.
            has_content = bool(repaired.get("content"))
            if not kept and not has_content:
                continue
            updated.append(repaired)

        if updated is None:
            return messages
        return updated

    @staticmethod
    def drop_orphan_tool_results(
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Drop invalid tool results before history is sent back to providers."""
        declared: set[str] = set()
        fulfilled: set[str] = set()
        updated: list[dict[str, Any]] | None = None
        for idx, msg in enumerate(messages):
            role = msg.get("role")
            if role == "assistant":
                for tc in cast(list[Any], msg.get("tool_calls") or []):
                    if isinstance(tc, dict):
                        tool_call = cast(dict[str, Any], tc)
                        if tool_call.get("id"):
                            declared.add(str(tool_call["id"]))
            if role == "tool":
                tid = msg.get("tool_call_id")
                tid_str = str(tid) if tid else ""
                if not tid_str or tid_str not in declared or tid_str in fulfilled:
                    if updated is None:
                        updated = [dict(m) for m in messages[:idx]]
                    continue
                fulfilled.add(tid_str)
            if updated is not None:
                updated.append(dict(msg))

        if updated is None:
            return messages
        return updated

    @staticmethod
    def _declared_tool_calls(message: dict[str, Any]) -> list[tuple[str, str]]:
        """``(id, name)`` of an assistant message's tool calls that carry an id."""
        if message.get("role") != "assistant":
            return []
        calls: list[tuple[str, str]] = []
        for tc in cast(list[Any], message.get("tool_calls") or []):
            if not isinstance(tc, dict):
                continue
            tool_call = cast(dict[str, Any], tc)
            if not tool_call.get("id"):
                continue
            name = ""
            func = tool_call.get("function")
            if isinstance(func, dict):
                raw_name = cast(dict[str, Any], func).get("name", "")
                name = raw_name if isinstance(raw_name, str) else str(raw_name)
            calls.append((str(tool_call["id"]), name))
        return calls

    @classmethod
    def backfill_missing_tool_results(
        cls,
        messages: list[dict[str, Any]],
        *,
        open_ask_call_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Give every assistant tool call one result directly after it.

        A call whose result is recorded further down the transcript keeps that
        real result: in this model-facing copy the calling assistant message
        and the results already after it move down to sit just before it. That
        is the shape of an ``ask_user`` answer that arrived after other turns
        ran (a reminder, a captionless image; MIT-2369); the answer stays the
        newest input the model reads. A call with no result anywhere gets a
        synthetic error result, except the open ``ask_user`` question
        (``open_ask_call_id``: ``ask_ledger.open_ask_call``, the rule reply
        routing and the ask ledger use; MIT-2370), shown as waiting for the
        user at its newest ask. The stored transcript is never reordered.

        After a move the scan resumes where the moved block was, so every
        message that shifted up into that place is still repaired. Blocks
        only ever move forward, to just before a result of theirs; the move
        budget is a guard only, and past it the remaining calls get fillers.
        """
        updated = list(messages)
        changed = False
        moves_left = len(updated) * len(updated) + 1
        # The newest message asking it: an older ask reusing the id is not open.
        open_ask = next(
            (
                message
                for message in reversed(messages)
                if (open_ask_call_id, ASK_USER_TOOL_NAME) in cls._declared_tool_calls(message)
            ),
            None,
        ) if open_ask_call_id is not None else None
        index = 0
        while index < len(updated):
            calls = cls._declared_tool_calls(updated[index])
            if not calls:
                index += 1
                continue
            end = index + 1
            present: set[str] = set()
            while end < len(updated) and updated[end].get("role") == "tool":
                tid = updated[end].get("tool_call_id")
                if tid:
                    present.add(str(tid))
                end += 1
            missing = [(call_id, name) for call_id, name in calls if call_id not in present]
            if not missing:
                index = end
                continue
            changed = True
            wanted = {call_id for call_id, _ in missing}
            later: int | None = None
            for position in range(end, len(updated)):
                candidate = updated[position]
                if candidate.get("role") == "tool" and str(candidate.get("tool_call_id") or "") in wanted:
                    later = position
                    break
                # A newer call reusing an id owns any result that follows it.
                wanted -= {call_id for call_id, _ in cls._declared_tool_calls(candidate)}
                if not wanted:
                    break
            if later is not None and moves_left > 0:
                moves_left -= 1
                block = updated[index:end]
                del updated[index:end]
                later -= len(block)
                updated[later:later] = block
                # Resume at the same place: the messages that shifted up into
                # it (and the moved block, when it is reached again) still
                # need checking.
                continue
            for call_id, name in missing:
                waiting = open_ask is not None and updated[index] is open_ask and call_id == open_ask_call_id
                updated.insert(end, {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": name,
                    "content": ASK_USER_WAITING_CONTENT if waiting else BACKFILL_CONTENT,
                })
                end += 1
            index = end
        return updated if changed else messages

    def apply_tool_result_budget(
        self,
        config: ContextGovernanceConfig,
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        updated = messages
        for idx, message in enumerate(messages):
            if message.get("role") != "tool":
                continue
            normalized = self.normalize_tool_result(
                config,
                str(message.get("tool_call_id") or f"tool_{idx}"),
                str(message.get("name") or "tool"),
                message.get("content"),
            )
            if normalized != message.get("content"):
                if updated is messages:
                    updated = [dict(m) for m in messages]
                updated[idx]["content"] = normalized
        return updated

    def snip_history(
        self,
        config: ContextGovernanceConfig,
        messages: list[dict[str, Any]],
        *,
        tool_definitions: list[dict[str, Any]] | None,
        force: bool = False,
    ) -> list[dict[str, Any]]:
        if not messages or (
            not config.context_window_tokens and config.input_budget_tokens is None
        ):
            return messages

        budget = self.input_budget(config)
        if budget <= 0:
            return messages

        if not force:
            estimate, _ = estimate_prompt_tokens_chain(
                config.provider,
                config.model,
                messages,
                tool_definitions,
            )
            if estimate <= budget:
                return messages

        system_messages = [dict(msg) for msg in messages if msg.get("role") == "system"]
        non_system = [dict(msg) for msg in messages if msg.get("role") != "system"]
        if not non_system:
            return messages

        system_tokens = sum(estimate_message_tokens(msg) for msg in system_messages)
        fixed_tokens, _ = estimate_prompt_tokens_chain(
            config.provider,
            config.model,
            system_messages,
            tool_definitions,
        )
        remaining_budget = max(0, budget - max(system_tokens, fixed_tokens))
        kept: list[dict[str, Any]] = []
        kept_tokens = 0
        for message in reversed(non_system):
            msg_tokens = estimate_message_tokens(message)
            if kept and kept_tokens + msg_tokens > remaining_budget:
                break
            kept.append(message)
            kept_tokens += msg_tokens
        kept.reverse()

        return system_messages + self._legal_history_tail(kept, non_system)

    def _legal_history_tail(
        self,
        kept: list[dict[str, Any]],
        non_system: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        fallback = kept if kept else (non_system[-1:] if non_system else [])
        # ``kept`` is a suffix of ``non_system``: turn starts are judged in
        # the whole history, where each message's predecessor is known.
        offset = len(non_system) - len(kept)
        kept = (
            self._user_tail(non_system, first=offset)
            or self._user_tail(non_system, last=True)
            or fallback
        )

        start = find_legal_message_start(kept)
        return kept[start:] if start else kept

    @staticmethod
    def _user_tail(
        messages: list[dict[str, Any]],
        *,
        first: int = 0,
        last: bool = False,
    ) -> list[dict[str, Any]]:
        """``messages`` from its first (or last) turn start at or after ``first``.

        A turn starts at a user message, except one that directly follows an
        ``ask_user`` result: that is the answer's attachment (MIT-2377), or
        input that joined the answering turn, and it belongs with the result
        and its call the way a tool result belongs with its call. History
        never starts there, so the answer is kept or dropped as a whole.
        """
        indexes = range(len(messages) - 1, first - 1, -1) if last else range(first, len(messages))
        for idx in indexes:
            if messages[idx].get("role") != "user":
                continue
            previous = messages[idx - 1] if idx > 0 else None
            if (
                previous is not None
                and previous.get("role") == "tool"
                and previous.get("name") == ASK_USER_TOOL_NAME
            ):
                continue
            return messages[idx:]
        return []
