"""Shared execution loop for tool-using agents."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from collections.abc import Awaitable, Callable, Iterable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from loguru import logger

from nanobot.agent.context import TranscriptInput
from nanobot.agent.context_governance import (
    ContextCompactionState,
    ContextGovernanceConfig,
    ContextGovernor,
    HistoryConsolidator,
    ModelRequestState,
    ProviderCompactionConsolidator,
    TranscriptBuilder,
)
from nanobot.agent.hook import AgentHook, AgentHookContext, AgentRunHookContext
from nanobot.agent.reasoning_policy import escalation_profile
from nanobot.agent.tools.ask import AskUserInterrupt
from nanobot.agent.tools.browser_budget import is_browser_tool
from nanobot.agent.tools.execution import execute_tool_calls
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.agent.turn_provenance import current_turn_provenance, log_recording_failure
from nanobot.events import NO_EVENTS, EventSink
from nanobot.llm_usage.context import (
    LLMUsageSource,
    bind_llm_usage_source,
    bind_llm_usage_turn_id,
    reset_llm_usage_source,
    reset_llm_usage_turn_id,
    source_from_session_key,
)

# Ziggy-local (fork, MIT-202/210/211): Langfuse span helpers. Both are
# no-ops when Langfuse is not configured.
from nanobot.observability import observe_llm_iteration, update_llm_iteration_metadata
from nanobot.providers.base import (
    LLMProvider,
    LLMResponse,
    LLMUsage,
    ProviderConversationState,
    ToolCallRequest,
)
from nanobot.providers.conversation_state import ProviderConversationStateController
from nanobot.providers.inference_gateway import (
    MAX_TOKEN_COUNT,
    PromptTooLong,
    bounded_token_count,
    model_unavailable_message,
    prompt_too_long_message,
    with_prompt_margin,
)
from nanobot.providers.request_context import pin_fallback_route
from nanobot.runtime_release import release_id
from nanobot.session.summary import SessionSummaryCheckpoint
from nanobot.utils.helpers import (
    build_assistant_message,
    estimate_message_tokens,
    estimate_prompt_tokens_chain,
    extract_reasoning,
    strip_reasoning_tags,
)
from nanobot.utils.llm_runtime import LLMRuntime
from nanobot.utils.prompt_templates import render_template
from nanobot.utils.runtime import (
    EMPTY_FINAL_RESPONSE_MESSAGE,
    build_budget_exhausted_finalization_message,
    build_finalization_retry_message,
    build_length_recovery_message,
    is_blank_text,
)

ContinuationCallback = Callable[[], str | None]
CheckpointCallback = Callable[[dict[str, Any]], Awaitable[None]]
InjectionCallback = Callable[[], Awaitable[Iterable[Any] | None]]

_DEFAULT_ERROR_MESSAGE = "Sorry, I encountered an error calling the AI model."
_ARREARAGE_ERROR_MESSAGE = (
    "The AI provider rejected the request because the API key is out of quota or the "
    "account is in arrears. Please top up / check the billing status of your API key and try again."
)
_PERSISTED_MODEL_ERROR_PLACEHOLDER = "[Assistant reply unavailable due to model error.]"
_MAX_EMPTY_RETRIES = 2
_MAX_LENGTH_RECOVERIES = 3
_MAX_INCOMPLETE_RECOVERIES = 2
# Same number of retries the generic length recovery gave a cut-off tool call
# before this branch existed, so nothing that recovered then fails now.
_MAX_TRUNCATED_TOOL_CALL_RECOVERIES = _MAX_LENGTH_RECOVERIES
# ``_meta`` flag on transcript entries that exist only inside one run (the
# cut-off reply and the corrective note). Providers strip ``_meta``; the loop's
# ``_save_turn`` drops flagged entries so they never reach the saved session.
RUN_INTERNAL_META = "run_internal"
_REPEATED_EXEC_RECOVERY_THRESHOLD = 3
_REPEATED_EXEC_STOP_THRESHOLD = 6
_INCOMPLETE_FINAL_RECOVERY_PROMPT = (
    "Your last response ended with an unfinished introduction or only a promise to act. "
    "Complete the answer now, including any questions you intended to ask. "
    "If authorized work is needed, use the available tools and verify the result. "
    "Do not bypass approvals or safety controls. If blocked, explain the blocker. "
    "Do not claim completion without evidence."
)
_REPEATED_EXEC_STOP_MESSAGE = (
    "This run stopped after the same shell command returned "
    "identical output six times, despite recovery prompts. "
    "Review the saved work and continue with a different approach. "
    "This is a repeated-command failure, not a lifetime tool quota."
)
# Hard wall-clock bound on the report that follows a guard stop (repeated exec
# or failing tool): one attempt, never retried. The model is known to go silent
# for 90 s at a time; a report must not hold the turn (and the sequential cron
# scheduler) longer than this.
_REPEATED_EXEC_REPORT_DEADLINE_S = 60.0
_REPEATED_EXEC_FINALIZATION_PROMPT = (
    "This run is being stopped: the same shell command returned identical output "
    "six times in a row. Tools are now disabled. Based only on the conversation "
    "and tool results above, write a concise final report: what was completed "
    "(name any files that were saved), what remains undone, and the best next "
    "step. Do not claim the task is complete unless the evidence above clearly "
    "shows it is complete."
)

# Failing-call guard: consecutive failed calls of a network lookup tool within
# one run. It watches only the tools named here, the ones production data shows
# looping on failures (a model that guesses URLs or rewrites a query when the
# network says no). For every other tool a failure can be the answer: a file
# that is not there, a command that exits non-zero, a denied approval. Those
# never feed a streak and never cause this stop; the step limit is their bound.
# The browser page reader is not listed: it answers with its own failure
# envelope that says what to do next, and it has a per-turn call budget.
_FAILING_GUARD_TOOLS = frozenset({"web_fetch", "web_search"})
# A success of the same tool starts its count again (for the per-site count, a
# success on that site), so a run that mixes successes and failures is not
# stopped. Other tools' results do not reset it: a model that alternates a dead
# site with note-taking is still counted.
#
# A note at 5 failures in a row on one site, or 10 of one tool across sites
# (or of a tool with no site, web_search); the run ends at 15 and 20. The run
# is ended only by a new failure on a streak whose note was in an earlier
# request to the model: a streak that gets no further failures ends nothing.
# The numbers come from replaying the guard over 1010 saved production turns:
# it ends 8 of them, 91 to 367 consecutive failures of web_fetch on one site
# (seven turns) or of web_search (one), each of which ran to the 200-step
# limit, and only one of which made a successful tool call (one) after the
# point of the stop. Ending a site streak at 10 instead of 15 would also have
# ended a turn that fetched three more pages once a rate limit passed.
_FAILING_SITE_NOTE_THRESHOLD = 5
_FAILING_SITE_STOP_THRESHOLD = 15
_FAILING_TOOL_NOTE_THRESHOLD = 10
_FAILING_TOOL_STOP_THRESHOLD = 20
# First words of every failing-tool stop: how the run is classified
# (``cron.work_runner``), so they must not change with the tool or site.
_FAILING_TOOL_STOP_PREFIX = "This run stopped because a tool kept failing"
_SAFE_HOST_RE = re.compile(r"[a-z0-9.-]{1,253}")


_TRUNCATED_TOOL_CALL_STOP_MESSAGE = (
    "This run stopped because the reply hit the output limit while writing a "
    "tool call, four times in a row. The cut-off calls were discarded and not "
    "run. Retry with the work split into smaller steps, for example writing a "
    "large file in parts or generating it with a script."
)


def _run_internal(message: dict[str, Any]) -> dict[str, Any]:
    meta = message.get("_meta")
    merged = dict(meta) if isinstance(meta, dict) else {}
    merged[RUN_INTERNAL_META] = True
    return {**message, "_meta": merged}


def _truncated_tool_call_note(names: list[str]) -> str:
    """Corrective note after a reply was cut off inside a tool call."""
    called = ", ".join(f"`{name}`" for name in names) or "a tool"
    return (
        f"Your previous reply hit the output limit while writing a call to {called}. "
        "The call was cut off, discarded and not run. Do not repeat it in one piece. "
        "Do the work in smaller pieces: for a file, write it in several smaller parts "
        "or generate it with a short script instead of putting the whole content in "
        "one call; for a long command, move the logic into a script file first."
    )


def _restore_outer_whitespace(content: str, original: str | None) -> str:
    """Restore boundary whitespace stripped while cleaning one recovered segment."""
    if not original:
        return content
    leading_size = len(original) - len(original.lstrip())
    trailing_size = len(original) - len(original.rstrip())
    leading = original[:leading_size]
    trailing = original[-trailing_size:] if trailing_size else ""
    return f"{leading}{content}{trailing}"


def _repeated_exec_hint(count: int) -> str:
    """Hint appended to an exec result the model has already seen verbatim."""
    return (
        "\n\n[The same shell command has returned identical output "
        f"{count} times consecutively. Reassess before calling "
        "it again: check whether the proposed change changes anything, "
        "inspect the saved result with another tool, then proceed to "
        "validation/publication if it is already correct. If waiting "
        "for external work, use its status/poll tool instead. "
        "Do not repeat this command unchanged.]"
    )


def _incomplete_final(text: str | None) -> bool:
    """Conservative guard for dangling introductions, not a success judge."""
    text = (text or "").strip()
    if text.endswith(":") and not text.endswith("```"):
        return True
    return len(text) < 400 and bool(re.fullmatch(
        r"(?:Let me|I'll|I’ll|I will) (?:check|look|search|build|implement|create|start|inspect|test|verify) [^\n!?]+[.!]?",
        text, flags=re.IGNORECASE,
    ))


@dataclass
class _ExecProgress:
    """Track consecutive identical successful exec responses within one run."""

    fingerprint: str | None = None
    count: int = 0

    def observe(
        self,
        calls: list[ToolCallRequest],
        results: list[Any],
        events: list[dict[str, Any]],
    ) -> int:
        if (
            len(calls) != 1
            or calls[0].name != "exec"
            or len(results) != 1
            or len(events) != 1
            or events[0].get("status") != "ok"
            or not isinstance(results[0], str)
        ):
            self.fingerprint, self.count = None, 0
            return 0
        payload = json.dumps([calls[0].arguments, results[0]], sort_keys=True, default=str)
        fingerprint = hashlib.sha256(payload.encode()).hexdigest()
        self.count = self.count + 1 if fingerprint == self.fingerprint else 1
        self.fingerprint = fingerprint
        return self.count


def _call_site(arguments: Any) -> str:
    """The site a call targets: the host of its ``url`` argument, or ""."""
    url = cast(dict[str, Any], arguments).get("url") if isinstance(arguments, dict) else None
    if not isinstance(url, str):
        return ""
    try:
        host = (urlsplit(url.strip(" \t\r\n`\"'")).hostname or "").lower()
    except ValueError:
        return ""
    host = host.removeprefix("www.")
    # The host comes from model-written arguments and is quoted back in notes
    # and in the stop line, so anything that is not a plain host name is dropped.
    return host if _SAFE_HOST_RE.fullmatch(host) else ""


def _browser_reader_name(tools: ToolRegistry) -> str | None:
    """The page-reading browser tool offered in this run, if there is one."""
    try:
        definitions = cast(object, tools.get_definitions())
    except Exception:
        return None
    if not isinstance(definitions, list):
        return None
    for definition in cast(list[object], definitions):
        if not isinstance(definition, dict):
            continue
        schema = cast(dict[str, Any], definition)
        function = schema.get("function", schema)
        name = cast(dict[str, Any], function).get("name") if isinstance(function, dict) else None
        if isinstance(name, str) and is_browser_tool(name) and name.endswith("browser_read_page"):
            return name
    return None


@dataclass(frozen=True)
class _FailingStop:
    """Why the failing-call guard is ending the run."""

    tool: str
    site: str
    count: int

    @property
    def detail(self) -> str:
        where = f" for {self.site}" if self.site else ""
        return f"`{self.tool}` failed {self.count} times in a row{where}"

    @property
    def message(self) -> str:
        told = "that site could not be read" if self.site else "to stop"
        return (
            f"{_FAILING_TOOL_STOP_PREFIX}: {self.detail}, and was called again after "
            f"being told {told}. Review what was gathered and continue with a "
            "different source or tool. This is a failing-tool stop, not a lifetime "
            "tool quota."
        )

    @property
    def finalization_prompt(self) -> str:
        return (
            f"This run is being stopped: {self.detail}. Tools are now disabled. Based "
            "only on the conversation and tool results above, write a concise final "
            "report: what was completed or found (name any files that were saved), "
            "what could not be reached, and the best next step. Do not claim the "
            "task is complete unless the evidence above clearly shows it is complete."
        )


def _failing_site_note(tool: str, site: str, count: int, browser_tool: str | None) -> str:
    """Note put in front of a failed result once one site has failed repeatedly."""
    alternative = (
        f"If the site needs a login or blocks plain requests, `{browser_tool}` can "
        "open it; that does not help for pages that do not exist. "
        if browser_tool and tool == "web_fetch"
        else ""
    )
    return (
        f"[`{tool}` has now failed {count} times in a row for {site} in this run. "
        f"{site} cannot be read with `{tool}` in this run: stop calling it for this "
        f"site, including with other URLs. {alternative}Use what you already have, "
        "try a different source, or tell the user what could not be read. The run "
        "will be stopped if these calls keep failing.]"
    )


def _failing_tool_note(tool: str, count: int) -> str:
    """Note put in front of a failed result once a tool has failed repeatedly."""
    return (
        f"[`{tool}` has now failed {count} times in a row in this run. "
        "Stop calling it this way: the same kind of call will keep failing. Use what "
        "you already have, switch to a different tool or approach, or tell the user "
        "what is blocked. The run will be stopped if these calls keep failing.]"
    )


def _with_failing_note(content: Any, note: str) -> Any:
    """Put *note* at the head of an already normalized tool result.

    The head is the part every later size cut keeps (truncation and the
    saved-output preview both keep the start), so the note is added after the
    result was normalized and in front of it.
    """
    if isinstance(content, str):
        return f"{note}\n\n{content}"
    if isinstance(content, list):
        return [{"type": "text", "text": note}, *cast(list[Any], content)]
    return content


def _tool_result_texts(messages: list[dict[str, Any]]) -> list[str]:
    """Text of the tool results that follow the last assistant message."""
    texts: list[str] = []
    for message in reversed(messages):
        role = message.get("role")
        if role == "assistant":
            break
        if role != "tool":
            continue
        content = message.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            for block in cast(list[object], content):
                text = cast(dict[str, Any], block).get("text") if isinstance(block, dict) else None
                if isinstance(text, str):
                    texts.append(text)
    return texts


@dataclass
class _FailingCalls:
    """Track consecutive failing calls of the guarded tools in one run."""

    tools: dict[str, int] = field(default_factory=dict)
    sites: dict[tuple[str, str], int] = field(default_factory=dict)
    # Streaks whose note was found in a request sent to the model;
    # ``(tool, "")`` is the across-sites streak of that tool.
    noted: set[tuple[str, str]] = field(default_factory=set)
    # Notes handed out for the latest batch, not yet seen in a request.
    pending: dict[tuple[str, str], str] = field(default_factory=dict)

    def _count(self, key: tuple[str, str]) -> int:
        return self.sites.get(key, 0) if key[1] else self.tools.get(key[0], 0)

    def confirm_delivered(self, request_messages: list[dict[str, Any]]) -> None:
        """Record which pending notes are in the request the model was sent.

        A note that normalization or the context budget removed is not counted
        as delivered: its streak cannot end the run, and the next failure gets
        the note again.
        """
        if not self.pending:
            return
        texts = _tool_result_texts(request_messages)
        for key, note in self.pending.items():
            if any(note in text for text in texts):
                self.noted.add(key)
        self.pending.clear()

    def observe(
        self,
        calls: list[ToolCallRequest],
        events: list[dict[str, Any]],
        executed_arguments: dict[str, Any],
        tools: ToolRegistry,
    ) -> tuple[dict[int, str], _FailingStop | None]:
        """Count one batch; return the notes due, by call index, and the stop.

        The site comes from the arguments the call was executed with, so a
        call whose arguments the registry repaired counts for the site it
        really reached. The caller adds each note to the result the model will
        receive. The run is stopped only for a streak that fails again in this
        batch and whose note the model was sent before it made these calls: a
        single batch of parallel calls can pass both thresholds at once, and
        the note must come first.
        """
        failed_now: set[tuple[str, str]] = set()
        due: dict[tuple[str, str], int] = {}
        for index, (call, event) in enumerate(zip(calls, events)):
            if call.name not in _FAILING_GUARD_TOOLS:
                continue
            status = event.get("status")
            site = _call_site(executed_arguments.get(call.id, call.arguments))
            keys = [(call.name, "")] + ([(call.name, site)] if site else [])
            if status == "ok":
                self.tools.pop(call.name, None)
                self.sites.pop((call.name, site), None)
                for key in keys:
                    self.noted.discard(key)
                    failed_now.discard(key)
                    due.pop(key, None)
                continue
            if status != "error":
                continue
            failed_now.update(keys)
            self.tools[call.name] = self.tools.get(call.name, 0) + 1
            if site:
                self.sites[(call.name, site)] = self.sites.get((call.name, site), 0) + 1
                if self.sites[(call.name, site)] >= _FAILING_SITE_NOTE_THRESHOLD:
                    due[(call.name, site)] = index
            if self.tools[call.name] >= _FAILING_TOOL_NOTE_THRESHOLD:
                due[(call.name, "")] = index

        browser_tool: str | None = None
        if any(site for _tool, site in due):
            browser_tool = _browser_reader_name(tools)
        notes: dict[int, str] = {}
        for (tool, site), index in due.items():
            count = self._count((tool, site))
            note = (
                _failing_site_note(tool, site, count, browser_tool)
                if site
                else _failing_tool_note(tool, count)
            )
            self.pending[(tool, site)] = note
            notes[index] = f"{notes[index]}\n\n{note}" if index in notes else note

        # Per-site streaks first: they name the site, which is the useful reason.
        for key in sorted(failed_now & self.noted, key=lambda item: (not item[1], item)):
            limit = _FAILING_SITE_STOP_THRESHOLD if key[1] else _FAILING_TOOL_STOP_THRESHOLD
            count = self._count(key)
            if count >= limit:
                return notes, _FailingStop(tool=key[0], site=key[1], count=count)
        return notes, None


def tools_offered_fingerprint(defs: list[dict[str, Any]]) -> tuple[int, str]:
    """(count, 16-hex digest) of the tool set offered on one model call (TP-05).

    The digest is the first 16 hex characters of the sha256 of the definitions
    sorted by tool name and JSON-dumped canonically, so two turns that offer
    the same set hash the same regardless of registry insertion order. Computed
    fresh on every call — a turn's registry can change between iterations
    (MCP reconnects), and a cache would hide exactly that.
    """
    payload = json.dumps(
        sorted(defs, key=lambda d: d.get("function", d).get("name", "")),
        sort_keys=True,
        separators=(",", ":"),
    )
    return len(defs), hashlib.sha256(payload.encode()).hexdigest()[:16]


@dataclass(slots=True)
class AgentRunSpec:
    """Configuration for a single agent execution."""

    initial_messages: list[dict[str, Any]] | None
    tools: ToolRegistry
    runtime: LLMRuntime
    max_iterations: int
    max_tool_result_chars: int
    transcript_input: TranscriptInput | None = None
    transcript_builder: TranscriptBuilder | None = None
    hook: AgentHook | None = None
    error_message: str | None = _DEFAULT_ERROR_MESSAGE
    max_iterations_message: str | None = None
    concurrent_tools: bool = False
    workspace: Path | None = None
    session_key: str | None = None
    provider_retry_mode: str = "standard"
    checkpoint_callback: CheckpointCallback | None = None
    consolidate_history: HistoryConsolidator | None = None
    consolidate_provider_compaction: ProviderCompactionConsolidator | None = None
    injection_callback: InjectionCallback | None = None
    terminal_injection_callback: InjectionCallback | None = None
    continuation_callback: ContinuationCallback | None = None
    finalize_on_max_iterations: bool = True
    provider_state: ProviderConversationState | None = None
    llm_usage_source: LLMUsageSource | None = None
    events: EventSink = NO_EVENTS
    # MIT-1410 (production feat/shared-rooms 1ff35d02): the reasoning profile
    # the loop resolved for this turn ("auto"/"fast"/"think"/...).  The runner
    # never resolves it itself; it is carried here so the bounded auto
    # escalation below can consult the policy without re-reading turn metadata.
    # ``None`` (every non-chat path, and every profile-less chat turn) means
    # "no policy": the hooks never fire and provider defaults stand.
    reasoning_profile: str | None = None
    # True only when the loop's policy decision said this turn may escalate
    # exactly once (requested auto AND resolved fast).  Escalation is
    # one-shot: the runner clears it on the first ladder step and the policy
    # caps the ladder at one rung, so a turn can never climb past ``think``.
    allow_reasoning_escalation: bool = False
    # Ziggy-local (TP-02 / MIT-1853): the turn's effective turn id — the wire
    # ``turn_id`` the client sent (TP-01 puts one on every frame) or, for
    # clients that send none, the id the loop minted at turn start. The loop
    # owns the resolution (design section 1); the runner only carries it so
    # per-call observers (TP-05) can key their rows on the same id the
    # provenance record and the wire frames use.
    turn_id: str | None = None
    # MIT-2370: the open ``ask_user`` call, shown to the model as waiting for
    # the user (``ask_ledger.open_ask_call``, decided by the loop).
    open_ask_call_id: str | None = None
    # MIT-2378: the prompt limit of the turn's model at an inference gateway,
    # when it is below the configured context window. Requests are trimmed to
    # it (with a margin) for that model only; compaction is unaffected.
    max_prompt_tokens: int | None = None


@dataclass(slots=True)
class AgentRunResult:
    """Outcome of a shared agent execution."""

    final_content: str | None
    messages: list[dict[str, Any]]
    tools_used: list[str] = field(default_factory=list)
    usage: LLMUsage | None = None
    # One entry per runner-visible model round. Recovery dispatches needed to
    # produce that round's response are folded into the same usage value.
    round_usages: list[LLMUsage] = field(default_factory=list)
    stop_reason: str = "completed"
    error: str | None = None
    failure_error_kind: str | None = None
    # MIT-2378: what the inference gateway said about a ``model_unavailable``
    # or ``prompt_too_long`` failure (public fields only), for ``turn_end``.
    failure_detail: dict[str, Any] | None = None
    tool_events: list[dict[str, Any]] = field(default_factory=list)
    had_injections: bool = False
    # Terminal tail to emit when the preceding final-content prefix was already streamed.
    pending_stream_content: str | None = None
    provider_state: ProviderConversationState | None = field(default=None, repr=False)
    summary_checkpoint: SessionSummaryCheckpoint | None = field(default=None, repr=False)
    provider_compaction_applied: bool = field(default=False, repr=False)


def _gateway_failure_detail(response: LLMResponse) -> dict[str, Any] | None:
    """The public fields of an inference gateway refusal, for ``turn_end``."""
    unavailable = response.model_unavailable
    if LLMProvider.is_model_unavailable_response(response) and unavailable is not None:
        return {
            "model": unavailable.model,
            "status": unavailable.status,
            "status_code": unavailable.status_code,
            "status_reason": unavailable.status_reason,
            "status_until": unavailable.status_until,
        }
    too_long = response.prompt_too_long
    if LLMProvider.is_prompt_too_long_response(response) and too_long is not None:
        return {
            "model": too_long.model,
            "max_prompt_tokens": bounded_token_count(too_long.max_prompt_tokens),
            "prompt_tokens": bounded_token_count(too_long.prompt_tokens),
        }
    return None


class AgentRunner:
    """Run a tool-capable LLM loop without product-layer concerns."""

    def __init__(self) -> None:
        self.context_governor = ContextGovernor()

    @staticmethod
    def _append_injected_messages(
        messages: list[dict[str, Any]],
        injections: list[dict[str, Any]],
    ) -> None:
        """Append injected messages without rewriting the raw transcript."""
        messages.extend(injections)

    async def _try_drain_injections(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        assistant_message: dict[str, Any] | None,
        injection_cycles: int,
        *,
        conversation_state: ProviderConversationStateController | None = None,
        phase: str = "after error",
        iteration: int | None = None,
        allow_continuation: bool = False,
        wait_at_terminal: bool = False,
        drain_callback: bool = True,
    ) -> tuple[bool, int]:
        """Append one pending-input snapshot and return whether execution continues."""
        injections = await self._drain_injections(spec) if drain_callback else []
        real_injection = bool(injections)
        if not injections and allow_continuation and assistant_message is not None:
            continuation = self._build_continuation_message(spec)
            if continuation is not None:
                injections = [continuation]
        if (
            not injections
            and wait_at_terminal
            and drain_callback
        ):
            injections = await self._drain_injections(spec, terminal=True)
            real_injection = bool(injections)
        if not injections:
            return False, injection_cycles
        if real_injection:
            injection_cycles += 1
        if assistant_message is not None:
            messages.append(assistant_message)
            if iteration is not None:
                checkpoint: dict[str, Any] = {
                    "phase": "final_response",
                    "iteration": iteration,
                    "model": spec.runtime.model,
                    "assistant_message": assistant_message,
                    "completed_tool_results": [],
                    "pending_tool_calls": [],
                }
                if conversation_state is not None:
                    checkpoint["provider_state"] = conversation_state.checkpoint(
                        messages
                    )
                await self._emit_checkpoint(
                    spec,
                    checkpoint,
                )
        self._append_injected_messages(messages, injections)
        if real_injection:
            logger.info(
                "Injected {} follow-up message(s) {} (snapshot {})",
                len(injections), phase, injection_cycles,
            )
        else:
            logger.info("Injected caller-requested continuation {}", phase)
        return True, injection_cycles

    @staticmethod
    def _build_continuation_message(spec: AgentRunSpec) -> dict[str, str] | None:
        callback = spec.continuation_callback
        if callback is None:
            return None
        try:
            content = callback()
        except Exception:
            logger.exception("continuation_callback failed")
            return None
        if content is None or not content.strip():
            return None
        return {"role": "user", "content": content}

    async def _drain_injections(
        self,
        spec: AgentRunSpec,
        *,
        terminal: bool = False,
    ) -> list[dict[str, Any]]:
        """Drain one pending-input snapshot via the injection callback."""
        callback = (
            spec.terminal_injection_callback
            if terminal
            else spec.injection_callback
        )
        if callback is None:
            return []
        try:
            items = await callback()
        except Exception:
            logger.exception("injection_callback failed")
            return []
        if not items:
            return []
        injected_messages: list[dict[str, Any]] = []
        for item in items:
            if item is None:
                continue
            if isinstance(item, dict):
                message_item = cast(dict[str, Any], item)
                if message_item.get("role") == "user" and "content" in message_item:
                    if self._has_injection_content(message_item.get("content")):
                        injected_messages.append(message_item)
                continue
            content = getattr(item, "content") if hasattr(item, "content") else str(item)
            if self._has_injection_content(content):
                injected_messages.append({"role": "user", "content": content})
        return injected_messages

    @staticmethod
    def _has_injection_content(content: Any) -> bool:
        if content is None:
            return False
        if isinstance(content, str):
            return bool(content.strip())
        if isinstance(content, list):
            return bool(cast(list[Any], content))
        return True

    async def run(self, spec: AgentRunSpec) -> AgentRunResult:
        hook = spec.hook or AgentHook()
        messages, compaction = self._initial_transcript_and_compaction(spec)
        context = AgentRunHookContext(messages=deepcopy(messages))
        llm_usage_source_token = bind_llm_usage_source(
            spec.llm_usage_source or source_from_session_key(spec.session_key)
        )
        # TP-05: key llm_usage rows on the same turn id the provenance record
        # and the wire frames use; read back by LLMProvider._observe_llm_call.
        llm_usage_turn_id_token = bind_llm_usage_turn_id(spec.turn_id)

        try:
            await hook.before_run(context)
            result = await self._run_core(spec, hook, messages, compaction)
        except asyncio.CancelledError as exc:
            context.messages = deepcopy(messages)
            context.stop_reason = "cancelled"
            context.error = None
            context.exception = exc
            raise
        except Exception as exc:
            context.messages = deepcopy(messages)
            context.stop_reason = "error"
            context.error = f"Error: {type(exc).__name__}: {exc}"
            context.exception = exc
            await hook.on_error(context)
            raise
        else:
            context.messages = deepcopy(result.messages)
            context.final_content = result.final_content
            context.tools_used = list(result.tools_used)
            context.usage = result.usage
            context.stop_reason = result.stop_reason
            context.error = result.error
            context.tool_events = deepcopy(result.tool_events)
            context.had_injections = result.had_injections
            context.exception = None
            if context.error is not None:
                await hook.on_error(context)
            await hook.after_run(context)
            return result
        finally:
            try:
                context.messages = deepcopy(messages)
                if context.exception is None:
                    await hook.on_finally(context)
                else:
                    try:
                        await hook.on_finally(context)
                    except Exception:
                        logger.exception(
                            "AgentHook.on_finally error after {}",
                            context.stop_reason or "run exception",
                        )
            finally:
                reset_llm_usage_source(llm_usage_source_token)
                reset_llm_usage_turn_id(llm_usage_turn_id_token)

    @staticmethod
    def _initial_transcript_and_compaction(
        spec: AgentRunSpec,
    ) -> tuple[list[dict[str, Any]], ContextCompactionState | None]:
        """Build the initial transcript and its optional compaction state."""
        transcript_input = spec.transcript_input
        if transcript_input is not None:
            if spec.initial_messages is not None:
                raise ValueError("provide either transcript_input or initial_messages, not both")
            transcript_builder = spec.transcript_builder
            if transcript_builder is None:
                raise ValueError("transcript_builder is required with transcript_input")
            return ContextCompactionState.from_transcript(
                transcript_input,
                transcript_builder,
                spec.consolidate_history,
                spec.consolidate_provider_compaction,
            )
        if spec.initial_messages is None:
            raise ValueError("initial_messages is required without transcript_input")
        if spec.consolidate_history is not None:
            raise ValueError("consolidate_history requires transcript_input")
        return list(spec.initial_messages), None

    async def _run_core(
        self,
        spec: AgentRunSpec,
        hook: AgentHook,
        messages: list[dict[str, Any]],
        compaction: ContextCompactionState | None,
    ) -> AgentRunResult:
        final_content: str | None = None
        tools_used: list[str] = []
        usage: LLMUsage | None = None
        round_usages: list[LLMUsage] = []
        error: str | None = None
        failure_error_kind: str | None = None
        failure_detail: dict[str, Any] | None = None
        stop_reason = "completed"
        tool_events: list[dict[str, Any]] = []
        external_lookup_counts: dict[str, int] = {}
        # Per-turn throttle for repeated attempts against the same outside target.
        workspace_violation_counts: dict[str, int] = {}
        empty_content_retries = 0
        incomplete_recovery_count = 0
        truncated_tool_calls = 0
        exec_progress = _ExecProgress()
        failing_calls = _FailingCalls()
        # Segments from one uninterrupted length-recovery chain. Tool work or
        # injected user input starts a new logical answer and clears the chain.
        length_recovery_parts: list[str] = []
        pending_length_segment: tuple[AgentHookContext, str] | None = None
        had_injections = False
        injection_cycles = 0
        pending_stream_content: str | None = None
        conversation_state = ProviderConversationStateController(
            provider=spec.runtime.provider,
            model=spec.runtime.model,
            messages=messages,
            state=spec.provider_state,
            session_id=spec.session_key,
        )
        governance_config = ContextGovernanceConfig(
            provider=spec.runtime.provider,
            model=spec.runtime.model,
            tools=spec.tools,
            workspace=spec.workspace,
            session_key=spec.session_key,
            max_tool_result_chars=spec.max_tool_result_chars,
            context_window_tokens=spec.runtime.context_window_tokens,
            max_tokens=spec.runtime.generation.max_tokens,
            open_ask_call_id=spec.open_ask_call_id,
        )
        request_state = ModelRequestState(
            config=governance_config,
            conversation=conversation_state,
            compaction=compaction,
            events=spec.events,
            prompt_cap_tokens=(
                with_prompt_margin(min(spec.max_prompt_tokens, MAX_TOKEN_COUNT))
                if spec.max_prompt_tokens
                else None
            ),
        )

        async def end_length_segment(*, interrupted: bool) -> None:
            nonlocal pending_length_segment
            if pending_length_segment is None:
                return
            segment_context, segment_content = pending_length_segment
            pending_length_segment = None
            if interrupted:
                length_recovery_parts.clear()
            else:
                messages.append(build_length_recovery_message(segment_content))
            if hook.wants_streaming():
                segment_context.stream_continues_current_message = not interrupted
                await hook.on_stream_end(segment_context, resuming=True)

        for iteration in range(spec.max_iterations):
            # The session inbox cuts a finite snapshot before every model call.
            # This includes follow-ups that arrived before the first request and
            # messages received while the previous request or tools were running.
            drained_before_request, injection_cycles = await self._try_drain_injections(
                spec,
                messages,
                None,
                injection_cycles,
                phase="before model call",
            )
            if drained_before_request:
                had_injections = True
            await end_length_segment(interrupted=drained_before_request)
            # Ziggy-local (fork, MIT-202): one Langfuse span per agent iteration,
            # spanning the provider call AND tool dispatch, so the trace tree reads
            # "turn -> llm-iteration -> generation / tool:<name>". No-op without
            # Langfuse. MIT-210: application exceptions propagate through the span
            # so failed turns are not silently recorded as successful.
            with observe_llm_iteration(iteration=iteration, model=spec.runtime.model):
                context = AgentHookContext(
                    iteration=iteration,
                    messages=messages,
                    session_key=spec.session_key,
                )
                await hook.before_iteration(context)
                request_message_count = len(messages)
                request_messages = (
                    request_state.compaction.request_messages(messages)
                    if request_state.compaction is not None
                    else messages
                )
                # Ziggy-local (fork, MIT-144/MIT-185): wall-clock latency of the
                # provider call, surfaced to hooks via AgentHookContext.latency_ms.
                # monotonic (not perf_counter) so provider-timing tests that patch
                # perf_counter keep their exact call budget.
                _t0 = time.monotonic()
                response, raw_usage = await self._request_model(
                    spec,
                    request_messages,
                    hook,
                    context,
                    request_state=request_state,
                    transcript=messages,
                )
                context.latency_ms = (time.monotonic() - _t0) * 1000
                assert request_state.messages is not None
                messages_for_model = request_state.messages
                failing_calls.confirm_delivered(messages_for_model)
                conversation_state.observe_response(response, messages)
                if request_state.compaction is not None:
                    request_state.compaction.accept_request(
                        messages_for_model,
                        raw_boundary=request_message_count,
                    )
                context.response = response
                context.tool_calls = list(response.tool_calls)

                original_content = response.content
                reasoning_text, cleaned_content = extract_reasoning(
                    response.reasoning_content,
                    response.thinking_blocks,
                    response.content,
                )
                response.content = cleaned_content
                round_usages.append(raw_usage)
                context.usage = raw_usage
                usage = self._merge_usage(usage, raw_usage)
                if reasoning_text and not context.streamed_reasoning:
                    await hook.emit_reasoning(reasoning_text)
                    await hook.emit_reasoning_end()
                    context.streamed_reasoning = True

                if response.should_execute_tools:
                    tool_calls = list(response.tool_calls)
                    # ``ask_user`` pauses the turn: drop anything requested after
                    # it so the model cannot schedule work past the question.
                    ask_index = next((i for i, tc in enumerate(tool_calls) if tc.name == "ask_user"), None)
                    if ask_index is not None:
                        tool_calls = tool_calls[: ask_index + 1]
                    context.tool_calls = list(tool_calls)
                    if hook.wants_streaming():
                        await hook.on_stream_end(context, resuming=True)

                    assistant_message = build_assistant_message(
                        response.content or "",
                        tool_calls=[tc.to_openai_tool_call() for tc in tool_calls],
                        reasoning_content=response.reasoning_content,
                        thinking_blocks=response.thinking_blocks,
                    )
                    assistant_message = conversation_state.project_response_message(
                        assistant_message,
                        response,
                    )
                    messages.append(assistant_message)
                    await self._emit_checkpoint(
                        spec,
                        {
                            "phase": "awaiting_tools",
                            "iteration": iteration,
                            "model": spec.runtime.model,
                            "assistant_message": assistant_message,
                            "completed_tool_results": [],
                            "pending_tool_calls": [tc.to_openai_tool_call() for tc in tool_calls],
                        },
                    )

                    await hook.before_execute_tools(context)

                    executed_arguments: dict[str, Any] = {}
                    results, new_events, fatal_error = await execute_tool_calls(
                        spec.tools,
                        tool_calls,
                        concurrent=spec.concurrent_tools,
                        external_lookup_counts=external_lookup_counts,
                        workspace_violation_counts=workspace_violation_counts,
                        hook=hook,
                        context=context,
                        model_messages=messages_for_model,
                        compacted_tool_results=request_state.compacted_tool_results,
                        executed_arguments=executed_arguments,
                    )
                    repeated_exec = exec_progress.observe(tool_calls, results, new_events)
                    if repeated_exec >= _REPEATED_EXEC_RECOVERY_THRESHOLD:
                        results[0] += _repeated_exec_hint(repeated_exec)
                    failing_notes, failing_stop = failing_calls.observe(
                        tool_calls, new_events, executed_arguments, spec.tools,
                    )
                    tool_events.extend(new_events)
                    tools_used.extend(
                        tool_call.name
                        for tool_call, event in zip(tool_calls, new_events)
                        if event.get("status") in {"ok", "waiting"}
                    )
                    context.tool_results = list(results)
                    context.tool_events = list(new_events)
                    completed_tool_results: list[dict[str, Any]] = []
                    for call_index, (tool_call, result) in enumerate(zip(tool_calls, results)):
                        if isinstance(fatal_error, AskUserInterrupt) and tool_call.name == "ask_user":
                            # The parked turn is resumed by turning the user's
                            # next message into this call's tool result.
                            continue
                        tool_content = self.context_governor.normalize_tool_result(
                            governance_config,
                            tool_call.id,
                            tool_call.name,
                            result,
                        )
                        if call_index in failing_notes:
                            # After normalization and in front: a long error
                            # body cannot push the note out of what is kept.
                            tool_content = _with_failing_note(
                                tool_content, failing_notes[call_index],
                            )
                        tool_message = {
                            "role": "tool",
                            "tool_call_id": tool_call.id,
                            "name": tool_call.name,
                            "content": tool_content,
                        }
                        messages.append(tool_message)
                        completed_tool_results.append(tool_message)
                    if isinstance(fatal_error, AskUserInterrupt):
                        final_content = fatal_error.question
                        stop_reason = "ask_user"
                        context.final_content = final_content
                        context.stop_reason = stop_reason
                        if hook.wants_streaming():
                            # Second stream close for this iteration: the
                            # tool-request branch above already closed the
                            # delta stream with resuming=True once; the ask
                            # path closes it again with resuming=False to mark
                            # the question as delivered. This mirrors the
                            # reference's ask-handling flow (the review thread
                            # noted the reference does "the same"). We do NOT
                            # claim the downstream consumer is idempotent --
                            # it emits a second StreamEndEvent, and whether the
                            # consumer treats the two closes as one turn is
                            # not verified here.
                            await hook.on_stream_end(context, resuming=False)
                        await hook.after_iteration(context)
                        break
                    checkpoint_model_messages = (
                        self.context_governor.prepare_messages_for_model(
                            governance_config,
                            messages,
                        )
                        if response.provider_state is not None
                        else None
                    )
                    await self._emit_checkpoint(
                        spec,
                        {
                            "phase": "tools_completed",
                            "iteration": iteration,
                            "model": spec.runtime.model,
                            "assistant_message": assistant_message,
                            "completed_tool_results": completed_tool_results,
                            "pending_tool_calls": [],
                            "provider_state": conversation_state.checkpoint(
                                messages,
                                model_messages=checkpoint_model_messages,
                            ),
                        },
                    )
                    empty_content_retries = 0
                    truncated_tool_calls = 0
                    length_recovery_parts.clear()
                    guard_stop: tuple[str, str, str] | None = None
                    if repeated_exec >= _REPEATED_EXEC_STOP_THRESHOLD:
                        # Three recovery opportunities preceded this stop.
                        guard_stop = (
                            _REPEATED_EXEC_STOP_MESSAGE,
                            _REPEATED_EXEC_FINALIZATION_PROMPT,
                            "Repeated-exec stop",
                        )
                    elif failing_stop is not None:
                        # The model was told this would not work and kept going.
                        logger.warning(
                            "Failing-tool stop for {}: {}",
                            spec.session_key or "default",
                            failing_stop.detail,
                        )
                        guard_stop = (
                            failing_stop.message,
                            failing_stop.finalization_prompt,
                            "Failing-tool stop",
                        )
                    if guard_stop is not None:
                        # Preserve checkpoints and never report unfinished work
                        # as successful.
                        stop_message, finalization_prompt, label = guard_stop
                        final_content = stop_message
                        if (
                            spec.finalize_on_max_iterations
                            and not spec.runtime.provider.may_add_hosted_tools()
                        ):
                            # One no-tools request so the run ends with what was
                            # done and what remains, not only the stop line. The
                            # stop line stays first: it is how the run is
                            # classified (``work_run``'s ``stopped_repeating``,
                            # the cron failure class).
                            # Skipped when the provider could add hosted tools
                            # (they would run remotely, unseen): bare line then.
                            partial, usage = await self._try_finalize_after_max_iterations(
                                spec,
                                hook,
                                messages,
                                usage,
                                request_state=request_state,
                                round_usages=round_usages,
                                finalization_message={
                                    "role": "user",
                                    "content": finalization_prompt,
                                },
                                iteration=iteration + 1,
                                label=label,
                                single_attempt_deadline_s=_REPEATED_EXEC_REPORT_DEADLINE_S,
                            )
                            if partial:
                                final_content = f"{stop_message}\n\n{partial.strip()}"
                        error = final_content
                        stop_reason = "incomplete_response"
                        self._append_final_message(messages, final_content)
                        context.final_content, context.error = final_content, error
                        context.stop_reason = stop_reason
                        await hook.after_iteration(context)
                        break
                    await hook.after_iteration(context)
                    continue

                if response.has_tool_calls:
                    logger.warning(
                        "Ignoring tool calls under finish_reason='{}' for {}",
                        response.finish_reason,
                        spec.session_key or "default",
                    )

                clean = hook.finalize_content(context, response.content)
                if response.finish_reason == "length" and response.has_tool_calls:
                    # The reply was cut off inside a tool call. The generic
                    # length recovery ("continue from the endpoint") only makes
                    # the model emit the same oversized call again, so tell it
                    # what happened and to split the work. The reasoning
                    # escalation is kept exactly as the generic path does it:
                    # a call that fits only in the larger budget still recovers.
                    escalated = self._escalate_reasoning(spec, trigger="length")
                    if escalated is not None:
                        spec = escalated
                    truncated_tool_calls += 1
                    names = sorted({call.name for call in response.tool_calls if call.name})
                    if hook.wants_streaming():
                        await hook.on_stream_end(
                            context,
                            resuming=truncated_tool_calls <= _MAX_TRUNCATED_TOOL_CALL_RECOVERIES,
                        )
                    if truncated_tool_calls <= _MAX_TRUNCATED_TOOL_CALL_RECOVERIES:
                        logger.warning(
                            "Tool call cut off at the output limit on turn {} for {} ({}/{}); "
                            "asking for smaller steps",
                            iteration,
                            spec.session_key or "default",
                            truncated_tool_calls,
                            _MAX_TRUNCATED_TOOL_CALL_RECOVERIES,
                        )
                        if not is_blank_text(clean):
                            cut_off = conversation_state.project_response_message(
                                build_assistant_message(
                                    clean,
                                    reasoning_content=response.reasoning_content,
                                    thinking_blocks=response.thinking_blocks,
                                ),
                                response,
                            )
                            messages.append(_run_internal(cut_off))
                        messages.append(_run_internal({
                            "role": "user",
                            "content": _truncated_tool_call_note(names),
                        }))
                        await hook.after_iteration(context)
                        continue
                    final_content = _TRUNCATED_TOOL_CALL_STOP_MESSAGE
                    stop_reason = "incomplete_response"
                    error = final_content
                    self._append_final_message(messages, final_content)
                    context.final_content, context.error = final_content, error
                    context.stop_reason = stop_reason
                    await hook.after_iteration(context)
                    break
                if (
                    response.finish_reason
                    not in {"error", "length", "refusal", "content_filter"}
                    and is_blank_text(clean)
                ):
                    # MIT-1410 (production 1ff35d02): an auto turn the policy
                    # resolved to fast re-tries a blank reply once at the next
                    # tier up.  The retry does not consume the empty-retry
                    # budget, and an explicit fast/deep turn never gets here
                    # with an escalation armed.
                    escalated = self._escalate_reasoning(spec, trigger="empty")
                    if escalated is not None:
                        spec = escalated
                        empty_content_retries = 0
                        if hook.wants_streaming():
                            await hook.on_stream_end(context, resuming=False)
                        await hook.after_iteration(context)
                        continue
                    empty_content_retries += 1
                    if empty_content_retries < _MAX_EMPTY_RETRIES:
                        logger.warning(
                            "Empty response on turn {} for {} ({}/{}); retrying",
                            iteration,
                            spec.session_key or "default",
                            empty_content_retries,
                            _MAX_EMPTY_RETRIES,
                        )
                        if hook.wants_streaming():
                            await hook.on_stream_end(context, resuming=False)
                        await hook.after_iteration(context)
                        continue
                    logger.warning(
                        "Empty response on turn {} for {} after {} retries; attempting finalization",
                        iteration,
                        spec.session_key or "default",
                        empty_content_retries,
                    )
                    if hook.wants_streaming():
                        await hook.on_stream_end(context, resuming=False)
                    response = await self._request_finalization_retry(
                        spec,
                        messages_for_model,
                        request_state=request_state,
                        transcript=messages,
                        iteration=iteration,
                    )
                    retry_usage = self._record_request_usage(spec, request_state, response)
                    round_usages.append(retry_usage)
                    usage = self._merge_usage(usage, retry_usage)
                    raw_usage = self._merge_usage(raw_usage, retry_usage)
                    context.response = response
                    context.usage = raw_usage
                    context.tool_calls = list(response.tool_calls)
                    original_content = response.content
                    clean = hook.finalize_content(context, response.content)

                if response.finish_reason == "length":
                    # MIT-1410 (production 1ff35d02): a truncated answer on an
                    # escalation-eligible auto turn -- blank or not, since a
                    # blank truncation lands here rather than in the empty
                    # retry above -- gets its continuation at the next tier
                    # up.  The recovery loop below stays intact; only the
                    # generation of the upcoming requests changes.
                    escalated = self._escalate_reasoning(spec, trigger="length")
                    if escalated is not None:
                        spec = escalated
                    if len(length_recovery_parts) < _MAX_LENGTH_RECOVERIES:
                        length_recovery_parts.append(
                            _restore_outer_whitespace(clean or "", original_content)
                        )
                        logger.info(
                            "Output truncated on turn {} for {} ({}/{}); continuing",
                            iteration,
                            spec.session_key or "default",
                            len(length_recovery_parts),
                            _MAX_LENGTH_RECOVERIES,
                        )
                        messages.append(conversation_state.project_response_message(
                            build_assistant_message(
                                clean,
                                reasoning_content=response.reasoning_content,
                                thinking_blocks=response.thinking_blocks,
                            ),
                            response,
                        ))
                        # The next input snapshot decides whether to continue this
                        # answer or close its stream before answering a new question.
                        pending_length_segment = (context, clean or "")
                        await hook.after_iteration(context)
                        continue

                if response.finish_reason == "stop" and _incomplete_final(clean):
                    incomplete_recovery_count += 1
                    if incomplete_recovery_count <= _MAX_INCOMPLETE_RECOVERIES:
                        logger.warning(
                            "Incomplete final response; retrying ({}/{})",
                            incomplete_recovery_count,
                            _MAX_INCOMPLETE_RECOVERIES,
                        )
                        # Do not save the stub as a completed assistant reply.
                        messages.append({
                            "role": "system",
                            "content": _INCOMPLETE_FINAL_RECOVERY_PROMPT,
                        })
                        if hook.wants_streaming():
                            await hook.on_stream_end(context, resuming=True)
                        await hook.after_iteration(context)
                        continue
                    clean = (
                        "I couldn't finish this response after two automatic retries. "
                        "The task is not confirmed complete. Please retry; any required "
                        "approvals still apply."
                    )
                    stop_reason = "incomplete_response"

                # Some streaming providers recover with a complete response but no
                # content deltas. When an earlier length segment is already visible,
                # emit this terminal segment into the same stream; otherwise the
                # regular full response would duplicate the visible prefix.
                if (
                    length_recovery_parts
                    and hook.wants_streaming()
                    and not context.streamed_content
                    and response.finish_reason != "error"
                    and not is_blank_text(clean)
                ):
                    await hook.on_stream(
                        context,
                        _restore_outer_whitespace(clean or "", original_content),
                    )
                    context.streamed_content = True

                assistant_message: dict[str, Any] | None = None
                if response.finish_reason != "error" and not is_blank_text(clean):
                    assistant_message = build_assistant_message(
                        clean,
                        reasoning_content=response.reasoning_content,
                        thinking_blocks=response.thinking_blocks,
                    )
                    assistant_message = conversation_state.project_response_message(
                        assistant_message,
                        response,
                    )

                # Check for mid-turn injections BEFORE signaling stream end.
                # If injections are found we keep the stream alive (resuming=True)
                # so streaming channels don't prematurely finalize the card.
                can_make_followup_request = (
                    iteration + 1 < spec.max_iterations
                    or spec.finalize_on_max_iterations
                )
                should_continue, injection_cycles = await self._try_drain_injections(
                    spec, messages, assistant_message, injection_cycles,
                    conversation_state=conversation_state,
                    phase="after final response",
                    iteration=iteration,
                    allow_continuation=(
                        response.finish_reason not in {"refusal", "content_filter"}
                    ),
                    wait_at_terminal=(
                        assistant_message is not None
                        and response.finish_reason
                        not in {"error", "length", "refusal", "content_filter"}
                    ),
                    drain_callback=can_make_followup_request,
                )
                if should_continue:
                    had_injections = True

                if hook.wants_streaming():
                    await hook.on_stream_end(context, resuming=should_continue)

                if should_continue:
                    length_recovery_parts.clear()
                    await hook.after_iteration(context)
                    continue

                if response.finish_reason == "error":
                    if LLMProvider.is_model_unavailable_response(response):
                        final_content = model_unavailable_message(
                            response.model_unavailable
                        )
                    elif LLMProvider.is_prompt_too_long_response(response):
                        final_content = prompt_too_long_message(response.prompt_too_long)
                    elif LLMProvider.is_arrearage_response(response):
                        final_content = _ARREARAGE_ERROR_MESSAGE
                    else:
                        final_content = clean or spec.error_message or _DEFAULT_ERROR_MESSAGE
                    stop_reason = "error"
                    error = final_content
                    self._append_model_error_placeholder(messages)
                    context.final_content = final_content
                    context.error = error
                    context.stop_reason = stop_reason
                    await hook.after_iteration(context)
                    should_continue, injection_cycles = await self._try_drain_injections(
                        spec, messages, None, injection_cycles,
                        phase="after LLM error",
                        drain_callback=can_make_followup_request,
                    )
                    if should_continue:
                        had_injections = True
                        length_recovery_parts.clear()
                        continue
                    failure_error_kind = LLMProvider.public_error_kind(response)
                    failure_detail = _gateway_failure_detail(response)
                    break
                if is_blank_text(clean):
                    final_content = EMPTY_FINAL_RESPONSE_MESSAGE
                    stop_reason = "empty_final_response"
                    error = final_content
                    self._append_final_message(messages, final_content)
                    context.final_content = final_content
                    context.error = error
                    context.stop_reason = stop_reason
                    await hook.after_iteration(context)
                    should_continue, injection_cycles = await self._try_drain_injections(
                        spec, messages, None, injection_cycles,
                        phase="after empty response",
                        drain_callback=can_make_followup_request,
                    )
                    if should_continue:
                        had_injections = True
                        length_recovery_parts.clear()
                        continue
                    break

                messages.append(
                    assistant_message
                    or conversation_state.project_response_message(
                        build_assistant_message(
                            clean,
                            reasoning_content=response.reasoning_content,
                            thinking_blocks=response.thinking_blocks,
                        ),
                        response,
                    )
                )
                await self._emit_checkpoint(
                    spec,
                    {
                        "phase": "final_response",
                        "iteration": iteration,
                        "model": spec.runtime.model,
                        "assistant_message": messages[-1],
                        "completed_tool_results": [],
                        "pending_tool_calls": [],
                        "provider_state": conversation_state.checkpoint(messages),
                    },
                )
                if length_recovery_parts:
                    final_content = (
                        "".join(length_recovery_parts)
                        + _restore_outer_whitespace(clean or "", original_content)
                    ).strip()
                else:
                    final_content = clean
                context.final_content = final_content
                context.stop_reason = stop_reason
                await hook.after_iteration(context)
                break
        else:
            stop_reason = "max_iterations"
            terminal_content = None
            if spec.finalize_on_max_iterations:
                # The no-tools finalization is a real model boundary, so include
                # exactly the inputs waiting before that request. Without this
                # request, leave them in the session inbox for its worker.
                drained_after_max_iterations, injection_cycles = (
                    await self._try_drain_injections(
                        spec,
                        messages,
                        None,
                        injection_cycles,
                        phase="before max-iterations finalization",
                    )
                )
                if drained_after_max_iterations:
                    had_injections = True
                await end_length_segment(interrupted=drained_after_max_iterations)
                terminal_content, usage = await self._try_finalize_after_max_iterations(
                    spec,
                    hook,
                    messages,
                    usage,
                    request_state=request_state,
                    round_usages=round_usages,
                )
            else:
                await end_length_segment(interrupted=False)
            if terminal_content is None:
                terminal_content = self._max_iterations_fallback(spec)
            if length_recovery_parts:
                terminal_tail = f"\n\n{terminal_content.lstrip()}"
                final_content = (
                    "".join(length_recovery_parts).rstrip() + terminal_tail
                ).strip()
                pending_stream_content = terminal_tail
            else:
                final_content = terminal_content
            self._append_final_message(messages, terminal_content)

        return AgentRunResult(
            final_content=final_content,
            messages=messages,
            tools_used=tools_used,
            usage=usage,
            round_usages=round_usages,
            stop_reason=stop_reason,
            error=error,
            failure_error_kind=failure_error_kind,
            failure_detail=failure_detail,
            tool_events=tool_events,
            had_injections=had_injections,
            pending_stream_content=pending_stream_content,
            provider_state=conversation_state.finish(messages),
            summary_checkpoint=(
                request_state.compaction.summary_checkpoint
                if request_state.compaction is not None
                else None
            ),
            provider_compaction_applied=request_state.provider_compaction_applied,
        )

    def _build_request_kwargs(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "messages": messages,
            "tools": tools,
            "model": spec.runtime.model,
            "retry_mode": spec.provider_retry_mode,
        }
        generation = spec.runtime.generation
        kwargs["temperature"] = generation.temperature
        kwargs["max_tokens"] = generation.max_tokens
        kwargs["reasoning_effort"] = generation.reasoning_effort
        return kwargs

    async def _request_model(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        hook: AgentHook,
        context: AgentHookContext,
        *,
        request_state: ModelRequestState,
        malformed_retry: bool = False,
        transcript: list[dict[str, Any]] | None,
        prompt_retry: bool = False,
    ) -> tuple[LLMResponse, LLMUsage]:
        tool_definitions = spec.tools.get_definitions()
        self._record_model_call(spec, context.iteration, tool_definitions)
        source_messages = messages
        messages, provider_context = await self.context_governor.prepare_request(
            request_state,
            messages,
            tool_definitions=tool_definitions,
            transcript=transcript,
        )

        kwargs = self._build_request_kwargs(
            spec,
            messages,
            tools=tool_definitions,
        )
        wants_streaming = hook.wants_streaming()

        active_hosted_tools: dict[str, dict[str, Any]] = {}
        native_reasoning_open = False
        native_reasoning_close_task: asyncio.Task[None] | None = None
        request_started_at = 0.0
        first_output_at: float | None = None
        generation_started_at: float | None = None
        generation_elapsed_s = 0.0

        def _generation_delta(delta: str) -> None:
            nonlocal first_output_at, generation_started_at
            if not delta:
                return
            now = time.perf_counter()
            if first_output_at is None:
                first_output_at = now
            if generation_started_at is None:
                generation_started_at = now

        def _pause_generation() -> None:
            nonlocal generation_elapsed_s, generation_started_at
            if generation_started_at is None:
                return
            generation_elapsed_s += max(0.0, time.perf_counter() - generation_started_at)
            generation_started_at = None

        async def _close_native_reasoning() -> None:
            nonlocal native_reasoning_open, native_reasoning_close_task
            if native_reasoning_close_task is None:
                if not native_reasoning_open:
                    return
                native_reasoning_open = False
                native_reasoning_close_task = asyncio.create_task(
                    hook.emit_reasoning_end()
                )

            close_task = native_reasoning_close_task
            cancellation: asyncio.CancelledError | None = None
            while not close_task.done():
                try:
                    await asyncio.shield(close_task)
                except asyncio.CancelledError as exc:
                    cancellation = cancellation or exc
            try:
                close_task.result()
            finally:
                if native_reasoning_close_task is close_task:
                    native_reasoning_close_task = None
            if cancellation is not None:
                raise cancellation

        async def _provider_tool_event(event: dict[str, Any]) -> None:
            if event.get("kind") != "hosted_tool":
                return
            await _close_native_reasoning()
            await hook.on_provider_tool_event(context, event)
            call_id = event.get("call_id")
            if not call_id:
                return
            call_id = str(call_id)
            if event.get("phase") == "start":
                active_hosted_tools[call_id] = dict(event)
            elif event.get("phase") in {"end", "error"}:
                active_hosted_tools.pop(call_id, None)

        if wants_streaming:
            thinking_buf = ""

            async def _stream(delta: str) -> None:
                _generation_delta(delta)
                if delta:
                    context.streamed_content = True
                    await _close_native_reasoning()
                await hook.on_stream(context, delta)

            async def _thinking(delta: str) -> None:
                nonlocal native_reasoning_open, thinking_buf
                if not delta:
                    return
                _generation_delta(delta)
                prev_clean = strip_reasoning_tags(thinking_buf)
                thinking_buf += delta
                new_clean = strip_reasoning_tags(thinking_buf)
                incremental = new_clean[len(prev_clean):]
                if incremental:
                    context.streamed_reasoning = True
                    native_reasoning_open = True
                    await hook.emit_reasoning(incremental)

            async def _stream_recover() -> None:
                _pause_generation()
                await _close_native_reasoning()
                await hook.on_stream_end(context, resuming=True)

            coro = spec.runtime.provider.chat_stream_with_retry(
                **kwargs,
                provider_context=provider_context,
                on_content_delta=_stream,
                on_thinking_delta=_thinking,
                on_tool_call_delta=_provider_tool_event,
                on_stream_recover=_stream_recover,
            )
        else:
            coro = spec.runtime.provider.chat_stream_with_retry(
                **kwargs,
                provider_context=provider_context,
            )

        # Providers bound the wait for each stream event, including reasoning and tool deltas.
        request_started_at = time.perf_counter()
        try:
            response = await coro
        except asyncio.CancelledError:
            _pause_generation()
            await _close_native_reasoning()
            raise
        _pause_generation()
        await _close_native_reasoning()
        if first_output_at is not None:
            response.ttft_ms = max(0, round((first_output_at - request_started_at) * 1000))
        if generation_elapsed_s > 0:
            response.generation_ms = max(1, round(generation_elapsed_s * 1000))
        await self.context_governor.summarize_provider_compaction(
            request_state,
            response,
            current_request_boundary=(len(transcript) if transcript is not None else None),
        )
        request_state.provider_compaction_applied |= response.provider_compaction_applied
        round_usage = self._record_request_usage(spec, request_state, response)
        too_long = response.prompt_too_long
        if (
            not prompt_retry
            and LLMProvider.is_prompt_too_long_response(response)
            and too_long is not None
            # A missing or absurd limit is a malformed refusal: no retry.
            and bounded_token_count(too_long.max_prompt_tokens) is not None
        ):
            # MIT-2378: the gateway refused the prompt as over the model's
            # limit. Trim this turn's requests to that limit (by our own
            # estimate, scaled to the backend's count) and send the same model
            # id once more; a second refusal ends the turn. The stored
            # transcript is untouched and nothing is compacted or summarized.
            cap = self._prompt_cap_after_refusal(spec, messages, tool_definitions, too_long)
            current = request_state.prompt_cap_tokens
            request_state.prompt_cap_tokens = cap if current is None else min(current, cap)
            logger.info(
                "Prompt over the limit of {} ({} > {}); retrying once trimmed to {} tokens",
                spec.runtime.model,
                too_long.prompt_tokens,
                too_long.max_prompt_tokens,
                request_state.prompt_cap_tokens,
            )
            # A fallback candidate's refusal is retried on that candidate.
            with pin_fallback_route(response.fallback_route):
                retry_response, retry_usage = await self._request_model(
                    spec,
                    source_messages,
                    hook,
                    context,
                    request_state=request_state,
                    malformed_retry=malformed_retry,
                    transcript=transcript,
                    prompt_retry=True,
                )
            return retry_response, round_usage + retry_usage
        # chat_stream_with_retry may recover internally, so only fail unfinished
        # hosted calls after the provider returns its final error response.
        if response.finish_reason == "error":
            for event in list(active_hosted_tools.values()):
                await _provider_tool_event({
                    **event,
                    "phase": "error",
                    "result": None,
                    "error": response.content
                    or "Model request failed before the provider-hosted tool completed.",
                })
        dropped, all_dropped, original_finish_reason = (
            self._drop_malformed_tool_calls(response)
        )
        if (
            all_dropped
            and original_finish_reason in ("tool_calls", "function_call")
            and not malformed_retry
        ):
            logger.warning(
                "Retrying LLM request after all {} malformed tool call(s) were dropped",
                dropped,
            )
            retry_messages = self._malformed_tool_call_retry_messages(
                messages, response.content,
            )
            retry_response, retry_usage = await self._request_model(
                spec, retry_messages, hook, context,
                request_state=request_state,
                malformed_retry=True,
                transcript=None,
                # A trimmed retry already spent in this request stays spent.
                prompt_retry=prompt_retry,
            )
            return retry_response, round_usage + retry_usage
        if (
            all_dropped
            and original_finish_reason in ("tool_calls", "function_call")
            and malformed_retry
        ):
            logger.warning(
                "Malformed tool calls persisted after retry; falling back to no-tools request",
            )
            fallback_messages = self._malformed_tool_call_retry_messages(
                messages, response.content,
            )
            fallback_response = await self._request_no_tools(
                spec,
                fallback_messages,
                request_state=request_state,
                iteration=context.iteration,
            )
            fallback_usage = self._record_request_usage(
                spec,
                request_state,
                fallback_response,
            )
            return fallback_response, round_usage + fallback_usage
        return response, round_usage

    @staticmethod
    def _prompt_cap_after_refusal(
        spec: AgentRunSpec,
        refused_messages: list[dict[str, Any]],
        tool_definitions: list[dict[str, Any]] | None,
        refusal: PromptTooLong,
    ) -> int:
        """The prompt budget, in our own estimate, for the trimmed retry.

        ``max_prompt_tokens`` and ``prompt_tokens`` are the backend's own
        counts. When the backend counted more than our estimate of the refused
        request, the limit is scaled down by the same ratio, then a margin is
        kept for the remaining difference between the two tokenizers.
        """
        limit = min(refusal.max_prompt_tokens or 1, MAX_TOKEN_COUNT)
        target = with_prompt_margin(limit)
        backend = refusal.prompt_tokens
        if backend:
            ours, _source = estimate_prompt_tokens_chain(
                spec.runtime.provider,
                spec.runtime.model,
                refused_messages,
                tool_definitions,
            )
            if 0 < ours < backend:
                target = target * ours // backend
        return max(1, target)

    @staticmethod
    def _drop_malformed_tool_calls(
        response: LLMResponse,
    ) -> tuple[int, bool, str | None]:
        """Strip tool calls whose name is missing/non-string from the response.

        Returns (dropped_count, all_dropped, original_finish_reason).

        A degenerate call (name=None or "") cannot be executed, and if it were
        persisted into the assistant message it would be replayed on every
        subsequent turn, causing upstream validation errors
        (``tool_use.name: Input should be a valid string``) that permanently
        wedge the session. Dropping it here keeps it out of execution, the
        assistant message, and the saved history in one place.
        """
        calls = getattr(response, "tool_calls", None)
        if not calls:
            return (0, False, getattr(response, "finish_reason", None))
        valid = [tc for tc in calls if tc.has_valid_name()]
        if len(valid) == len(calls):
            return (0, False, getattr(response, "finish_reason", None))
        dropped = len(calls) - len(valid)
        original_finish_reason = getattr(response, "finish_reason", None)
        logger.warning(
            "Dropped {} malformed tool call(s) with missing/non-string name "
            "from LLM response (finish_reason={!r})",
            dropped,
            original_finish_reason,
        )
        response.tool_calls = valid
        # The opaque candidate still contains every raw function_call item.
        # Advancing it after dropping even one call would replay an unmatched
        # call without a corresponding tool output on the next request.
        response.provider_state = None
        if not valid:
            response.finish_reason = "stop"
        return (dropped, not valid, original_finish_reason)

    @staticmethod
    def _malformed_tool_call_retry_messages(
        messages: list[dict[str, Any]],
        assistant_text: str | None,
    ) -> list[dict[str, Any]]:
        retry_messages = list(messages)
        note = (
            "The previous model response attempted to call tools, but every tool call "
            "was malformed: the tool_use blocks had missing or non-string tool names. "
            "Do not answer with a promise to use tools. Either call the required tools again "
            "using valid tool names from the provided tool list and JSON object inputs, or give "
            "a final answer only if no tool is required."
        )
        if assistant_text:
            note += (
                f"\n\nPrevious assistant text before the malformed calls:\n"
                f"{assistant_text}"
            )
        retry_messages.append({"role": "user", "content": note})
        return retry_messages

    def _escalate_reasoning(self, spec: AgentRunSpec, *, trigger: str) -> AgentRunSpec | None:
        """Take the policy's one permitted escalation step, if there is one.

        Port of production's auto-escalation hook (feat/shared-rooms
        1ff35d02): an ``auto`` turn the policy resolved down to ``fast``
        re-tries a failed response once at the next tier up (``think``).
        The gate is the loop's ``allow_reasoning_escalation`` verdict —
        explicit ``fast``/``deep`` turns never have it, so they never get a
        higher tier than the client asked for.  The step is one-shot: the
        returned spec clears the flag, and the policy ladder itself ends at
        ``think``, so nothing can climb further this run.
        """
        if not spec.allow_reasoning_escalation:
            return None
        stronger = escalation_profile(spec.reasoning_profile or "")
        if stronger is None:
            return None
        logger.info(
            "Reasoning escalation {} -> {} (trigger={}, session={})",
            spec.reasoning_profile,
            stronger.name.value,
            trigger,
            spec.session_key or "default",
        )
        return replace(
            spec,
            runtime=spec.runtime.with_generation_overrides(
                temperature=stronger.temperature,
                max_tokens=stronger.max_tokens,
                reasoning_effort=stronger.reasoning_effort,
            ),
            reasoning_profile=stronger.name.value,
            allow_reasoning_escalation=False,
        )

    async def _request_finalization_retry(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        *,
        request_state: ModelRequestState,
        transcript: list[dict[str, Any]],
        iteration: int,
    ) -> LLMResponse:
        retry_messages = self._finalization_retry_messages(messages)
        response = await self._request_no_tools(
            spec,
            retry_messages,
            request_state=request_state,
            transcript=transcript,
            iteration=iteration,
        )
        request_state.conversation.observe_response(
            response,
            transcript,
            adopt_candidate_state=False,
        )
        return response

    @staticmethod
    def _finalization_retry_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        retry_messages = list(messages)
        retry_messages.append(build_finalization_retry_message())
        return retry_messages

    async def _try_finalize_after_max_iterations(
        self,
        spec: AgentRunSpec,
        hook: AgentHook,
        messages: list[dict[str, Any]],
        usage: LLMUsage | None,
        *,
        request_state: ModelRequestState,
        round_usages: list[LLMUsage],
        finalization_message: dict[str, str] | None = None,
        iteration: int | None = None,
        label: str = "Budget-exhausted",
        single_attempt_deadline_s: float | None = None,
    ) -> tuple[str | None, LLMUsage | None]:
        """One no-tools request for a final report; ``None`` means use the fallback.

        Shared by the max-iterations stop and the guard stops (repeated exec,
        failing tool): each ends a run that did not finish, and each owes the
        user what was done and what remains rather than a bare stop line.
        """
        call_iteration = spec.max_iterations if iteration is None else iteration
        compaction = request_state.compaction
        request_messages = (
            compaction.request_messages(messages)
            if compaction is not None
            else messages
        )
        if finalization_message is None:
            retry_messages = self._budget_exhausted_finalization_messages(request_messages)
        else:
            retry_messages = [*request_messages, finalization_message]
        try:
            # The last iteration's span has closed by now; budget finalization
            # is its own provider call, so it gets its own iteration span and
            # its zero-tool fingerprint lands there (TP-05).
            with observe_llm_iteration(
                iteration=call_iteration, model=spec.runtime.model
            ):
                request = self._request_no_tools(
                    spec,
                    retry_messages,
                    request_state=request_state,
                    transcript=messages if compaction is not None else None,
                    iteration=call_iteration,
                    retry_mode="single" if single_attempt_deadline_s is not None else None,
                )
                if single_attempt_deadline_s is None:
                    response = await request
                else:
                    # wait_for cancels the request at the deadline (the
                    # provider re-raises cancellation), so a silent model
                    # cannot hold the turn past it.
                    response = await asyncio.wait_for(
                        request, timeout=single_attempt_deadline_s
                    )
        except Exception:
            logger.exception(
                "{} finalization failed for {}; using fallback",
                label,
                spec.session_key or "default",
            )
            return None, usage

        raw_usage = self._record_request_usage(spec, request_state, response)
        round_usages.append(raw_usage)
        usage = self._merge_usage(usage, raw_usage)
        if response.finish_reason in {"error", "cancelled"} or response.has_tool_calls:
            logger.warning(
                "{} finalization returned finish_reason='{}' "
                "with {} tool call(s) for {}; using fallback",
                label,
                response.finish_reason,
                len(response.tool_calls),
                spec.session_key or "default",
            )
            return None, usage

        context = AgentHookContext(
            iteration=call_iteration,
            messages=messages,
            response=response,
            usage=raw_usage,
            session_key=spec.session_key,
        )
        clean = hook.finalize_content(context, response.content)
        if is_blank_text(clean):
            return None, usage
        return clean, usage

    @staticmethod
    def _record_model_call(
        spec: AgentRunSpec,
        iteration: int,
        tool_definitions: list[dict[str, Any]],
    ) -> None:
        """Record which tool set one provider call is offered (TP-05).

        Called at every dispatch path -- ``_request_model`` with the registry,
        ``_request_no_tools`` with ``[]`` -- so each provider call yields
        exactly one log line, one ``calls`` entry on the turn's provenance
        record and one update of the open Langfuse iteration span (design
        section 3). Content-free: count + digest only. Provenance is
        observability: any failure here is logged at WARNING and the call
        goes ahead unrecorded.
        """
        try:
            tools_n, tools_sha = tools_offered_fingerprint(tool_definitions)
            release = release_id()
            logger.info(
                "model_call turn={} iter={} tools n={} sha={} profile={} model={} release={}",
                spec.turn_id,
                iteration,
                tools_n,
                tools_sha,
                spec.reasoning_profile,
                spec.runtime.model,
                release,
            )
            provenance_record = current_turn_provenance()
            if provenance_record is not None:
                provenance_record.calls.append(
                    {
                        "iter": iteration,
                        "tools_n": tools_n,
                        "tools_sha": tools_sha,
                        "profile": spec.reasoning_profile,
                        "model": spec.runtime.model,
                    }
                )
            update_llm_iteration_metadata(
                {
                    "gen_ai.operation.name": "chat",
                    "gen_ai.request.model": spec.runtime.model,
                    "gen_ai.conversation.id": spec.session_key or "",
                    "ziggy.turn_id": spec.turn_id or "",
                    "ziggy.tools.offered.count": tools_n,
                    "ziggy.tools.offered.sha": tools_sha,
                    "ziggy.reasoning.profile": spec.reasoning_profile or "",
                    "ziggy.release": release,
                }
            )
        except Exception as exc:
            log_recording_failure("recording a model call", exc)

    async def _request_no_tools(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        *,
        request_state: ModelRequestState,
        transcript: list[dict[str, Any]] | None = None,
        iteration: int,
        retry_mode: str | None = None,
    ) -> LLMResponse:
        self._record_model_call(spec, iteration, [])
        messages, provider_context = await self.context_governor.prepare_request(
            request_state,
            messages,
            tool_definitions=None,
            transcript=transcript,
        )
        kwargs = self._build_request_kwargs(
            spec,
            messages,
            tools=None,
        )
        if retry_mode is not None:
            kwargs["retry_mode"] = retry_mode
        response = await spec.runtime.provider.chat_stream_with_retry(
            **kwargs,
            provider_context=provider_context,
        )
        await self.context_governor.summarize_provider_compaction(
            request_state,
            response,
            current_request_boundary=(len(transcript) if transcript is not None else None),
        )
        request_state.provider_compaction_applied |= response.provider_compaction_applied
        return response

    @staticmethod
    def _budget_exhausted_finalization_messages(
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        retry_messages = list(messages)
        retry_messages.append(build_budget_exhausted_finalization_message())
        return retry_messages

    @staticmethod
    def _max_iterations_fallback(spec: AgentRunSpec) -> str:
        if spec.max_iterations_message:
            return spec.max_iterations_message.format(
                max_iterations=spec.max_iterations,
            )
        return render_template(
            "agent/max_iterations_message.md",
            strip=True,
            max_iterations=spec.max_iterations,
        )

    def _usage_or_estimate(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        response: LLMResponse,
        *,
        tool_definitions: list[dict[str, Any]] | None,
    ) -> LLMUsage:
        usage = response.usage
        if response.finish_reason == "error":
            if usage is None or usage.total_tokens == 0:
                usage = LLMUsage.empty_request()
        elif usage is None or usage.total_tokens == 0:
            usage = self._estimate_response_usage(
                spec,
                messages,
                response,
                tool_definitions=tool_definitions,
            )
        return usage.with_timing(
            generation_ms=response.generation_ms,
            ttft_ms=response.ttft_ms,
        )

    def _record_request_usage(
        self,
        spec: AgentRunSpec,
        state: ModelRequestState,
        response: LLMResponse,
    ) -> LLMUsage:
        assert state.messages is not None
        usage = self._usage_or_estimate(
            spec,
            state.messages,
            response,
            tool_definitions=state.tool_definitions,
        )
        # The count is kept to bound the next request (see request_pressure).
        # A rewritten input or another model's count cannot bound it.
        state.usage = (
            None if response.provider_compaction_applied or response.is_fallback else usage
        )
        return usage

    def _estimate_response_usage(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        response: LLMResponse,
        *,
        tool_definitions: list[dict[str, Any]] | None,
    ) -> LLMUsage:
        prompt_tokens, _ = estimate_prompt_tokens_chain(
            spec.runtime.provider,
            spec.runtime.model,
            messages,
            tool_definitions,
        )
        assistant_message = build_assistant_message(
            response.content or "",
            tool_calls=[tc.to_openai_tool_call() for tc in response.tool_calls],
            reasoning_content=response.reasoning_content,
            thinking_blocks=response.thinking_blocks,
        )
        completion_tokens = estimate_message_tokens(assistant_message)
        return LLMUsage.estimated(
            input_tokens=max(0, prompt_tokens),
            output_tokens=max(0, completion_tokens),
        )

    @staticmethod
    def _merge_usage(
        left: LLMUsage | None,
        right: LLMUsage | None,
    ) -> LLMUsage | None:
        if left is None:
            return right
        if right is None:
            return left
        return left + right

    async def _emit_checkpoint(
        self,
        spec: AgentRunSpec,
        payload: dict[str, Any],
    ) -> None:
        callback = spec.checkpoint_callback
        if callback is not None:
            await callback(payload)

    @staticmethod
    def _append_final_message(messages: list[dict[str, Any]], content: str | None) -> None:
        if not content:
            return
        if (
            messages
            and messages[-1].get("role") == "assistant"
            and not messages[-1].get("tool_calls")
        ):
            if messages[-1].get("content") == content:
                return
            messages[-1] = build_assistant_message(content)
            return
        messages.append(build_assistant_message(content))

    @staticmethod
    def _append_model_error_placeholder(messages: list[dict[str, Any]]) -> None:
        if messages and messages[-1].get("role") == "assistant" and not messages[-1].get("tool_calls"):
            return
        messages.append(build_assistant_message(_PERSISTED_MODEL_ERROR_PLACEHOLDER))
