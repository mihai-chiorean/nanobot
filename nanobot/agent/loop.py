"""Agent loop: the core processing engine."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import dataclasses
import os
import re
import time
import weakref
from collections.abc import Coroutine, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum, auto
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, TypeVar, cast

from loguru import logger

from nanobot.agent import context as agent_context
from nanobot.agent import model_presets as preset_helpers
from nanobot.agent.autocompact import AutoCompact
from nanobot.agent.chat_model import apply_chat_thinking
from nanobot.agent.context import ContextBuilder, PersistedPromptContextResolver, TranscriptInput
from nanobot.agent.cron_turns import CronTurnCoordinator
from nanobot.agent.hook import (
    AgentHook,
    AgentHookContext,
    AgentTurnHookContext,
    AgentTurnHookFactory,
)
from nanobot.agent.memory import Consolidator
from nanobot.agent.memory_index import MemoryIndex, SessionRecallIndexer
from nanobot.agent.model_runtime import ModelRuntimeResolver
from nanobot.agent.progress_hook import PDFPasswordStore
from nanobot.agent.reasoning_policy import (
    ReasoningProfile,
    parse_reasoning_profile,
    resolve_reasoning_profile,
)
from nanobot.agent.runner import RUN_INTERNAL_META, AgentRunner, AgentRunResult, AgentRunSpec
from nanobot.agent.skills import skill_file_sha
from nanobot.agent.subagent import SubagentManager
from nanobot.agent.tools.ask import (
    ask_user_call_id_from_messages,
    ask_user_options_from_messages,
    ask_user_outbound,
    ask_user_unanswerable,
)
from nanobot.agent.tools.audit import AuditLogger
from nanobot.agent.tools.context import (
    ZIGGY_PARK_ATTRIBUTE,
    RequestContext,
    bind_request_context,
    bind_turn_idempotency_scope,
    current_request_context,
    reset_request_context,
    reset_turn_idempotency_scope,
)
from nanobot.agent.tools.exec_session import ExecSessionManager
from nanobot.agent.tools.execution import record_denied_call
from nanobot.agent.tools.file_state import FileStateStore, bind_file_states, reset_file_states
from nanobot.agent.tools.message import capture_message_deliveries
from nanobot.agent.tools.publish_file import (
    PublishFileTurn,
    bind_publish_file_turn,
    reset_publish_file_turn,
)
from nanobot.agent.tools.read_only import read_only_turn
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.agent.tools.runtime_control import AgentRuntimeControl

# Ziggy-local (fork, MIT-1014): marker for the trusted user `!<command>` path.
from nanobot.agent.tools.shell import USER_SHELL_COMMAND_ATTR
from nanobot.agent.turn_authority import (
    ABSENT,
    DENY_ALL,
    REFUSED_SESSION_COMMANDS,
    TURN_AUTHORITY_METADATA_KEY,
    UNRESTRICTED,
    AuthorityRefused,
    TurnAuthority,
    TurnGrant,
    authority_refused_message,
    parse_turn_grant,
    resolve,
)
from nanobot.agent.turn_delivery import (
    AUTHORITY_REFUSED_STOP_REASON,
    TurnDelivery,
    TurnDeliveryFactory,
)
from nanobot.agent.turn_delivery import TurnRoute as TurnRoute
from nanobot.agent.turn_hooks import AgentTurnHookSpec, build_agent_turn_hook
from nanobot.agent.turn_provenance import (
    TurnProvenance,
    account_intent,
    bind_turn_provenance,
    current_turn_provenance,
    log_recording_failure,
    reset_turn_provenance,
    save_to_session,
)
from nanobot.bus.events import (
    INBOUND_META_INBOX_REDELIVERY,
    INBOUND_META_USER_SHELL,
    InboundMessage,
    OutboundMessage,
)
from nanobot.bus.outbound_events import (
    ProgressEvent,
    StreamDeltaEvent,
    StreamedResponseEvent,
    StreamEndEvent,
)
from nanobot.bus.queue import MessageBus
from nanobot.command import CommandContext, CommandRouter, register_builtin_commands
from nanobot.command.router import DIRECT_TURN, normalize_command_text
from nanobot.config.schema import AgentDefaults, ModelPresetConfig
from nanobot.events import NO_EVENTS, AgentEvent, EventSink
from nanobot.llm_usage.context import source_from_request

# Ziggy-local (fork, MIT-202): Langfuse turn span.
from nanobot.observability import observe_turn
from nanobot.providers.base import (
    LLMProvider,
    LLMUsage,
    ProviderConversationState,
    ToolCallRequest,
)
from nanobot.providers.factory import ProviderSnapshot
from nanobot.providers.gateway_models import find_gateway_models
from nanobot.providers.request_context import (
    reset_scheduling_class,
    scheduling_class_for_turn,
    set_scheduling_class,
)
from nanobot.runtime_context import (
    RUNTIME_CONTEXT_HISTORY_META,
    RUNTIME_CONTEXT_MESSAGE_META,
    RuntimeContextBlock,
    RuntimeContextProvider,
    append_runtime_context,
    resolve_runtime_context,
    runtime_context_blocks_from_metadata,
)
from nanobot.security.workspace_access import (
    WorkspaceScopeResolver,
    bind_workspace_scope,
    reset_workspace_scope,
)
from nanobot.session import turn_continuation
from nanobot.session.ask_ledger import (
    ASK_ANSWER_HELD_INBOUND_META,
    ASK_ANSWER_SOURCE_KEY,
    ASK_ANSWER_TURN_ID_KEY,
    ASK_USER_CALL_ID_OUTBOUND_META,
    answer_held,
    ask_answer_target,
    open_ask_call,
)
from nanobot.session.automation_turns import automation_history_overrides
from nanobot.session.chat_model import (
    REASON_MODEL_REMOVED,
    ChatModelResolution,
    Scope,
    chat_model_from_metadata,
    prompt_cap_tokens,
    resolve_chat_model,
)
from nanobot.session.goal_state import goal_state_runtime_lines, sustained_goal_active
from nanobot.session.history_visibility import HIDDEN_HISTORY_META
from nanobot.session.keys import UNIFIED_SESSION_KEY, remember_last_channel
from nanobot.session.manager import SESSION_CACHE_MAX_SIZE, Session, SessionManager
from nanobot.session.model_selection import (
    SESSION_MODEL_PRESET_METADATA_KEY,
    model_preset_from_metadata,
)
from nanobot.session.recovery import (
    PENDING_FOLLOWUP_ID_KEY,
    PENDING_USER_TURN_SOURCES_KEY,
    RECOVERY_INBOUND_METADATA_KEY,
    RecoveryAdmission,
    acknowledge_pending_followups,
    inbound_receipt,
    pending_followups,
    receipt_holder,
    record_pending_followup,
    remember_finished_receipts,
    restore_pending_interruption,
    restore_runtime_checkpoint,
)
from nanobot.session.summary import (
    SessionSummary,
    SessionSummaryCheckpoint,
)
from nanobot.triggers.local_turns import LocalTriggerTurnCoordinator
from nanobot.utils.activity_history import KEY as ACTIVITY_HISTORY_KEY
from nanobot.utils.activity_history import record_tool_activity
from nanobot.utils.cancellation import task_is_cancelling
from nanobot.utils.document import reference_non_image_attachments
from nanobot.utils.helpers import image_placeholder_text
from nanobot.utils.llm_runtime import LLMRuntime
from nanobot.utils.progress_events import output_events
from nanobot.utils.runtime import (
    EMPTY_FINAL_RESPONSE_MESSAGE,
)
from nanobot.webui.first_message_model import (
    admit_first_message_choice,
    strip_first_message_choice,
)
from nanobot.webui.metadata import WEBSOCKET_TURN_OWNER_METADATA_KEY, WEBUI_TURN_METADATA_KEY
from nanobot.webui.session_identity import webui_session_key
from nanobot.work.context import reset_work_context, set_work_context
from nanobot.work.store import WorkStore

if TYPE_CHECKING:
    from nanobot.config.schema import (
        ChannelsConfig,
        Config,
        ProviderConfig,
        ToolsConfig,
    )
    from nanobot.cron.service import CronService
    from nanobot.triggers.local_store import LocalTriggerStore

# MIT-2406: stop reasons of a turn that answered its user. Only these record
# the turn's inbox receipts as finished; every other reason (``error``,
# ``tool_error``, ``empty_final_response``, ``incomplete_response``,
# ``cancelled`` and any added later) keeps today's redelivery behaviour.
_ANSWERED_STOP_REASONS = frozenset({"completed", "max_iterations", "ask_user"})
# Set on a turn's inbound messages when its completing save failed.
_TURN_NOT_PERSISTED_META = "_turn_not_persisted"

_T = TypeVar("_T")
_SUBAGENT_PROVIDER_TASK_META = "subagent_provider_task_id"
_SUBAGENT_TERMINAL_WAIT_SECONDS = 300.0
# MIT-1811: cadence of AgentLoop.wait_idle during the gateway shutdown drain.
_SHUTDOWN_IDLE_POLL_SECONDS = 0.5


class AskAnswerNotSavedError(RuntimeError):
    """MIT-2369: an accepted ``ask_user`` answer could not be stored.

    The turn fails before the model runs and the question stays waiting.
    Carries only the session key: never the answer.
    """


class TurnKind(Enum):
    USER = auto()
    SYSTEM = auto()

# Only Mihai can modify system internals (architecture, skills, prompts, code)
OWNER_USER_ID = "1476998117906845890"

# Patterns that indicate system modification intent (checked against user messages)
_SYSTEM_MOD_PATTERNS = [
    # Architecture
    r"update\s+architecture", r"modify\s+architecture", r"change\s+architecture",
    # Skills / plugins
    r"(add|install|create|remove|delete|uninstall)\s+(a\s+)?(skill|plugin|extension|tool)",
    # System prompts / personality
    r"(change|modify|update|edit|rewrite)\s+(your|the|ziggy.s?|nanobot.s?)?\s*(system\s+prompt|personality|soul|identity|instructions|behavior)",
    r"(change|modify|update)\s+.*SOUL\.md",
    r"(change|modify|update)\s+.*AGENTS\.md",
    # Code changes to nanobot itself
    r"(change|modify|edit|update|rewrite)\s+(your|the|ziggy.s?|nanobot.s?)?\s*(source\s+)?code",
]

_compiled_system_mod = [re.compile(p, re.IGNORECASE) for p in _SYSTEM_MOD_PATTERNS]


def is_system_modification(content: str) -> bool:
    """Check if message requests system-level changes (skills, prompts, code, config)."""
    text = content.strip()
    for pattern in _compiled_system_mod:
        if pattern.search(text):
            return True
    return False


# Design section 2: a release id must match the collector's service.version
# rule; anything else records as "unknown".
_PROVENANCE_RELEASE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")


def _provenance_release_id() -> str:
    """Release id for the provenance record (TP-02, design section 2).

    Reads ``nanobot.runtime_release`` (added by TP-03) lazily so a tree
    without the module — and any raise inside it — records "unknown" instead
    of failing the turn.
    """
    try:
        from nanobot import runtime_release
    except ImportError:
        return "unknown"
    try:
        value = runtime_release.release_id()
    except Exception:
        logger.warning("runtime_release.release_id() failed; recording release as unknown")
        return "unknown"
    if isinstance(value, str) and _PROVENANCE_RELEASE_RE.fullmatch(value):
        return value
    return "unknown"


def _effective_turn_id(
    *metadatas: Mapping[str, Any] | None, fallback: str
) -> str:
    """The turn id everything keys on (TP-02, design section 1).

    The wire ``turn_id`` (``WEBUI_TURN_METADATA_KEY``) from the first mapping
    that carries one, else the id the loop minted at turn start. The loop
    passes the routed delivery metadata first: ``WebuiTurnRoutePolicy`` mints
    the wire id of an independently dispatched turn (a late subagent result)
    there, not on the inbound message, and that routed id is the one the
    client sees on every frame.
    """
    for metadata in metadatas:
        wire_turn_id = (metadata or {}).get(WEBUI_TURN_METADATA_KEY)
        if isinstance(wire_turn_id, str) and wire_turn_id:
            return wire_turn_id
    return fallback


@contextmanager
def _provenance_boundary(what: str) -> Iterator[None]:
    """Provenance is observability: a failure recording it never fails a turn.

    Any exception inside is logged at WARNING and swallowed, so the answer is
    still persisted and delivered without (or with a partial) record.
    """
    try:
        yield
    except Exception as exc:
        log_recording_failure(what, exc)


@dataclass
class TurnContext:
    msg: InboundMessage
    session_key: str
    turn_id: str
    runtime: LLMRuntime | None
    kind: TurnKind
    delivery: TurnDelivery
    original_user_text: str | None = None
    # Ziggy-local (TP-02 / MIT-1853): the effective turn id, resolved once at
    # turn start (``_effective_turn_id``) and used by the provenance record,
    # the run spec and the saved assistant row alike.
    effective_turn_id: str = ""
    session: Session | None = None

    history: list[dict[str, Any]] = field(default_factory=list)
    transcript_input: TranscriptInput | None = None
    # Set when this user turn answers a parked ``ask_user`` question: the id
    # of the pending tool call. The answer is stored as that call's tool
    # result before the model runs (MIT-2369), never as a fresh user message.
    ask_user_resume_id: str | None = None
    # MIT-2370: the question still open when this turn was built
    # (``ask_ledger.open_ask_call``); the model is shown it as waiting.
    open_ask_call_id: str | None = None
    # Whether a reply was held back from answering when this message arrived
    # (``ask_ledger.answer_held``: a turn or a recovery decision was pending).
    # Read before this turn closes anything an interruption left behind, so
    # the runtime routes the reply by the same state the ask ledger reported
    # then (MIT-2369).
    answer_held_at_arrival: bool = False
    initial_messages: list[dict[str, Any]] | None = field(default=None, repr=False)
    provider_state: ProviderConversationState | None = field(default=None, repr=False)
    request_context: RequestContext | None = None
    # MIT-1827: the authority admission resolved for this turn
    # (``_admit_turn_authority``). Every RequestContext the turn builds
    # carries it. A refusal is held in ``authority_refusal`` (with
    # ``DENY_ALL`` here) so commands still run; ``_build_turn`` raises it
    # before any tool definition is built or model request sent.
    authority: TurnAuthority = UNRESTRICTED
    authority_refusal: AuthorityRefused | None = None
    # Set on a refused Work turn that would have answered the parked question
    # (``_record_authority_refusal``): the task keeps waiting on it.
    authority_refused_answer: bool = False
    # SR-11: the turn's idempotency scope, resolved and persisted on the
    # session by ``_build_turn`` before any tool runs; bound as a context var
    # around the runner so MCP write calls key on it without polluting the
    # caller-visible RequestContext metadata.
    idempotency_scope: str | None = None
    runtime_context_blocks: list[RuntimeContextBlock] = field(default_factory=list)
    attributes: dict[str, Any] = field(default_factory=dict)

    # MIT-2378: the gateway model this turn resolved to (None without an
    # inference gateway). Lives on the turn, never on the shared loop.
    chat_model: ChatModelResolution | None = None
    # MIT-2378: the session's own runtime when ``runtime`` carries a chat's
    # gateway model instead; titles, compaction and spawned background work
    # use it. None when the two are the same.
    auxiliary_runtime: LLMRuntime | None = None

    final_content: str | None = None
    all_messages: list[dict[str, Any]] = field(default_factory=list)
    stop_reason: str = ""
    failure_error_kind: str | None = None
    failure_detail: dict[str, Any] | None = None
    streamed_content: bool = False

    input_persisted_early: bool = False
    save_skip: int = 0
    # Server-owned publication capability for this turn (MIT-1030). ``None``
    # means the conversation may not publish files at all; the binding is
    # installed only around the runner call and released on every exit path.
    publish_file_turn: PublishFileTurn | None = None

    outbound: OutboundMessage | None = None
    suppress_response: bool = False

    events: EventSink = NO_EVENTS
    streaming: bool = False
    on_runtime_admitted: Callable[[LLMRuntime], Awaitable[None]] | None = None

    pending_queue: asyncio.Queue[InboundMessage] | None = None
    pending_summary: SessionSummary | None = None
    summary_checkpoint: SessionSummaryCheckpoint | None = None
    provider_compaction_applied: bool = False
    # Ziggy-local (MIT-1486): websocket follow-ups the pending-queue drain
    # absorbed into THIS turn (``_drain_pending`` / ``_try_drain_injections``),
    # as opposed to the message that started the turn. Populated by
    # ``_run_agent_loop`` as it runs; the caller marks each one's durable
    # ChatInboxStore receipt processed alongside the root message once the
    # turn actually completes, so ``_recover_chat_inbox`` on the next gateway
    # start does not republish an already-answered follow-up as a fresh turn.
    injected_messages: list[InboundMessage] = field(default_factory=list, repr=False)

    ephemeral: bool = False
    run_extra_hooks_for_ephemeral: bool = False
    hooks: list[AgentHook] = field(default_factory=list)
    hook_factories: list[AgentTurnHookFactory] = field(default_factory=list)
    turn_scopes: list[AbstractContextManager[Any]] = field(default_factory=list)
    tools: ToolRegistry | None = None

    turn_wall_started_at: float = field(default_factory=time.time)
    visible_run_started_at: float | None = None
    turn_latency_ms: int | None = None
    usage: LLMUsage | None = None

    def require_runtime(self) -> LLMRuntime:
        """Return the runtime established by the BUILD stage."""
        if self.runtime is None:
            raise RuntimeError("turn runtime is not initialized; BUILD must run before this stage")
        return self.runtime

    def require_session(self) -> Session:
        """Return the session established by the RESTORE stage."""
        if self.session is None:
            raise RuntimeError("turn session is not initialized; RESTORE must run before this stage")
        return self.session



class _ZiggyTurnHook(AgentHook):
    """Ziggy-local (fork): per-turn telemetry + Discord progress heartbeat.

    Re-applied on top of upstream's turn-hook architecture. The pre-upgrade
    fork carried this as ``_LoopHook`` wired into the old callback pipeline
    (``on_progress`` / ``on_stream`` / ``on_status`` positional callbacks);
    upstream replaced that pipeline with typed events plus per-turn hook
    factories, so the same behaviour now attaches through
    :data:`AgentTurnHookFactory`.

    Two things live here:

    * **LLM telemetry** (MIT-144 / MIT-185 / MIT-202) — Prometheus latency
      histogram plus an ``audit.jsonl`` ``log_llm_call`` record per iteration.
    * **Progress heartbeat** — one evolving ``_status_delta`` message per turn
      so Discord shows "thinking" / "running <tool>" / the latest reasoning
      sentence instead of a silent gap. Published straight onto the bus, which
      decouples it from the old callback plumbing.
    """

    def __init__(self, loop: "AgentLoop", turn: AgentTurnHookContext) -> None:
        super().__init__()
        self._loop = loop
        self._channel = turn.channel
        self._chat_id = turn.chat_id
        self._metadata = dict(turn.metadata or {})
        self._session_key = turn.session_key
        self._wants_status = bool(self._metadata.get("_wants_stream"))
        # MIT-1849 (TP-08): the turn's resolved runtime, captured where the
        # hook is built (inside the turn's bound request context). A session
        # pinned to a model preset answers under a different model than the
        # loop default, and the llm_call rows must say which one.
        request_ctx = current_request_context()
        self._runtime_model = (
            request_ctx.runtime.model
            if request_ctx is not None and request_ctx.runtime is not None
            else None
        )

    async def _status(self, text: str) -> None:
        if not self._wants_status:
            return
        meta = dict(self._metadata)
        # Keyed by chat_id only (no _stream_id) so the status message survives
        # tool-call segment boundaries and keeps updating in place.
        meta["_status_delta"] = True
        try:
            await self._loop.bus.publish_outbound(
                OutboundMessage(
                    channel=self._channel,
                    chat_id=self._chat_id,
                    content=text,
                    metadata=meta,
                )
            )
        except Exception:
            pass

    async def before_iteration(self, context: AgentHookContext) -> None:
        from nanobot.utils.helpers import pick_thinking_emoji
        label = "Getting started..." if context.iteration == 0 else "Thinking..."
        await self._status(f"{pick_thinking_emoji()} {label}")

    async def before_execute_tools(self, context: AgentHookContext) -> None:
        if not context.tool_calls:
            return
        from nanobot.utils.helpers import pick_tool_emoji, summarize_tool_call
        tc0 = context.tool_calls[0]
        summary = summarize_tool_call(tc0.name, tc0.arguments or {})
        if len(context.tool_calls) > 1:
            summary += f" (+{len(context.tool_calls) - 1} more)"
        await self._status(f"{pick_tool_emoji()} {summary}")

    async def after_iteration(self, context: AgentHookContext) -> None:
        response = context.response
        latency_ms = context.latency_ms
        usage = context.usage

        if latency_ms is not None:
            try:
                from nanobot.dashboard.server import _PROM_AVAILABLE
                if _PROM_AVAILABLE:
                    from nanobot.dashboard.server import PROM_LLM_DURATION
                    PROM_LLM_DURATION.observe(latency_ms)
            except Exception:
                pass

        try:
            self._loop._audit_logger.log_llm_call(
                session_id=self._chat_id,
                channel=self._channel,
                model=self._runtime_model or self._loop.model,
                # 0.3.0's LLMUsage names these input_tokens/output_tokens; the
                # 0.2.x prompt_tokens/completion_tokens names logged null (MIT-1470).
                tokens_in=getattr(usage, "input_tokens", None),
                tokens_out=getattr(usage, "output_tokens", None),
                latency_ms=latency_ms,
                ttft_ms=getattr(response, "ttft_ms", None) if response else None,
            )
        except Exception:
            pass

        # Surface the latest complete reasoning sentence, but only while the
        # loop is still calling tools. On a final-content iteration the answer
        # is already streaming into the channel buffer and clobbering it here
        # would replace real response text with a reasoning snippet.
        if response is not None and context.tool_calls:
            rc = getattr(response, "reasoning_content", None)
            if rc:
                from nanobot.utils.helpers import extract_latest_sentence, pick_thinking_emoji
                sentence = extract_latest_sentence(rc)
                if sentence:
                    await self._status(f"{pick_thinking_emoji()} {sentence}")


class _TurnProvenanceHook(AgentHook):
    """TP-09 (MIT-1870): count the turn's "Used:" source families; TP-06
    (MIT-1867): note SKILL.md files the model read.

    Feeds the turn's :class:`TurnProvenance` record from the executed tool
    call's tool object. Counting only in ``after_execute_tool`` /
    ``on_execute_tool_error`` is what keeps calls refused before dispatch
    (``prepare_call`` denials, the repeated-lookup and browser-budget
    guards) out of the counts: those never reach either callback because no
    tool ran. The tool object (not the wire name) decides the family, so a
    connector wrapper whose wire name embeds another server key still maps
    correctly.
    """

    def __init__(self, record: TurnProvenance, tools: ToolRegistry | None) -> None:
        super().__init__()
        self._record = record
        self._tools = tools

    def _tool_object(self, tool_call: ToolCallRequest, tool: Any) -> Any:
        if tool is not None:
            return tool
        # The registry returned no prepared tool (custom registry); resolve
        # the same object the runner dispatched against by name.
        return self._tools.get(tool_call.name) if self._tools is not None else None

    async def after_execute_tool(
        self,
        context: AgentHookContext,
        tool_call: ToolCallRequest,
        tool: Any,
        params: Any,
        result: Any,
    ) -> None:
        with _provenance_boundary("counting a tool result"):
            self._record.note_tool_result(self._tool_object(tool_call, tool), "ok")
        if tool_call.name == "read_file":
            # TP-06: a successful read of a SKILL.md is the model loading
            # that skill itself; only its name and file hash are kept. The
            # executed (repaired) params and the path the tool itself
            # resolved -- bundled-skill fallback included -- decide it.
            with _provenance_boundary("noting a skill read"):
                self._note_skill_read(self._tool_object(tool_call, tool), params)

    def _note_skill_read(self, tool: Any, params: Any) -> None:
        path = params.get("path") if isinstance(params, dict) else None
        if not isinstance(path, str) or not path:
            return
        resolve = getattr(tool, "resolved_read_path", None)
        if callable(resolve):
            resolved = resolve(path)
        else:
            resolved = Path(path).expanduser()
            if not resolved.is_absolute():
                return
        self._record.note_skill_file(resolved)

    async def on_execute_tool_error(
        self,
        context: AgentHookContext,
        tool_call: ToolCallRequest,
        tool: Any,
        params: Any,
        error: Any,
    ) -> None:
        with _provenance_boundary("counting a tool error"):
            self._record.note_tool_result(self._tool_object(tool_call, tool), "error")


# Stop reasons that make a Work task ``failed`` rather than ``succeeded``.
_WORK_FAILURE_STOP_REASONS = frozenset(
    {
        "error",
        "tool_error",
        "max_iterations",
        "empty_final_response",
        "incomplete_response",
        AUTHORITY_REFUSED_STOP_REASON,
    }
)


def _has_model_preset(metadata: Mapping[str, Any]) -> bool:
    try:
        return model_preset_from_metadata(metadata) is not None
    except ValueError:
        return False


def work_task_id(metadata: Mapping[str, Any] | None) -> str | None:
    """The Work task a turn belongs to, or ``None`` (Ziggy-local, MIT-1010)."""
    if not isinstance(metadata, Mapping):
        return None
    value = metadata.get("work_task_id")
    return value if isinstance(value, str) and value.startswith("work_") else None


def _inbound_identity(msg: InboundMessage) -> dict[str, str]:
    """The durable identity of an inbound message, as far as it has one.

    ``chat_id`` with ``client_message_id`` is the WebSocket inbox receipt
    (``ChatInboxStore``); ``followup_id`` is a journaled follow-up
    (``record_pending_followup``). Empty for messages with neither.
    """
    identity: dict[str, str] = {}
    client_message_id = msg.metadata.get("client_message_id")
    if isinstance(client_message_id, str) and client_message_id:
        identity["client_message_id"] = client_message_id
    followup_id = msg.metadata.get(PENDING_FOLLOWUP_ID_KEY)
    if isinstance(followup_id, str) and followup_id:
        identity["followup_id"] = followup_id
    if identity:
        identity["chat_id"] = msg.chat_id
    return identity


def _turn_typed_by_user(msg: InboundMessage) -> bool:
    """MIT-2369: whether this turn's text was written by a person in the chat.

    ``InboundMessage.is_user_input`` (hence ``TurnKind.USER``) only says the
    text enters the conversation as a user message. Several producers send
    text that nobody typed in that role, and each already carries the marker
    the rest of the runtime reads:

    * the reserved ``system`` channel: deliveries from another session
      (``input_role="user"``) and its reply-timeout notices;
    * automation trigger metadata (session-bound cron jobs, which is what a
      reminder is, and local triggers): the same marker that stores the
      turn's user row as a hidden automation record and keeps it from
      running slash commands or moving the session route;
    * unattended runs (scheduled Work, heartbeat): the marker that refuses
      ``ask_user`` in them (``ask_user_unanswerable``).
    """
    if msg.channel == "system":
        return False
    _, automation_metadata = automation_history_overrides(msg.metadata)
    if automation_metadata:
        return False
    return not ask_user_unanswerable(msg.metadata)


def _ask_answer_content(text: str, image_count: int) -> str:
    """Tool result of an ``ask_user`` answer: the reply, and a note for its images.

    MIT-2377: the images go in the user message right after the result; the
    note tells the model they belong to the answer.
    """
    if not image_count:
        return text
    note = (
        "[The user attached an image to this answer; it is in the next message.]"
        if image_count == 1
        else f"[The user attached {image_count} images to this answer; they are in the next message.]"
    )
    return f"{text}\n\n{note}" if text.strip() else note


def _reasoning_profile_messages(
    transcript_input: TranscriptInput | None,
    initial_messages: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Messages the reasoning policy reads to resolve this turn's Auto choice.

    The Auto rules only look at the latest user turn, so the caller-supplied
    transcript is preferred when the caller has one (subagent runs and the
    resume path carry a fully formed conversation); otherwise the current user
    message is appended to the session history.  This is a cheap classification
    view, not the model-bound transcript (the runner assembles that one).
    """
    if initial_messages is not None:
        return initial_messages
    if transcript_input is None:
        return []
    messages: list[dict[str, Any]] = [
        message
        for message in transcript_input.history
        if isinstance(message, dict) and message.get("role") == "user"
    ]
    if transcript_input.current_message is not None:
        content: str | list[dict[str, Any]] = transcript_input.current_message
        if transcript_input.media:
            content = [{"type": "text", "text": transcript_input.current_message}]
            content.extend(
                {"type": "image", "image_url": str(path)} for path in transcript_input.media
            )
        messages.append(
            {
                "role": transcript_input.current_role or "user",
                "content": content,
            }
        )
    return messages


class _WorkHook(AgentHook):
    """Persist and publish the event stream for one Work task (Ziggy-local, MIT-1010).

    The Work app's unit of rendering is an ordered ``work_events`` row, not a
    chat message: it shows which tool is running, which step the agent declared
    and which artifacts it published.  This hook is what turns one agent run
    into those rows and pushes each one out as it is written, so a subscriber
    sees progress live rather than only on completion.

    Attached through :data:`AgentTurnHookFactory`; the factory returns ``None``
    for a turn without ``work_task_id``, so an ordinary turn pays one lookup.
    """

    def __init__(
        self,
        agent_loop: AgentLoop,
        *,
        task_id: str,
        channel: str,
        chat_id: str,
    ) -> None:
        super().__init__()
        self._loop = agent_loop
        self._task_id = task_id
        self._channel = channel
        self._chat_id = chat_id
        self._last_published_seq = 0

    async def _publish(self, event: Any) -> None:
        if event is None:
            return
        await self._loop.publish_work_event(self._channel, self._chat_id, event)
        data = event.to_api() if hasattr(event, "to_api") else event
        seq = data.get("seq") if isinstance(data, dict) else None
        if isinstance(seq, int):
            self._last_published_seq = max(self._last_published_seq, seq)

    async def before_iteration(self, context: AgentHookContext) -> None:
        if context.iteration != 0:
            return
        store = self._loop.work_store
        event = await store.run_io(store.update_status, self._task_id, "running")
        await self._publish(event)

    async def before_execute_tools(self, context: AgentHookContext) -> None:
        store = self._loop.work_store
        for tool_call in context.tool_calls:
            arguments = tool_call.arguments or {}
            if tool_call.name == "unlock_attachment" and isinstance(arguments, dict):
                arguments = {**arguments, "password": "[REDACTED]"}
            event = await store.run_io(
                store.append_event,
                self._task_id,
                "tool.started",
                {"name": tool_call.name, "arguments": arguments},
                actor="main_agent",
            )
            await self._publish(event)

    async def after_iteration(self, context: AgentHookContext) -> None:
        store = self._loop.work_store
        # report_progress / publish_artifact append step and artifact rows
        # synchronously during the tool call.  Replay whatever they added
        # before the generic completion rows so the stream stays in seq order.
        events = await store.run_io(
            store.list_events,
            self._task_id,
            after_seq=self._last_published_seq,
        )
        for event in events:
            await self._publish(event)
        for tool_event in context.tool_events or []:
            event = await store.run_io(
                store.append_event,
                self._task_id,
                "tool.finished",
                dict(tool_event),
                actor="main_agent",
            )
            await self._publish(event)
        if context.stop_reason == "ask_user":
            event = await store.run_io(
                store.update_status,
                self._task_id,
                "waiting",
                result_summary=context.final_content,
            )
            await self._publish(event)


class AgentLoop:
    """
    The agent loop is the core processing engine.

    It:
    1. Receives messages from the bus
    2. Builds context with history, memory, skills
    3. Calls the LLM
    4. Executes tool calls
    5. Sends responses back
    """

    # Class-level default so ``process_direct`` also works on bare instances
    # built without ``__init__`` (``+=``/``-=`` always rebind on the instance).
    _direct_turn_count: int = 0

    @property
    def tool_names(self) -> list[str]:
        return self.tools.tool_names

    @property
    def provider(self) -> LLMProvider:
        """Provider selected for future turn admissions."""
        return self.runtime_resolver.runtime.provider

    @property
    def model(self) -> str:
        """Model selected for future turn admissions."""
        return self.runtime_resolver.runtime.model

    @property
    def context_window_tokens(self) -> int:
        """Context limit selected for future turn admissions."""
        return self.runtime_resolver.runtime.context_window_tokens

    @property
    def model_presets(self) -> Mapping[str, ModelPresetConfig]:
        """Configured model presets exposed for selection and display."""
        return self.runtime_resolver.model_presets

    @property
    def model_preset(self) -> str | None:
        return self.runtime_resolver.model_preset

    @model_preset.setter
    def model_preset(self, name: str | None) -> None:
        self.set_model_preset(name)

    def llm_runtime(self) -> LLMRuntime:
        """Resolve the immutable default used to admit the next turn."""
        previous = self.runtime_resolver.runtime
        runtime = self.runtime_resolver.admit()
        if (
            runtime.model != previous.model
            or runtime.model_preset != previous.model_preset
            or runtime.snapshot_signature != previous.snapshot_signature
        ):
            self._publish_runtime_selection(runtime)
        return runtime

    def dream_runtime(self) -> LLMRuntime | None:
        """Resolve the optional preset used for Dream without changing defaults."""
        if not self.dream_model_preset:
            return None
        return self.runtime_resolver.resolve_preset(self.dream_model_preset)

    _RUNTIME_CHECKPOINT_KEY = "runtime_checkpoint"
    _PENDING_USER_TURN_KEY = "pending_user_turn"
    _PROVIDER_STATE_CHECKPOINT_VERSION_KEY = "provider_state_checkpoint_version"
    _PROVIDER_STATE_CHECKPOINT_VERSION = "v1"

    def __init__(
        self,
        bus: MessageBus,
        provider: LLMProvider,
        workspace: Path,
        model: str | None = None,
        max_iterations: int | None = None,
        max_concurrent_subagents: int | None = None,
        context_window_tokens: int | None = None,
        max_tool_result_chars: int | None = None,
        provider_retry_mode: str = "standard",
        tool_hint_max_length: int | None = None,
        cron_service: CronService | None = None,
        restrict_to_workspace: bool = False,
        session_manager: SessionManager | None = None,
        tool_registry: ToolRegistry | None = None,
        channels_config: ChannelsConfig | None = None,
        timezone: str | None = None,
        session_ttl_minutes: int = 0,
        hooks: list[AgentHook] | None = None,
        hook_factories: list[AgentTurnHookFactory] | None = None,
        unified_session: bool = False,
        disabled_skills: list[str] | None = None,
        tools_config: ToolsConfig | None = None,
        image_generation_provider_config: ProviderConfig | None = None,
        image_generation_provider_configs: dict[str, ProviderConfig] | None = None,
        provider_snapshot_loader: Callable[..., ProviderSnapshot] | None = None,
        provider_signature: tuple[object, ...] | None = None,
        model_presets: dict[str, ModelPresetConfig] | None = None,
        preset_catalog_loader: preset_helpers.PresetCatalogLoader | None = None,
        model_preset: str | None = None,
        dream_model_preset: str | None = None,
        dream_core_memory_tokens: int | None = None,
        preset_snapshot_loader: preset_helpers.PresetSnapshotLoader | None = None,
        turn_delivery_factory: TurnDeliveryFactory | None = None,
        runtime_model_publisher: Callable[[str, str | None], None] | None = None,
        restart_mode: str = "auto",
        local_trigger_store: LocalTriggerStore | None = None,
        idle_compact_check_interval_seconds: int = 0,
        recovery_admission: RecoveryAdmission | None = None,
        memory_index_enabled: bool = True,
    ):
        from nanobot.config.schema import ToolsConfig

        _tc = tools_config or ToolsConfig()
        defaults = AgentDefaults()
        self.bus = bus
        self._recovery_admission = recovery_admission
        if turn_delivery_factory is not None:
            if turn_delivery_factory.bus is not bus:
                raise ValueError("turn delivery factory must use the agent message bus")
            self.turn_delivery_factory = turn_delivery_factory
        else:
            self.turn_delivery_factory = TurnDeliveryFactory(bus)
        self.runtime_event_publisher = self.turn_delivery_factory.runtime_event_publisher
        self.channels_config = channels_config
        self.restart_mode = restart_mode
        self._runtime_model_publisher = runtime_model_publisher
        self.workspace = workspace
        initial_model = model or provider.get_default_model()
        self.max_iterations = (
            max_iterations if max_iterations is not None else defaults.max_tool_iterations
        )
        initial_context_window = (
            context_window_tokens
            if context_window_tokens is not None
            else defaults.context_window_tokens
        )
        configured_presets = model_presets or {}
        self.runtime_resolver = ModelRuntimeResolver(
            LLMRuntime.capture(
                provider,
                initial_model,
                context_window_tokens=initial_context_window,
                snapshot_signature=provider_signature,
            ),
            model_presets=configured_presets,
            preset_catalog_loader=preset_catalog_loader,
            configured_default_preset=model_preset,
            provider_snapshot_loader=provider_snapshot_loader,
            preset_snapshot_loader=preset_snapshot_loader,
        )
        self.dream_model_preset = dream_model_preset
        self.max_tool_result_chars = (
            max_tool_result_chars
            if max_tool_result_chars is not None
            else defaults.max_tool_result_chars
        )
        self.provider_retry_mode = provider_retry_mode
        self.tool_hint_max_length = (
            tool_hint_max_length if tool_hint_max_length is not None
            else defaults.tool_hint_max_length
        )
        self.tools_config = _tc
        self.web_config = _tc.web
        self.exec_config = _tc.exec
        self._image_generation_provider_configs = dict(image_generation_provider_configs or {})
        if (
            image_generation_provider_config is not None
            and "openrouter" not in self._image_generation_provider_configs
        ):
            self._image_generation_provider_configs["openrouter"] = image_generation_provider_config
        self.cron_service = cron_service
        self.local_trigger_store = local_trigger_store
        self.restrict_to_workspace = restrict_to_workspace
        self.workspace_scopes = WorkspaceScopeResolver(
            default_workspace=workspace,
            default_restrict_to_workspace=restrict_to_workspace,
        )
        self._start_time = time.time()
        self._extra_hooks: list[AgentHook] = hooks or []
        self._hook_factories: list[AgentTurnHookFactory] = list(hook_factories or [])
        # Ziggy-local (fork): telemetry + Discord heartbeat, per turn.
        self._hook_factories.append(
            lambda turn: _ZiggyTurnHook(self, turn)
        )
        # Ziggy-local (MIT-1010): the Work event stream. Returns None for an
        # ordinary turn, so only Work turns build the hook.
        self._hook_factories.append(self._work_turn_hook)

        # Ziggy-local (MIT-1028): the workflow-intake policy is switched on
        # below in _register_default_tools, after the tool loader has decided
        # what actually registered -- an enabled-but-misconfigured briefing
        # registers nothing, and its policy must not reach those tenants.
        self.context = ContextBuilder(
            workspace,
            timezone=timezone,
            disabled_skills=disabled_skills,
        )
        if dream_core_memory_tokens is not None:
            self.context.memory.core_memory_tokens = dream_core_memory_tokens
        self.sessions = session_manager or SessionManager(workspace)
        # Ziggy-local (MIT-1402): opened on first use, see
        # ``_mark_chat_message_processed``.
        self._chat_inbox: Any | None = None
        # Ziggy-local (MIT-1010): durable Work store for report_progress /
        # publish_artifact / schedule_work and the ``work_task`` cron kind.
        # The restart sweep is *not* run on open. The schema comes up lazily
        # (so an unwritable workspace does not fail construction), which means
        # an on-open sweep would fire at first agent use -- by which time the
        # gateway has already accepted work.create and inserted a task, and the
        # sweep would mark that live task interrupted. Startup calls
        # ``reconcile_work_store`` explicitly, before any channel accepts input.
        self.work_store = WorkStore(workspace, reconcile_on_open=False)
        # MIT-1401: one audit log per workspace. The default (~/.nanobot/
        # workspace/audit.jsonl) is the owner's workspace whenever tenants share
        # a HOME, which put every tenant's audit rows in front of the owner.
        # Attached to the effective registry below, after it is chosen.
        self._audit_logger = AuditLogger(self.workspace / "audit.jsonl")
        # One file-read/write tracker per logical session. The tool registry is
        # shared by this loop, so tools resolve the active state via contextvars.
        self._file_state_store = FileStateStore(max_sessions=SESSION_CACHE_MAX_SIZE)
        self._pdf_password_store = PDFPasswordStore()
        # SessionManager owns every durable deletion entrypoint, including the
        # WebUI and fork rollback paths.  Observe that boundary once instead of
        # duplicating cleanup in each consumer.
        self.sessions.set_delete_observer(self._file_state_store.discard)
        # Ziggy-local (fork, MIT-1013): recall is only real if something writes
        # to it without being asked. The index lives inside this workspace's own
        # session namespace, so it is per-tenant by construction and is covered
        # by whatever already backs up and deletes that namespace.
        self.memory_index: MemoryIndex | None = None
        self._recall_indexer: SessionRecallIndexer | None = None
        if memory_index_enabled:
            try:
                self.memory_index = MemoryIndex(self.sessions.sessions_dir)
                self._recall_indexer = SessionRecallIndexer(self.memory_index)
                self.sessions.set_indexer(self._recall_indexer)
                self.context.memory.set_recall_indexer(self._recall_indexer)
            except Exception:
                logger.exception("Recall index could not be initialised")
                self.memory_index = None
                self._recall_indexer = None
        self.tools = tool_registry if tool_registry is not None else ToolRegistry()
        # MIT-1401: attach here, not before the registry is chosen. Attaching to
        # a throwaway registry left tool calls unaudited on 0.3.0.
        self.tools.set_audit_logger(self._audit_logger)
        self._exec_session_manager = ExecSessionManager()
        self.runner = AgentRunner()
        self.subagents = SubagentManager(
            workspace=workspace,
            bus=bus,
            tools_config=_tc,
            max_tool_result_chars=self.max_tool_result_chars,
            restrict_to_workspace=restrict_to_workspace,
            disabled_skills=disabled_skills,
            max_iterations=self.max_iterations,
            max_concurrent_subagents=max_concurrent_subagents,
        )
        self._unified_session = unified_session
        self._running = False
        # MIT-1811: first-SIGTERM drain. While _draining, the dispatch loop
        # drops messages it pulls off the bus instead of starting turns with
        # them; their receipts stay unprocessed so the next gateway replays
        # them from ChatInboxStore.
        self._draining = False
        self._runtime_context_providers: list[RuntimeContextProvider] = []
        self._active_tasks: dict[str, set[asyncio.Task[Any]]] = {}
        self._direct_turn_count: int = 0
        self._discarding_sessions: set[str] = set()
        # Sessions whose active work an explicit stop is cancelling right now.
        self._stopping_sessions: set[str] = set()
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._close_lock = asyncio.Lock()
        self._session_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        # A queue is installed before its single session worker is scheduled.
        # It remains the only admission path until that worker atomically
        # observes the queue empty and removes it.
        self._pending_queues: dict[str, asyncio.Queue[InboundMessage]] = {}
        self._preserve_inflight_turns_on_shutdown = False
        self._deferred_automation_turns: dict[str, list[InboundMessage]] = {}
        self._cron_turns = CronTurnCoordinator(
            enqueue=self._enqueue_session_message,
            deferred_queues=self._deferred_automation_turns,
        )
        self._local_trigger_turns = LocalTriggerTurnCoordinator(
            enqueue=self._enqueue_session_message,
            deferred_queues=self._deferred_automation_turns,
        )
        self._automation_turn_coordinators = (
            self._cron_turns,
            self._local_trigger_turns,
        )
        # NANOBOT_MAX_CONCURRENT_REQUESTS: unset or <=0 means unlimited.
        _max = int(os.environ.get("NANOBOT_MAX_CONCURRENT_REQUESTS", "0"))
        self._concurrency_gate: asyncio.Semaphore | None = (
            asyncio.Semaphore(_max) if _max > 0 else None
        )
        self.consolidator = Consolidator(
            store=self.context.memory,
            sessions=self.sessions,
            build_messages=self.context.build_messages,
            get_tool_definitions=self.tools.get_definitions,
            resolve_prompt_context=PersistedPromptContextResolver(
                workspace_scopes=self.workspace_scopes,
                unified_session=unified_session,
            ),
        )
        self.auto_compact = AutoCompact(
            sessions=self.sessions,
            consolidator=self.consolidator,
            session_ttl_minutes=session_ttl_minutes,
            bind_events=self._idle_events,
        )
        self._idle_compact_check_interval_s = idle_compact_check_interval_seconds
        self._next_idle_compact_check_at = time.monotonic()
        if model_preset:
            self.set_model_preset(model_preset, publish_update=False)
        self._register_default_tools(provider_snapshot_loader=provider_snapshot_loader)
        self.commands = CommandRouter()
        register_builtin_commands(self.commands)

    @classmethod
    def from_config(
        cls,
        config: Config,
        bus: MessageBus | None = None,
        *,
        tool_registry: ToolRegistry,
        **extra: Any,
    ) -> AgentLoop:
        """Create an AgentLoop from config with the common parameter set.

        The tool registry is caller-owned so application composition can share
        it with infrastructure such as an ``MCPProvider``.

        Extra keyword arguments are forwarded to ``AgentLoop.__init__``,
        allowing callers to override or extend the standard config-derived
        parameters (e.g. ``cron_service``, ``session_manager``).
        """
        from nanobot.providers.factory import make_provider

        if bus is None:
            bus = MessageBus()
        defaults = config.agents.defaults
        if "session_manager" not in extra:
            data_dir = config.runtime_data_dir
            extra["session_manager"] = SessionManager(
                config.workspace_path,
                sessions_root=data_dir / "sessions" if data_dir is not None else None,
            )
        provider = extra.pop("provider", None) or make_provider(config)
        resolved = config.resolve_preset()
        model = extra.pop("model", None) or resolved.model
        context_window_tokens = extra.pop("context_window_tokens", None) or resolved.context_window_tokens
        provider_snapshot_loader = extra.pop("provider_snapshot_loader", None)
        preset_snapshot_loader = extra.pop("preset_snapshot_loader", None) or preset_helpers.make_preset_snapshot_loader(
            config,
            provider_snapshot_loader,
        )
        return cls(
            bus=bus,
            provider=provider,
            workspace=config.workspace_path,
            model=model,
            max_iterations=defaults.max_tool_iterations,
            max_concurrent_subagents=defaults.max_concurrent_subagents,
            context_window_tokens=context_window_tokens,
            max_tool_result_chars=defaults.max_tool_result_chars,
            provider_retry_mode=defaults.provider_retry_mode,
            tool_hint_max_length=defaults.tool_hint_max_length,
            restrict_to_workspace=config.tools.restrict_to_workspace,
            channels_config=config.channels,
            timezone=defaults.timezone,
            unified_session=defaults.unified_session,
            disabled_skills=defaults.disabled_skills,
            session_ttl_minutes=defaults.session_ttl_minutes,
            idle_compact_check_interval_seconds=defaults.idle_compact_check_interval_seconds,
            tools_config=config.tools,
            model_presets=preset_helpers.configured_model_presets(config),
            model_preset=defaults.model_preset,
            dream_model_preset=defaults.dream.model_override,
            dream_core_memory_tokens=defaults.dream.core_memory_tokens,
            restart_mode=config.gateway.restart_mode,
            provider_snapshot_loader=provider_snapshot_loader,
            preset_snapshot_loader=preset_snapshot_loader,
            tool_registry=tool_registry,
            **extra,
        )

    def _sync_subagent_runtime_limits(self) -> None:
        """Keep subagent runtime limits aligned with mutable loop settings."""
        self.subagents.max_iterations = self.max_iterations

    def invalidate_runtime_config(self) -> None:
        """Invalidate runtime config for lazy refresh at the next admission."""
        self.runtime_resolver.invalidate()

    def refresh_runtime_config(self) -> LLMRuntime:
        """Refresh runtime config now and publish the canonical selection."""
        self.runtime_resolver.invalidate()
        runtime = self.runtime_resolver.admit()
        self._publish_runtime_selection(runtime)
        return runtime

    def session_context_window_tokens(self, session_key: str) -> int | None:
        """Context window the next turn for ``session_key`` would run with.

        Reads session metadata without creating the session; an unknown or
        preset-less session gets the default runtime's window. Used to size
        upload-time attachment payloads (MIT-1967 review).
        """
        record = self.sessions.read_session_metadata(session_key)
        metadata = record.get("metadata") if isinstance(record, dict) else None
        name = model_preset_from_metadata(metadata if isinstance(metadata, dict) else None)
        if name is None:
            return self.runtime_resolver.admit().context_window_tokens
        try:
            return self.runtime_resolver.resolve_preset(name).context_window_tokens
        except KeyError:
            return self.runtime_resolver.admit().context_window_tokens

    def runtime_for_session(
        self,
        session: Session,
        *,
        recover_removed: bool = True,
    ) -> LLMRuntime:
        """Resolve the immutable runtime selected by one session."""
        name = model_preset_from_metadata(session.metadata)
        if name is None:
            return self.llm_runtime()
        try:
            return self.runtime_resolver.resolve_preset(name)
        except KeyError:
            if not recover_removed or name in self.runtime_resolver.model_presets:
                raise
            logger.warning(
                "Session '{}' references removed model preset '{}'; falling back to default",
                session.key,
                name,
            )
            session.metadata.pop(SESSION_MODEL_PRESET_METADATA_KEY, None)
            self.sessions.save(session)
            return self.llm_runtime()

    def _chat_model_scope(self, ctx: TurnContext, session: Session) -> Scope:
        """Whether a chat's model choice may apply to this turn (MIT-2378).

        Only the owner's interactive chat turns: a WebSocket user turn in its
        own chat session, not in a shared room, not scheduled (cron or local
        trigger), not a Work run and not background work.
        """
        msg = ctx.msg
        metadata = msg.metadata if isinstance(msg.metadata, dict) else {}
        if self._shared_room_turn(msg) or session.metadata.get("shared_room") is True:
            return Scope.ROOM
        if (
            ctx.kind is not TurnKind.USER
            or msg.channel != "websocket"
            or ctx.session_key != webui_session_key(msg.chat_id)
            or msg.sender_id in {"cron", "subagent"}
            or automation_history_overrides(metadata)[1]
            or work_task_id(metadata) is not None
            or scheduling_class_for_turn(metadata) != "foreground"
        ):
            return Scope.OTHER
        return Scope.INTERACTIVE

    def _apply_chat_model(
        self,
        ctx: TurnContext,
        session: Session,
        runtime: LLMRuntime,
    ) -> LLMRuntime:
        """Resolve this turn's gateway model and return the turn's runtime.

        Inert without an inference gateway: the runtime is returned as is and
        the chat's stored choice is not read. Otherwise the model comes from
        ``resolve_chat_model`` over the gateway's cached list (no network
        call). The result is a derived copy of the frozen runtime held by this
        turn only; the loop's shared provider and default runtime never change,
        so concurrent turns cannot see each other's model.
        """
        client = find_gateway_models(runtime.provider)
        if client is None:
            return runtime
        scope = self._chat_model_scope(ctx, session)
        choice = chat_model_from_metadata(session.metadata) if scope is Scope.INTERACTIVE else None
        resolution = resolve_chat_model(
            choice,
            client.snapshot().models,
            configured_model=runtime.model,
            scope=scope,
            # A session with its own model preset keeps it unless the chat
            # chose a model: the list's default never replaces a preset.
            keep_configured=_has_model_preset(session.metadata),
        )
        ctx.chat_model = resolution
        if resolution.reason == REASON_MODEL_REMOVED:
            logger.info(
                "Session '{}' chose model '{}', which the gateway no longer lists; "
                "this turn uses '{}'",
                session.key,
                resolution.requested_model,
                resolution.model,
            )
        if resolution.model and resolution.model != runtime.model:
            return dataclasses.replace(runtime, model=resolution.model)
        return runtime

    @staticmethod
    def _turn_model_note(ctx: TurnContext) -> dict[str, Any] | None:
        """Extra ``turn_model_updated`` fields when the chat's choice was not used."""
        resolution = ctx.chat_model
        if resolution is None or resolution.reason != REASON_MODEL_REMOVED:
            return None
        return {
            "fallback": True,
            "requested_model": resolution.requested_model,
            "fallback_reason": REASON_MODEL_REMOVED,
        }

    @staticmethod
    def _public_failure_detail(
        runtime: LLMRuntime,
        detail: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """A gateway refusal's public fields plus the model's display name."""
        if detail is None:
            return None
        public = dict(detail)
        display_name = None
        client = find_gateway_models(runtime.provider)
        model = public.get("model") or runtime.model
        if client is not None and isinstance(model, str):
            entry = client.model_entry(model)
            if entry is not None:
                display_name = entry.get("display_name")
        public["display_name"] = display_name if isinstance(display_name, str) else None
        return public

    def set_session_model_preset(
        self,
        session_key: str,
        name: str,
    ) -> LLMRuntime:
        """Validate and persist one session's preset selection."""
        runtime = self.runtime_resolver.resolve_preset(name)
        session = self.sessions.get_or_create(session_key)
        session.metadata[SESSION_MODEL_PRESET_METADATA_KEY] = runtime.model_preset
        self.sessions.save(session)
        return runtime

    def _publish_runtime_selection(
        self,
        runtime: LLMRuntime,
        *,
        publish_update: bool = True,
    ) -> None:
        if not publish_update:
            return
        if self._runtime_model_publisher is not None:
            self._runtime_model_publisher(runtime.model, runtime.model_preset)
        self.runtime_event_publisher.runtime_model_changed(
            runtime.model,
            runtime.model_preset,
        )

    def set_model_preset(
        self,
        name: str | None,
        *,
        publish_update: bool = True,
    ) -> LLMRuntime:
        """Select a named default runtime for future turns."""
        old_model = self.model
        runtime = self.runtime_resolver.select_preset(name)
        self._publish_runtime_selection(runtime, publish_update=publish_update)
        logger.info(
            "Runtime model switched for next turn: {} -> {}",
            old_model,
            runtime.model,
        )
        return runtime

    def set_runtime_model(self, model: str) -> LLMRuntime:
        """Select a model on the current provider for future turns."""
        return self.runtime_resolver.select_model(model)

    def set_runtime_context_window(self, context_window_tokens: int) -> LLMRuntime:
        """Select a context limit for future turns."""
        return self.runtime_resolver.select_context_window(context_window_tokens)

    def _register_default_tools(
        self,
        *,
        provider_snapshot_loader: Callable[..., ProviderSnapshot] | None,
    ) -> None:
        """Register the default set of tools via plugin loader."""
        from nanobot.agent.tools.context import ToolContext
        from nanobot.agent.tools.loader import ToolLoader

        ctx = ToolContext(
            config=self.tools_config,
            workspace=str(self.workspace),
            bus=self.bus,
            subagent_manager=self.subagents,
            cron_service=self.cron_service,
            exec_session_manager=self._exec_session_manager,
            sessions=self.sessions,
            provider_snapshot_loader=provider_snapshot_loader,
            image_generation_provider_configs=self._image_generation_provider_configs,
            timezone=self.context.timezone or "UTC",
            workspace_sandbox=self.workspace_scopes.sandbox_status,
            runtime_control=AgentRuntimeControl(self),
            work_store=self.work_store,
            tool_registry=self.tools,
            model_name=self.model,
        )
        loader = ToolLoader()
        registered = loader.load(ctx, self.tools)

        # Ziggy-local (MIT-1028): the intake policy names the scheduling tools,
        # so it may only reach turns whose tool set can act on them. The loader
        # deliberately swallows create() failures (a misconfigured-but-enabled
        # briefing never registers), so derive the flags from what actually
        # registered -- never from the config alone. ``cron``/``schedule_work``
        # need a cron service (always present on gateway builds, but a headless
        # build may omit it), while briefing can stand alone; the policy's closing
        # paragraph therefore only routes to cron/schedule_work when those tools
        # are really available, not merely when the briefing tool turned the
        # policy on.
        self.context.workflow_scheduling = (
            self.cron_service is not None or self.tools.get("briefing") is not None
        )
        self.context.cron_scheduling = (
            self.tools.get("cron") is not None or self.tools.get("schedule_work") is not None
        )

        logger.info("Registered {} tools: {}", len(registered), registered)

    # -- Work event stream (Ziggy-local, MIT-1010) --------------------------

    async def reconcile_work_store(self) -> int:
        """Fail Work tasks left mid-flight by a previous process.

        Must be awaited during startup *before* any channel accepts input: it
        sweeps every task still ``queued``/``running``, and it cannot tell one
        left over from the last process from one this process just accepted.
        """
        return await self.work_store.run_io(self.work_store.reconcile_interrupted)

    def _work_turn_hook(self, turn: AgentTurnHookContext) -> AgentHook | None:
        """Build the Work hook for a Work turn; ``None`` for every other turn."""
        task_id = work_task_id(turn.metadata)
        if task_id is None:
            return None
        return _WorkHook(
            self,
            task_id=task_id,
            channel=turn.channel,
            chat_id=turn.chat_id,
        )

    async def publish_work_event(self, channel: str, chat_id: str, event: Any) -> None:
        """Hand one Work event to the channel that owns the subscriber fan-out.

        The agent loop has no connection table, so the event rides the outbound
        bus as metadata and the WebSocket channel intercepts it in ``send``.
        Channels that know nothing about Work drop it: the content is empty, so
        nothing renders as a chat message.
        """
        payload = event.to_api() if hasattr(event, "to_api") else event
        await self.bus.publish_outbound(
            OutboundMessage(
                channel=channel,
                chat_id=chat_id,
                content="",
                metadata={"_work_event": payload},
            )
        )

    async def record_work_status(
        self,
        msg: InboundMessage,
        status: str,
        *,
        error: str | None = None,
        result_summary: str | None = None,
    ) -> None:
        """Move a Work task to *status* and publish the resulting event.

        Terminal statuses are load-bearing rather than cosmetic: ziggy-work's
        executor returns from its River job when it sees a terminal (or
        ``waiting``) ``status.changed``, so a turn that finishes without one
        leaves the job blocked until its own timeout.
        """
        task_id = work_task_id(msg.metadata)
        if task_id is None:
            return
        event = await self.work_store.run_io(
            self.work_store.update_status,
            task_id,
            status,
            error=error,
            result_summary=result_summary,
        )
        if event is not None:
            await self.publish_work_event(msg.channel, msg.chat_id, event)

    def work_artifact_refs(self, msg: InboundMessage) -> list[dict[str, Any]]:
        """Artifact references published during *msg*'s Work turn."""
        task_id = work_task_id(msg.metadata)
        if task_id is None:
            return []
        refs: list[dict[str, Any]] = []
        for artifact in self.work_store.list_artifacts(task_id):
            artifact_id = artifact.get("artifact_id")
            if isinstance(artifact_id, str):
                refs.append(
                    {
                        "artifact_id": artifact_id,
                        "name": artifact.get("name"),
                        "kind": artifact.get("kind"),
                        "mime": artifact.get("mime"),
                    }
                )
        return refs

    @staticmethod
    def _attach_work_artifacts_to_last_assistant(
        session: Session,
        artifact_refs: list[dict[str, Any]],
    ) -> None:
        """Record artifact refs on the turn's reply so history replays them."""
        if not artifact_refs:
            return
        for entry in reversed(session.messages):
            if isinstance(entry, dict) and entry.get("role") == "assistant":
                entry["work_artifacts"] = artifact_refs
                return

    async def _record_work_outcome(self, ctx: TurnContext) -> None:
        """Turn stage: publish the terminal Work status for a Work turn."""
        if work_task_id(ctx.msg.metadata) is None:
            return
        stop_reason = ctx.stop_reason
        final_content = ctx.final_content
        if stop_reason == "ask_user":
            # _WorkHook already recorded ``waiting`` with the question text.
            return
        if stop_reason == AUTHORITY_REFUSED_STOP_REASON and ctx.authority_refused_answer:
            # MIT-1827: the refused answer was not stored, so its question is
            # still parked: the task keeps waiting on it (a later reply can
            # answer it) and carries the refusal as its error.
            store = self.work_store
            task = await store.run_io(store.get_task, work_task_id(ctx.msg.metadata))
            await self.record_work_status(
                ctx.msg,
                "waiting",
                error=final_content,
                result_summary=(task or {}).get("result_summary"),
            )
            return
        if stop_reason in _WORK_FAILURE_STOP_REASONS:
            await self.record_work_status(
                ctx.msg,
                "failed",
                error=final_content,
                result_summary=final_content,
            )
            return
        request_attrs: dict[str, Any] = (
            ctx.request_context.attributes if ctx.request_context is not None else {}
        )
        park: Any = request_attrs.get(ZIGGY_PARK_ATTRIBUTE)
        # A tool (MCPToolWrapper, D4-36) stamped a park signal onto the turn's
        # RequestContext: ziggy-work re-queues a waiting task on a follow-up,
        # so end ``waiting`` rather than pretending the work is done.
        if park:
            site = (
                cast("dict[str, Any]", park).get("site") if isinstance(park, dict) else None
            )
            await self.record_work_status(
                ctx.msg,
                "waiting",
                result_summary=(
                    f"Waiting for a sign-in to {site}" if site else "Waiting for a sign-in"
                ),
            )
            return
        await self.record_work_status(
            ctx.msg,
            "succeeded",
            result_summary=final_content,
        )
        artifact_refs = self.work_artifact_refs(ctx.msg)
        if not artifact_refs:
            return
        if ctx.outbound is not None:
            ctx.outbound.metadata["_work_artifacts"] = artifact_refs
        if ctx.session is not None:
            self._attach_work_artifacts_to_last_assistant(ctx.session, artifact_refs)

    def register_runtime_context_provider(
        self,
        provider: RuntimeContextProvider,
    ) -> Callable[[], None]:
        """Register a per-turn context provider and return an unsubscribe callback."""
        if provider in self._runtime_context_providers:
            return lambda: None
        self._runtime_context_providers.append(provider)

        def _unsubscribe() -> None:
            with suppress(ValueError):
                self._runtime_context_providers.remove(provider)

        return _unsubscribe

    async def submit_cron_turn(self, msg: InboundMessage) -> OutboundMessage | None:
        return await self._cron_turns.submit(msg)

    async def submit_local_trigger_turn(self, msg: InboundMessage) -> OutboundMessage | None:
        return await self._local_trigger_turns.submit(msg)

    def pending_cron_job_ids_for_session(self, session_key: str) -> set[str]:
        return self._cron_turns.pending_job_ids_for_session(session_key)

    def pending_local_trigger_ids_for_session(self, session_key: str) -> set[str]:
        return self._local_trigger_turns.pending_trigger_ids_for_session(session_key)

    def _persist_user_message_early(
        self,
        msg: InboundMessage,
        session: Session,
        runtime_context_blocks: list[RuntimeContextBlock] | None = None,
        *,
        save: bool = True,
        **kwargs: Any,
    ) -> bool:
        """Persist the triggering user message before the turn starts.

        Returns True if the message was persisted. ``save=False`` leaves the
        save to the caller, which commits more in the same write.
        """
        if not turn_continuation.should_persist_user_message(msg.metadata):
            return False
        media_paths = [
            path
            for path in (msg.media or [])
            if isinstance(cast(object, path), str) and path
        ]
        content_value = cast(object, msg.content)
        has_text = isinstance(content_value, str) and content_value.strip()
        if has_text or media_paths or runtime_context_blocks:
            extra: dict[str, Any] = ({"media": list(media_paths)} if media_paths else {}) | agent_context.session_extra(msg.metadata)
            extra.update(kwargs)
            text = content_value if isinstance(content_value, str) else ""
            text_override, automation_extra = automation_history_overrides(msg.metadata)
            if text_override is not None:
                text = text_override
            extra.update(automation_extra)
            text, runtime_context_meta = append_runtime_context(
                text,
                runtime_context_blocks or (),
            )
            if runtime_context_meta is not None:
                extra[RUNTIME_CONTEXT_HISTORY_META] = runtime_context_meta
            session.add_message("user", text, **extra)
            self._mark_pending_user_turn(session)
            # MIT-2406: the pending-turn record names the inbox receipt it
            # owns, so the start-up redelivery of this message is recognised
            # (and later handed to the recovery record) instead of run again.
            receipt = inbound_receipt(msg)
            if receipt is not None:
                session.metadata[PENDING_USER_TURN_SOURCES_KEY] = [receipt]
            else:
                session.metadata.pop(PENDING_USER_TURN_SOURCES_KEY, None)
            followup_id = msg.metadata.get(PENDING_FOLLOWUP_ID_KEY)
            if isinstance(followup_id, str) and followup_id:
                acknowledge_pending_followups(session, [followup_id])
            if save:
                self.sessions.save(session)
            return True
        return False

    @staticmethod
    def _shared_room_turn(msg: InboundMessage) -> bool:
        """Ziggy-local (MIT-1010): whether this turn belongs to a shared room.

        The flag is minted by the WebSocket runtime from a validated room
        credential (``WebSocketChannel.room_turn_metadata``), never copied from
        a client envelope.
        """
        metadata = msg.metadata
        return isinstance(metadata, dict) and metadata.get("shared_room") is True

    def _detect_ask_user_resume(self, ctx: TurnContext) -> str | None:
        """Return the parked ``ask_user`` call id this user turn should answer.

        Only a plain private-channel user message may consume a parked
        question: shared-room chatter, system deliveries, internal goal
        continuations, ephemeral runs and turns nobody typed (reminders and
        other scheduled or automated turns, MIT-2369) keep the question
        parked and run as ordinary turns.
        """
        if (
            ctx.kind is not TurnKind.USER
            or not _turn_typed_by_user(ctx.msg)
            or ctx.ephemeral
            or ctx.session is None
            or not ctx.session.policy.persist
            or self._shared_room_turn(ctx.msg)
            or turn_continuation.internal_continuation_inbound(ctx.msg.metadata)
            # MIT-2369: a reply that arrived while a turn or a recovery
            # decision was pending joins that turn, or closes the interrupted
            # one, and runs as an ordinary message. The ledger reported no
            # question waiting then (``ask_ledger.answer_held``).
            or ctx.answer_held_at_arrival
        ):
            return None
        # MIT-2377: a photo sent without a caption is an answer too.
        if not ctx.msg.content.strip() and not ctx.msg.media:
            return None
        # The one rule the ask ledger reports as ``waiting`` (MIT-2368/2369;
        # ``test_resume_detection_matches_ledger`` holds the two together).
        # It also bounds the resume to a freshly parked question (MIT-1029):
        # an ``ask_user`` older than 24 hours is never consumed by an
        # unrelated message that happens to arrive much later.
        return ask_answer_target(ctx.session.messages, ctx.history, ctx.session.metadata)

    def _build_transcript_input(self, ctx: TurnContext) -> TranscriptInput:
        """Capture the persisted history and fresh input as separate transcript parts."""
        assert ctx.session is not None
        metadata = ctx.msg.metadata or {}
        shared_room = self._shared_room_turn(ctx.msg)
        participant = metadata.get("participant_display_name")
        return TranscriptInput(
            history=ctx.history,
            current_message=ctx.msg.content,
            media=ctx.msg.media if ctx.kind is TurnKind.USER and ctx.msg.media else None,
            session_summary=ctx.pending_summary,
            runtime_context_blocks=ctx.runtime_context_blocks,
            shared_room=shared_room,
            participant_display_name=(
                participant if shared_room and isinstance(participant, str) else None
            ),
        )

    def _build_transcript_for_turn(
        self,
        transcript: TranscriptInput,
        *,
        channel: str | None = None,
        workspace: Path | None = None,
        include_memory: bool = True,
    ) -> list[dict[str, Any]]:
        """``ContextBuilder.build_transcript`` that also notes the prompt fingerprint.

        Used as the turn's ``transcript_builder`` so every build (the first
        and any rebuild after compaction) lands on the turn's provenance
        record (TP-06). The messages are exactly what the builder returns.
        """
        fingerprint: list[dict[str, Any]] = []
        messages = self.context.build_transcript(
            transcript,
            channel=channel,
            workspace=workspace,
            include_memory=include_memory,
            fingerprint_out=fingerprint,
        )
        self._note_turn_prompt(
            fingerprint,
            shared_room=transcript.shared_room,
            skill_reference_text=transcript.current_message,
        )
        return messages

    def _note_turn_prompt(
        self,
        sections: list[dict[str, Any]],
        *,
        shared_room: bool,
        skill_reference_text: str | None,
    ) -> None:
        """Attach one system-prompt build to the turn's provenance record (TP-06).

        Listed = the skills summary the prompt showed; loaded = always-on
        skills plus ``$name`` invocations. A shared-room prompt carries
        neither. Hashes only, and a failure never touches the turn.
        """
        provenance = current_turn_provenance()
        if provenance is None:
            return
        with _provenance_boundary("recording the prompt fingerprint"):
            provenance.note_prompt(sections)
            if shared_room:
                return
            skills = self.context.skills
            always_skills = skills.get_always_skills()
            provenance.skills_listed_sha = skills.skills_listed_sha(exclude=set(always_skills))
            paths = {
                entry["name"]: entry["path"]
                for entry in skills.list_skills(filter_unavailable=False)
            }
            for name in always_skills + skills.get_explicitly_invoked_skills(
                skill_reference_text or ""
            ):
                path = paths.get(name)
                if path is not None:
                    provenance.note_skill(name, skill_file_sha(path))

    def _request_context_for_turn(self, ctx: TurnContext) -> RequestContext:
        assert ctx.session is not None
        scope = self.workspace_scopes.for_turn(
            channel=ctx.delivery.route.channel,
            message_metadata=ctx.msg.metadata,
            session_metadata=ctx.session.metadata,
        )
        return RequestContext(
            channel=ctx.delivery.route.channel,
            chat_id=ctx.delivery.route.chat_id,
            message_id=ctx.msg.metadata.get("message_id"),
            session_key=ctx.session_key,
            original_user_text=ctx.original_user_text,
            runtime=ctx.runtime,
            auxiliary_runtime=ctx.auxiliary_runtime,
            metadata=dict(ctx.msg.metadata or {}),
            attributes=dict(ctx.attributes),
            sender_id=ctx.msg.sender_id,
            turn_id=ctx.turn_id,
            workspace=scope.project_path,
            authority=ctx.authority,
        )

    async def _resolve_runtime_context_for_turn(
        self,
        ctx: TurnContext,
    ) -> list[RuntimeContextBlock]:
        assert ctx.request_context is not None
        return await self._resolve_runtime_context_for_request(
            ctx.request_context,
            ctx.tools if ctx.tools is not None else self.tools,
        )

    async def _resolve_runtime_context_for_request(
        self,
        request: RequestContext,
        tools: ToolRegistry,
    ) -> list[RuntimeContextBlock]:
        providers = [
            *tools.get_runtime_context_providers(),
            *self._runtime_context_providers,
        ]
        blocks = runtime_context_blocks_from_metadata(request.metadata)
        blocks.extend(await resolve_runtime_context(providers, request))
        skill_context = self.context.skills.build_explicit_skill_runtime_context(
            request.original_user_text or ""
        )
        if skill_context is not None and skill_context not in blocks:
            blocks.append(skill_context)
        return blocks

    async def _dispatch_command_inline(
        self,
        msg: InboundMessage,
        key: str,
        raw: str,
        dispatch_fn: Callable[[CommandContext], Awaitable[OutboundMessage | None]],
    ) -> None:
        """Dispatch a command directly from the run() loop and publish the result."""
        if normalize_command_text(raw).lower() == "/compact":
            # Compaction must wait for the active turn to commit its session.
            self._enqueue_session_message(msg)
            return

        # MIT-1827: a command beside a running turn is admitted too. The
        # priority controls (/stop, /restart, /status) need no authority.
        authority: TurnAuthority = UNRESTRICTED
        if not self.commands.is_priority(raw):
            authority, refusal = self._command_authority(msg, key)
            if refusal is not None and self._refused_command(raw):
                await self.bus.publish_outbound(
                    OutboundMessage(
                        channel=msg.channel,
                        chat_id=msg.chat_id,
                        content=self._authority_refused_message(msg, key),
                        metadata={**dict(msg.metadata or {}), "render_as": "text"},
                    )
                )
                await self._mark_chat_message_processed(msg)
                return

        async def dispatch_and_publish() -> None:
            ctx = CommandContext(
                msg=msg, session=None, key=key, raw=raw, loop=self, authority=authority
            )
            result = await dispatch_fn(ctx)
            if result:
                await self.bus.publish_outbound(result)
            else:
                logger.warning("Command '{}' matched but dispatch returned None", raw)
            # An inline command is complete once it has replied. Leaving its
            # durable receipt open would run it again (a second "/stop") after
            # every gateway start.
            await self._mark_chat_message_processed(msg)

        # A shell command may run for up to the configured exec timeout. Keep
        # the inbound consumer responsive when it runs beside an active turn.
        if (msg.metadata or {}).get(INBOUND_META_USER_SHELL) is True:
            self.schedule_background(dispatch_and_publish())
            return
        await dispatch_and_publish()

    async def execute_user_shell_command(self, ctx: CommandContext) -> OutboundMessage:
        """Execute one trusted user command with the active workspace policy."""
        metadata = dict(ctx.msg.metadata or {})
        tool = self.tools.get("exec")
        if tool is None:
            content = "Shell execution is disabled in this nanobot configuration."
        else:
            session = ctx.session or self.sessions.get_or_create(ctx.key)
            scope = self.workspace_scopes.for_turn(
                channel=ctx.msg.channel,
                message_metadata=metadata,
                session_metadata=session.metadata,
            )
            request_token = bind_request_context(RequestContext(
                channel=ctx.msg.channel,
                chat_id=ctx.msg.chat_id,
                message_id=metadata.get("message_id"),
                session_key=ctx.key,
                original_user_text=f"!{ctx.args.strip()}",
                runtime=ctx.runtime,
                metadata=metadata,
                sender_id=ctx.msg.sender_id,
                turn_id=metadata.get("webui_turn_id"),
                workspace=scope.project_path,
                # Ziggy-local (fork, MIT-1014): this is the user's own typed
                # command, so the exec install guard stands aside for it.
                attributes={USER_SHELL_COMMAND_ATTR: True},
                # MIT-1827: the admitted authority (``DENY_ALL`` when refused).
                authority=ctx.authority,
            ))
            workspace_token = bind_workspace_scope(scope)
            turn_scope_stack = ExitStack()
            try:
                for turn_scope in ctx.turn_scopes:
                    turn_scope_stack.enter_context(turn_scope)
                params = {"command": ctx.args.strip(), "working_dir": str(scope.project_path)}
                # MIT-1827: the session's authority limits the user's own
                # commands too: the registry's check, its denial sentence and
                # its audit row, as for a call the model made.
                started_at = time.monotonic()
                denial = self.tools.authority_denial("exec")
                if denial is not None:
                    record_denied_call(self.tools, "exec", params, denial, started_at)
                    content = denial
                else:
                    result = await tool.execute(**params)
                    content = str(result)
            finally:
                turn_scope_stack.close()
                reset_workspace_scope(workspace_token)
                reset_request_context(request_token)
        return OutboundMessage(
            channel=ctx.msg.channel,
            chat_id=ctx.msg.chat_id,
            content=content,
            metadata={**metadata, "render_as": "text"},
        )

    def _track_active_task(self, key: str, task: asyncio.Task[Any]) -> None:
        """Track active session work until its task group becomes empty."""
        tasks = self._active_tasks.setdefault(key, set())
        tasks.add(task)
        task.add_done_callback(partial(self._active_task_done, key, tasks))

    def _active_task_done(
        self,
        key: str,
        tasks: set[asyncio.Task[Any]],
        task: asyncio.Task[Any],
    ) -> None:
        tasks.discard(task)
        if not tasks and self._active_tasks.get(key) is tasks:
            self._active_tasks.pop(key, None)

    def active_turn_count(self) -> int:
        """Bare count of turns in flight, safe to expose on /health.

        Counts unfinished tasks across every tracked session plus turns
        running through ``process_direct`` (Work and cron runs), which are
        not in ``_active_tasks``. Never leaks session keys or identifiers.
        """
        tracked = sum(
            1
            for tasks in getattr(self, "_active_tasks", {}).values()
            for task in tasks
            if not task.done()
        )
        return tracked + self._direct_turn_count

    async def _cancel_active_tasks(self, key: str) -> int:
        """Cancel and await all active work for *key*.

        Returns the total number of cancelled tasks, subagents, and exec sessions.
        """
        journal_session = self.sessions.get_cached(key) or self.sessions.read_session_snapshot(key)
        journaled_followup_ids = (
            tuple(
                followup_id
                for followup in pending_followups(journal_session)
                if isinstance(
                    followup_id := followup.metadata.get(PENDING_FOLLOWUP_ID_KEY),
                    str,
                )
            )
            if journal_session is not None
            else ()
        )
        pending = self._pending_queues.get(key)
        tasks = tuple(self._active_tasks.pop(key, set()))
        # The cancelled turns read this while they unwind, to tell this stop
        # from a shutdown or a superseded recovery.
        already_stopping = key in self._stopping_sessions
        self._stopping_sessions.add(key)
        try:
            cancelled = sum(1 for t in tasks if not t.done() and t.cancel())
            for t in tasks:
                with suppress(asyncio.CancelledError, Exception):
                    await t
            if tasks and pending is not None and self._pending_queues.get(key) is pending:
                # A task cancelled before its first step never enters the worker's
                # cleanup handler. Only reclaim that worker's original inbox.
                self._pending_queues.pop(key, None)
                await self._cancel_pending_messages(key, pending, asyncio.CancelledError())
        finally:
            if not already_stopping:
                self._stopping_sessions.discard(key)
        if journaled_followup_ids and journal_session is not None:
            # Explicit session cancellation owns the follow-ups accepted before
            # it began. Gateway shutdown uses aclose() directly and keeps this
            # journal intact for startup recovery.
            current_session = self.sessions.get_cached(key) or journal_session
            acknowledge_pending_followups(current_session, journaled_followup_ids)
            self.sessions.save(current_session)
        sub_cancelled = await self.subagents.cancel_by_session(key)
        exec_cancelled = await self._exec_session_manager.terminate_by_owner(key)
        return cancelled + sub_cancelled + exec_cancelled

    async def discard_session(self, key: str) -> None:
        """Stop active work for *key* and forget its cached session."""
        self._discarding_sessions.add(key)
        try:
            self.sessions.invalidate(key)
            await self._cancel_active_tasks(key)
        finally:
            self.discard_session_file_state(key)
            self._discarding_sessions.discard(key)

    def discard_session_file_state(self, key: str) -> None:
        """Forget ephemeral file-read state for a reset or removed session."""
        self._file_state_store.discard(key)

    def _effective_session_key(self, msg: InboundMessage) -> str:
        """Return the session key used for task routing and mid-turn injections."""
        if self._unified_session and not msg.session_key_override:
            return UNIFIED_SESSION_KEY
        return msg.session_key

    def _can_inject_message(self, msg: InboundMessage) -> bool:
        """Keep independent turns and controls out of user-input batches."""
        if turn_continuation.internal_continuation_inbound(msg.metadata) or any(
            coordinator.owns_turn(msg) for coordinator in self._automation_turn_coordinators
        ):
            return False
        return msg.channel == "system" or not self.commands.is_dispatchable_command(
            msg.content.strip()
        )

    def _idle_events(
        self,
        session_key: str,
    ) -> EventSink:
        """Bind one idle compaction to its current user-facing destination."""
        session = self.sessions.get_or_create(session_key)
        return self.turn_delivery_factory.session_events(
            session_key, session.metadata,
        )

    def _remember_session_route(
        self,
        session: Session,
        msg: InboundMessage,
        *,
        delivery: TurnDelivery,
        is_user_turn: bool,
    ) -> None:
        """Remember the latest user-facing destination, including channel threads."""
        if (
            not is_user_turn
            or msg.channel in {"cli", "system"}
            or msg.sender_id == "subagent"
        ):
            return
        _, automation_metadata = automation_history_overrides(msg.metadata)
        if automation_metadata:
            return
        delivery.remember_session_route(session.metadata)
        if self._unified_session and session.key == UNIFIED_SESSION_KEY:
            remember_last_channel(session.metadata, msg.channel, msg.chat_id)

    def _turn_runtime_for_reasoning_profile(
        self,
        runtime: LLMRuntime,
        request_metadata: Mapping[str, Any] | None,
        transcript_input: TranscriptInput | None,
        initial_messages: list[dict[str, Any]] | None,
    ) -> tuple[LLMRuntime, str | None, bool]:
        """Bind this turn's reasoning profile to a freshly derived runtime.

        Port of the production turn-entry binding (feat/shared-rooms
        1ff35d02 / cfccc2a2).  The profile arrives on the turn metadata;
        raw ``reasoning_effort`` / ``max_tokens`` metadata overrides win
        over a profile, exactly as on production.  An absent value leaves
        the admitted generation untouched (the provider decides effort for
        itself); a present-but-unknown value resolves as ``auto`` per the
        MIT-1409 acceptance criteria — production rejects those at the
        frame/REST edges and never lets one reach the loop, so the issue
        text, not production, is the spec here.  The resolved ``auto``
        generation is applied like any other profile, as production does;
        the bounded escalation ladder behind ``allow_escalation`` is owned
        by the runner (MIT-1410): the resolved profile name and the policy's
        one-shot escalation verdict are returned alongside the runtime and
        ride the run spec, so a triggered auto turn re-tries at the next
        tier and nothing else can escalate.  Production mutated its
        (shared, mutable) provider
        around the call and restored it afterwards; 0.3.0 generation lives
        on the frozen ``LLMRuntime`` value, so the override is derived here
        and carried by this turn's run spec alone — the shared runtime is
        never mutated and later turns need no restoration.
        """
        if not isinstance(request_metadata, Mapping) or not request_metadata:
            return runtime, None, False
        raw_profile = request_metadata.get("reasoning_profile")
        requested_profile = parse_reasoning_profile(raw_profile)
        if requested_profile is None and raw_profile is not None:
            requested_profile = ReasoningProfile.AUTO
            logger.debug(
                "Unknown reasoning profile value {!r} on turn metadata; resolving as auto",
                raw_profile,
            )
        uses_raw_generation_controls = (
            "reasoning_effort" in request_metadata or "max_tokens" in request_metadata
        )
        if requested_profile is not None and not uses_raw_generation_controls:
            decision = resolve_reasoning_profile(
                requested_profile,
                _reasoning_profile_messages(transcript_input, initial_messages),
                background_work=scheduling_class_for_turn(request_metadata) == "background",
            )
            logger.info(
                "Reasoning profile requested={} resolved={} source={} classifier_candidate={}",
                decision.requested.value,
                decision.generation.name.value,
                decision.source,
                decision.classifier_candidate,
            )
            return (
                runtime.with_generation_overrides(
                    temperature=decision.generation.temperature,
                    max_tokens=decision.generation.max_tokens,
                    reasoning_effort=decision.generation.reasoning_effort,
                ),
                decision.generation.name.value,
                decision.allow_escalation,
            )
        candidate_effort = request_metadata.get("reasoning_effort")
        run_reasoning_effort = candidate_effort if isinstance(candidate_effort, str) else None
        candidate_max_tokens = request_metadata.get("max_tokens")
        run_max_tokens = (
            candidate_max_tokens
            if isinstance(candidate_max_tokens, int) and not isinstance(candidate_max_tokens, bool)
            else None
        )
        if run_reasoning_effort is None and run_max_tokens is None:
            return runtime, None, False
        return (
            runtime.with_generation_overrides(
                reasoning_effort=run_reasoning_effort,
                max_tokens=run_max_tokens,
            ),
            None,
            False,
        )

    async def _run_agent_loop(
        self,
        transcript_input: TranscriptInput,
        events: EventSink = NO_EVENTS,
        streaming: bool = False,
        *,
        runtime: LLMRuntime,
        session: Session | None = None,
        pending_queue: asyncio.Queue[InboundMessage] | None = None,
        ephemeral: bool = False,
        run_extra_hooks_for_ephemeral: bool = False,
        hooks: list[AgentHook] | None = None,
        hook_factories: list[AgentTurnHookFactory] | None = None,
        turn_scopes: list[AbstractContextManager[Any]] | None = None,
        tools: ToolRegistry | None = None,
        request_context: RequestContext | None = None,
        idempotency_scope: str | None = None,
        provider_state: ProviderConversationState | None = None,
        publish_file_turn: PublishFileTurn | None = None,
        initial_messages: list[dict[str, Any]] | None = None,
        injected_messages_sink: list[InboundMessage] | None = None,
        turn_id: str | None = None,
        open_ask_call_id: str | None = None,
        chat_model: ChatModelResolution | None = None,
        auxiliary_runtime: LLMRuntime | None = None,
    ) -> AgentRunResult:
        """Run the agent iteration loop.

        *events*: scoped operation and output events.
        *streaming*: request incremental output from the runner.
        ``resuming=True`` means the active turn continues. ``merge_next=True`` means
        the next text segment belongs to the same user-visible assistant message.

        When *initial_messages* is given it replaces the built transcript
        outright (used to resume a turn parked on ``ask_user``); *transcript_input*
        is then only kept for save-boundary bookkeeping.

        Returns the complete result produced by ``AgentRunner``.
        """
        self._sync_subagent_runtime_limits()

        # Ziggy-local (MIT-1486): messages the pending-queue drain below
        # absorbs into this turn (as opposed to the message that started it).
        # Shared with the caller via ``injected_messages_sink`` when given, so
        # it can mark their durable chat receipts processed once the turn
        # completes -- mirroring what happens to the root message.
        injected_messages: list[InboundMessage] = (
            injected_messages_sink if injected_messages_sink is not None else []
        )

        if (
            events.publish is not None
            and session is not None
            and not ephemeral
            and session.policy.persist
        ):
            # Tool activity must survive a mid-turn crash: an interrupted turn
            # still needs its Activity rows, and they can only be rebuilt from
            # what reached the session file. Record at publish time so every
            # lifecycle phase (start / end / error) is durable as it happens,
            # mirroring the 0.2.x progress-callback seam.
            _publish_events = events.publish

            async def _record_tool_activity(event: AgentEvent) -> None:
                if isinstance(event, ProgressEvent) and event.tool_events:
                    # Copy first: the payload is frozen for everything else that
                    # consumes it (websocket wire, transcript journal).
                    record_tool_activity(
                        session,
                        [dict(tool_event) for tool_event in event.tool_events],
                    )
                    # Metadata-only atomic write (manager.py update_metadata).
                    # A full save would rewrite and fsync the whole transcript
                    # on every tool start/end, which is exactly the cost
                    # save_runtime_checkpoint/update_session_metadata exist to
                    # avoid. Fall back to a full save only when the file is not
                    # there yet (e.g. the first turn raced its turn-start save).
                    records = list(session.metadata.get(ACTIVITY_HISTORY_KEY, []))
                    if not self.sessions.update_session_metadata(
                        session.key,
                        {ACTIVITY_HISTORY_KEY: records},
                        fsync=True,
                        # A metadata-only write leaves ``updated_at`` untouched,
                        # which would freeze the webui-thread ETag variant (it
                        # hashes ``session_updated_at``) and let a poller sit on
                        # 304s and miss the freshly recoverable row. Bump it.
                        touch_updated_at=True,
                    ):
                        self.sessions.save(session, fsync=True)
                await _publish_events(event)

            events = EventSink(_record_tool_activity, events.accepts)

        # Sticky for the whole turn (SR-09): set before any non-read-only call
        # executes and never cleared, because each checkpoint replaces the
        # previous one and earlier calls are not persisted until the turn ends.
        turn_had_write = False

        async def _checkpoint(payload: dict[str, Any]) -> None:
            nonlocal turn_had_write
            if session is None:
                return
            public_payload = dict(payload)
            for call in public_payload.get("pending_tool_calls") or []:
                function = call.get("function") if isinstance(call, dict) else None
                name = function.get("name") if isinstance(function, dict) else None
                if not isinstance(name, str) or not effective_tools.is_read_only(name):
                    turn_had_write = True
            public_payload["turn_had_write"] = turn_had_write
            private_state = public_payload.pop("provider_state", None)
            public_payload.pop(self._PROVIDER_STATE_CHECKPOINT_VERSION_KEY, None)
            if "provider_state" in payload and (
                private_state is None
                or isinstance(private_state, ProviderConversationState)
            ):
                session.provider_state = private_state
                public_payload[self._PROVIDER_STATE_CHECKPOINT_VERSION_KEY] = (
                    self._PROVIDER_STATE_CHECKPOINT_VERSION
                )
            self._set_runtime_checkpoint(session, public_payload)

        async def _drain_pending(
            *,
            first_msg: InboundMessage | None = None,
        ) -> list[dict[str, Any]]:
            """Drain one atomic snapshot of messages already available."""
            if pending_queue is None:
                return []

            # Capture the boundary before converting any message. Conversion
            # resolves runtime context and may await, so reading until QueueEmpty
            # afterwards would let later arrivals leak into this model step.
            pending_messages: list[InboundMessage] = []
            if first_msg is not None:
                pending_messages.append(first_msg)
            snapshot_size = pending_queue.qsize()
            for _ in range(snapshot_size):
                try:
                    pending_messages.append(pending_queue.get_nowait())
                except asyncio.QueueEmpty:
                    break

            async def _to_user_message(pending_msg: InboundMessage) -> dict[str, Any] | None:
                content = pending_msg.content
                image_paths = pending_msg.media if pending_msg.media else None
                if image_paths:
                    content, image_paths = reference_non_image_attachments(
                        content,
                        image_paths,
                    )
                    image_paths = image_paths or None
                user_content = self.context.build_user_content(
                    content,
                    image_paths=image_paths,
                )
                row: dict[str, Any] = {"role": "user", "content": user_content}
                metadata_value = cast(object, pending_msg.metadata)
                metadata = (
                    pending_msg.metadata
                    if isinstance(metadata_value, dict)
                    else {}
                )
                # MIT-1827 join barrier: every pending message (subagent
                # results too) joins only under the running turn's authority;
                # otherwise it waits for its own turn and its own admission.
                if not self._joins_running_turn(metadata, session, request_ctx.authority):
                    return None
                if pending_msg.is_user_input:
                    scope = self.workspace_scopes.for_turn(
                        channel=pending_msg.channel,
                        message_metadata=metadata,
                        session_metadata=session.metadata if session is not None else None,
                    )
                    # A follow-up cannot inherit another input's tool authority.
                    # Leave it for the FIFO worker to run with its own scope.
                    if scope != effective_scope:
                        return None
                    pending_request = RequestContext(
                        channel=pending_msg.channel,
                        chat_id=pending_msg.chat_id,
                        message_id=metadata.get("message_id"),
                        session_key=active_session_key,
                        original_user_text=pending_msg.content,
                        runtime=runtime,
                        metadata=dict(metadata),
                        attributes=dict(request_ctx.attributes),
                        sender_id=pending_msg.sender_id,
                        turn_id=request_ctx.turn_id,
                        workspace=scope.project_path,
                        # MIT-1827: equal to this message's own authority,
                        # or the join barrier above held it back.
                        authority=request_ctx.authority,
                    )
                    blocks = await self._resolve_runtime_context_for_request(
                        pending_request,
                        effective_tools,
                    )
                    row["content"], runtime_marker = append_runtime_context(
                        user_content,
                        blocks,
                    )
                    if runtime_marker is not None:
                        row["_meta"] = {
                            RUNTIME_CONTEXT_MESSAGE_META: runtime_marker,
                        }
                if (
                    pending_msg.sender_id == "subagent"
                    and metadata.get("injected_event") == "subagent_result"
                ):
                    subagent_marker: dict[str, Any] = {"kind": "subagent_result"}
                    task_id = metadata.get("subagent_task_id")
                    if isinstance(task_id, str) and task_id:
                        subagent_marker["subagent_task_id"] = task_id
                        row["subagent_task_id"] = task_id
                    row[HIDDEN_HISTORY_META] = subagent_marker
                    row["injected_event"] = "subagent_result"
                followup_id = metadata.get(PENDING_FOLLOWUP_ID_KEY)
                if isinstance(followup_id, str) and followup_id:
                    row[PENDING_FOLLOWUP_ID_KEY] = followup_id
                return row

            consumed = 0
            try:
                converted: list[dict[str, Any]] = []
                for pending_msg in pending_messages:
                    # Independent turns are FIFO barriers. Their worker path
                    # owns completion, command dispatch, and control metadata.
                    if not self._can_inject_message(pending_msg):
                        break
                    row = await _to_user_message(pending_msg)
                    if row is None:
                        break
                    converted.append(row)
                consumed = len(converted)
                # MIT-1486: record the messages this drain actually committed
                # into the turn (the requeued remainder below is NOT recorded)
                # so the caller can mark their durable chat receipts processed
                # once the turn completes, same as the message that started it.
                injected_messages.extend(pending_messages[:consumed])
                return converted
            finally:
                # Commit only a successfully converted prefix. On failure or
                # cancellation, return the whole snapshot ahead of later arrivals.
                unconsumed = pending_messages[consumed:]
                if unconsumed:
                    later = [pending_queue.get_nowait() for _ in range(pending_queue.qsize())]
                    for pending_msg in [*unconsumed, *later]:
                        pending_queue.put_nowait(pending_msg)

        terminal_wait_deadline: float | None = None

        async def _wait_for_pending() -> list[dict[str, Any]]:
            """Wait for a pending result only when the runner is ready to exit."""
            nonlocal terminal_wait_deadline

            items = await _drain_pending()
            if (
                items
                or pending_queue is None
                or session is None
                or self.subagents.get_running_count_by_session(session.key) == 0
            ):
                return items

            now = asyncio.get_running_loop().time()
            if terminal_wait_deadline is None:
                terminal_wait_deadline = now + _SUBAGENT_TERMINAL_WAIT_SECONDS
            remaining = terminal_wait_deadline - now
            if remaining <= 0:
                return []

            try:
                msg = await asyncio.wait_for(pending_queue.get(), timeout=remaining)
            except asyncio.TimeoutError:
                logger.warning(
                    "Timeout waiting for sub-agent completion before session {} exits",
                    session.key,
                )
                return []

            return await _drain_pending(first_msg=msg)

        request_ctx = request_context or RequestContext(
            channel="cli",
            chat_id="direct",
            session_key=session.key if session is not None else None,
            runtime=runtime,
            # MIT-1827: only callers without a turn reach this default; a turn
            # always passes its own context with the admitted authority.
            authority=UNRESTRICTED,
        )
        active_session_key = session.key if session else request_ctx.session_key
        request_metadata = request_ctx.metadata
        # MIT-1400: a shared-room session is never consolidated into the
        # owner's memory (production feat/shared-rooms skips consolidation and
        # raw-archiving for room turns). Either signal marks the turn a room.
        shared_room_turn = transcript_input.shared_room or (
            isinstance(request_metadata, dict)
            and request_metadata.get("shared_room") is True
        )
        effective_scope = self.workspace_scopes.for_turn(
            channel=request_ctx.channel,
            message_metadata=request_metadata,
            session_metadata=session.metadata if session is not None else None,
        )
        transcript_builder = partial(
            self._build_transcript_for_turn,
            channel=request_ctx.channel,
            workspace=effective_scope.project_path,
            include_memory=session.policy.persist if session is not None else True,
        )
        if request_context is None:
            request_ctx = dataclasses.replace(
                request_ctx,
                workspace=effective_scope.project_path,
            )
        effective_tools = tools if tools is not None else self.tools
        file_state_token = bind_file_states(self._file_state_store.for_session(active_session_key))
        request_token = bind_request_context(request_ctx)
        idempotency_scope_token = bind_turn_idempotency_scope(idempotency_scope)
        workspace_token = bind_workspace_scope(effective_scope)
        # The publication binding is task-scoped contextvars state: it is set
        # here, inside the single task that executes this turn, and undone in
        # the ``finally`` below so it can never leak past the run. A leaked
        # binding would let the next turn publish into this conversation's
        # slot (MIT-1030).
        publication_token = (
            bind_publish_file_turn(publish_file_turn)
            if publish_file_turn is not None
            else None
        )
        # MIT-1409: bind this turn's reasoning profile to the provider call,
        # as production does at turn entry (feat/shared-rooms 1ff35d02 /
        # cfccc2a2).  Computed BEFORE the turn's contextvars are bound below:
        # the helper is pure (metadata + messages only), and a raise after
        # ``set_scheduling_class``/``set_work_context`` would leak the class
        # and Work context into the task, since their resets live in the
        # ``try``'s ``finally`` that we would never enter.  The derived
        # runtime carries the resolved generation for THIS turn's run only;
        # the admitted runtime is a frozen value and is never touched, so
        # the next turn starts from the base generation again.  Alongside the
        # runtime, the helper returns the resolved profile name and the
        # policy's one-shot escalation verdict; both ride the run spec below
        # so the runner's bounded auto ladder (MIT-1410) can act on them.
        turn_runtime, turn_reasoning_profile, turn_allow_escalation = (
            self._turn_runtime_for_reasoning_profile(
                runtime,
                request_metadata,
                transcript_input,
                initial_messages,
            )
        )
        # MIT-2378: behind an inference gateway, the chat's thinking switch
        # (owner chat turns only) replaces the per-message profile decision.
        turn_runtime, turn_reasoning_profile, turn_allow_escalation = apply_chat_thinking(
            runtime,
            (turn_runtime, turn_reasoning_profile, turn_allow_escalation),
            chat_model,
        )
        # Ziggy-local (TP-02 / MIT-1853): the turn's provenance record takes
        # the model, preset and resolved reasoning profile from this decision
        # (design section 2) — the same values that ride the run spec below.
        provenance_record = self.runtime_event_publisher.current_turn_provenance(
            active_session_key
        )
        if provenance_record is not None:
            with _provenance_boundary("recording the turn runtime"):
                provenance_record.model = turn_runtime.model
                provenance_record.model_preset = turn_runtime.model_preset
                provenance_record.reasoning_profile = turn_reasoning_profile
        # The admission gateway caps background concurrency by the
        # ``X-Ziggy-Scheduling-Class`` header, which the provider reads from
        # this contextvar. Bound per turn inside the turn's own task (so a
        # concurrent interactive turn never sees it) and reset in ``finally``
        # so a finished Work run cannot leave later turns marked background.
        scheduling_token = set_scheduling_class(scheduling_class_for_turn(request_metadata))
        # Ziggy-local (MIT-1010): report_progress / publish_artifact resolve the
        # task from contextvars. The work_task cron runner binds them around its
        # own process_direct call; a task created over work.create arrives as an
        # ordinary inbound message, so bind them here from the turn metadata too.
        # Binding to None for a non-Work turn is deliberate: a nested run must
        # not inherit an outer task and write rows against it.
        run_task_id = work_task_id(request_metadata)
        work_tokens = set_work_context(
            store=self.work_store if run_task_id else None,
            task_id=run_task_id,
            workspace=self.workspace if run_task_id else None,
        )
        turn_scope_stack = ExitStack()
        # Compute lazily because create_goal may create goal metadata during this run.
        def _goal_continue() -> str | None:
            _goal_lines = goal_state_runtime_lines(session.metadata if session is not None else None)
            if not _goal_lines:
                return None
            return (
                "You have an active sustained goal:\n\n"
                + "\n".join(_goal_lines)
                + "\n\nPlease continue working toward the objective using your tools, "
                "or call update_goal with action='complete' if the work is truly finished."
            )

        session_metadata = session.metadata if session is not None else None
        try:
            for scope in turn_scopes or ():
                turn_scope_stack.enter_context(scope)
            hook = build_agent_turn_hook(AgentTurnHookSpec(
                events=events,
                streaming=streaming,
                channel=request_ctx.channel,
                chat_id=request_ctx.chat_id,
                message_id=request_ctx.message_id,
                metadata=request_metadata,
                attributes=dict(request_ctx.attributes),
                session_key=active_session_key,
                workspace=effective_scope.project_path,
                tool_hint_max_length=self.tool_hint_max_length,
                pdf_passwords=self._pdf_password_store.for_session(
                    self.workspace, active_session_key,
                ),
                registered_hook_factories=self._hook_factories,
                turn_hook_factories=list(hook_factories or []),
                registered_hooks=self._extra_hooks,
                turn_hooks=list(hooks or []),
                ephemeral=ephemeral,
                run_extra_hooks_for_ephemeral=run_extra_hooks_for_ephemeral,
            ))
            result = await self.runner.run(AgentRunSpec(
                initial_messages=initial_messages,
                tools=effective_tools,
                runtime=turn_runtime,
                reasoning_profile=turn_reasoning_profile,
                allow_reasoning_escalation=turn_allow_escalation,
                turn_id=turn_id,
                open_ask_call_id=open_ask_call_id,
                max_prompt_tokens=prompt_cap_tokens(
                    chat_model,
                    turn_runtime.context_window_tokens,
                ),
                max_iterations=self.max_iterations,
                max_tool_result_chars=self.max_tool_result_chars,
                transcript_input=None if initial_messages is not None else transcript_input,
                transcript_builder=transcript_builder,
                hook=hook,
                concurrent_tools=True,
                workspace=effective_scope.project_path,
                session_key=session.key if session else None,
                provider_retry_mode=self.provider_retry_mode,
                checkpoint_callback=_checkpoint,
                consolidate_history=(
                    None
                    if initial_messages is not None
                    or session is None
                    or ephemeral
                    or shared_room_turn
                    else partial(
                        self.consolidator.summarize_transcript,
                        runtime=auxiliary_runtime or runtime,
                        session_key=session.key,
                        tools=effective_tools.get_definitions(),
                    )
                ),
                consolidate_provider_compaction=(
                    None
                    if initial_messages is not None
                    or session is None
                    or ephemeral
                    or shared_room_turn
                    else partial(
                        self.consolidator.summarize_provider_compaction,
                        runtime=auxiliary_runtime or runtime,
                        session_key=session.key,
                        tools=effective_tools.get_definitions(),
                    )
                ),
                injection_callback=_drain_pending,
                terminal_injection_callback=_wait_for_pending,
                continuation_callback=_goal_continue,
                finalize_on_max_iterations=turn_continuation.should_finalize_on_max_iterations(
                    pending_queue_available=pending_queue is not None and session is not None,
                    session_metadata=session_metadata,
                    message_metadata=request_metadata,
                ),
                provider_state=provider_state,
                llm_usage_source=source_from_request(
                    active_session_key,
                    channel=request_ctx.channel,
                    metadata=request_metadata,
                ),
                events=events,
            ))
        finally:
            # Every exit path — happy, error, and cancellation (CancelledError
            # unwinds through ``finally``) — must release the publication
            # binding before the other turn-scoped tokens.
            if publication_token is not None:
                reset_publish_file_turn(publication_token)
            turn_scope_stack.close()
            reset_work_context(work_tokens)
            reset_workspace_scope(workspace_token)
            reset_turn_idempotency_scope(idempotency_scope_token)
            reset_request_context(request_token)
            reset_file_states(file_state_token)
            reset_scheduling_class(scheduling_token)
        if session is not None and not ephemeral:
            session.provider_state = result.provider_state
        if result.stop_reason == "max_iterations":
            logger.warning("Max iterations ({}) reached", self.max_iterations)
            should_stream = turn_continuation.should_stream_budget_response(
                stop_reason=result.stop_reason,
                pending_queue_available=pending_queue is not None and session is not None,
                session_metadata=session_metadata,
                message_metadata=request_metadata,
            )
            # Push final content through stream so streaming channels (e.g. Feishu)
            # update the card instead of leaving it empty.
            if events.publish is not None and streaming and should_stream:
                stream_content = (
                    result.pending_stream_content
                    if result.pending_stream_content is not None
                    else result.final_content or ""
                )
                await events.publish(StreamDeltaEvent(content=stream_content))
                await events.publish(StreamEndEvent())
        elif result.stop_reason == "error":
            logger.error("LLM returned error: {}", (result.final_content or "")[:200])
        return result

    def _check_expired_sessions_if_due(self) -> None:
        """Scan idle sessions no more often than the configured interval."""
        now = time.monotonic()
        if now < self._next_idle_compact_check_at:
            return
        self._next_idle_compact_check_at = now + self._idle_compact_check_interval_s
        self.auto_compact.check_expired(
            self.schedule_background,
            self.runtime_for_session,
            active_session_keys=self._pending_queues.keys(),
        )

    def _start_recall_backfill(self) -> None:
        """Reconcile the recall index with the transcripts already on disk.

        Ziggy-local (fork, MIT-1013). This is what makes an existing
        deployment's history searchable with no migration step, and it is the
        repair path after a damaged index is discarded. Off the event loop:
        it is pure SQLite and file I/O, and a slow tenant must not delay the
        first turn.
        """
        indexer = self._recall_indexer
        if indexer is None:
            return

        def _run() -> None:
            try:
                indexer.index_memory_files(self.context.memory)
                indexer.backfill(self.sessions)
            except Exception:
                logger.exception("Recall backfill failed")

        task = asyncio.create_task(asyncio.to_thread(_run))
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def run(self) -> None:
        """Run the agent loop, dispatching messages as tasks to stay responsive to /stop."""
        self._running = True
        try:
            logger.info("Agent loop started")
            self._start_recall_backfill()

            while self._running:
                try:
                    msg = await asyncio.wait_for(self.bus.consume_inbound(), timeout=1.0)
                except asyncio.TimeoutError:
                    self._check_expired_sessions_if_due()
                    continue
                except asyncio.CancelledError:
                    # Preserve real task cancellation so shutdown can complete cleanly.
                    # Only ignore non-task CancelledError signals that may leak from integrations.
                    if not self._running or task_is_cancelling():
                        raise
                    logger.warning(
                        "Ignoring leaked CancelledError while consuming inbound messages"
                    )
                    continue
                except Exception as e:
                    logger.warning("Error consuming inbound message: {}, continuing...", e)
                    continue

                # MIT-1811: during the shutdown drain no new turn may start.
                # A message pulled off the bus is dropped unprocessed; its
                # durable receipt stays unprocessed, so the next gateway start
                # replays it from ChatInboxStore. A subagent result for a
                # session that is still running goes through: the in-flight
                # turn needs it to finish, and it has no receipt to replay.
                if self._draining and not self._completes_inflight_turn(msg):
                    continue
                # MIT-2369: a redelivered message already stored as an answer
                # is routed nowhere: not as a turn, not as a follow-up.
                if self._answer_already_consumed(msg):
                    await self._mark_chat_message_processed(msg)
                    continue
                # MIT-2406: a redelivery of a message the session already
                # holds is dropped before recovery admission or queueing.
                if await self._drop_held_redelivery(msg):
                    continue

                raw = msg.content.strip()
                effective_key = self._effective_session_key(msg)
                if await agent_context.handle_runtime_control(self, msg, self.tools):
                    continue
                if msg.require_existing_session and not self._session_exists(effective_key):
                    continue
                if msg.is_user_input:
                    await self.runtime_event_publisher.user_input_accepted(msg, effective_key)
                # Slash commands are owner capabilities. A guest turn in a
                # shared room must never reach the command router.
                room_turn = self._shared_room_turn(msg)
                if (
                    msg.channel != "system"
                    and not room_turn
                    and self.commands.is_priority(raw)
                ):
                    await self._dispatch_command_inline(
                        msg, effective_key, raw,
                        self.commands.dispatch_priority,
                    )
                    continue
                routed_msg = msg
                if effective_key != msg.session_key:
                    routed_msg = dataclasses.replace(
                        msg,
                        session_key_override=effective_key,
                    )
                # A newer WebUI message must supersede an explicit recovery
                # before it is injected into that recovery's pending queue.
                # Without this admission point, a recovered turn could finish
                # first and only then observe the user's newer request.
                if (
                    effective_key in self._pending_queues
                    and msg.channel == "websocket"
                    and self._recovery_admission is not None
                    and not await self._recovery_admission.admit(routed_msg)
                ):
                    continue
                # If this session already has an active pending queue (i.e. a task
                # is processing this session), route the message there for mid-turn
                # injection instead of creating a competing task.
                if effective_key in self._pending_queues:
                    # Non-priority commands must not be queued for injection;
                    # dispatch them directly (same pattern as priority commands).
                    if (
                        msg.channel != "system"
                        and not room_turn
                        and self.commands.is_dispatchable_command(raw)
                    ):
                        await self._dispatch_command_inline(
                            msg, effective_key, raw,
                            self.commands.dispatch,
                        )
                        continue
                self._enqueue_session_message(routed_msg)
        finally:
            await self.aclose()

    def preserve_inflight_turns_on_shutdown(self) -> None:
        """Keep durable checkpoints when the owning gateway exits.

        Normal cancellation intentionally materializes partial output so a
        user-stopped turn leaves a readable conversation.  Gateway lifecycle
        shutdown is different: RecoveryCoordinator needs the checkpoint intact
        to safely offer the unfinished turn for explicit continuation later.
        """
        self._preserve_inflight_turns_on_shutdown = True

    def _journal_pending_message(
        self,
        session_key: str,
        msg: InboundMessage,
    ) -> InboundMessage:
        """Persist a recoverable WebUI follow-up before adding it to the inbox."""
        if not self._can_inject_message(msg):
            return msg
        session = self.sessions.get_or_create(session_key)
        followup_id = record_pending_followup(session, msg)
        if followup_id is None:
            return msg
        pending_msg = dataclasses.replace(
            msg,
            metadata={
                **msg.metadata,
                PENDING_FOLLOWUP_ID_KEY: followup_id,
            },
        )
        self.sessions.save(session)
        return pending_msg

    def _enqueue_session_message(self, msg: InboundMessage) -> None:
        """Admit session work without waiting for its execution or result."""
        session_key = self._effective_session_key(msg)
        if session_key != msg.session_key:
            msg = dataclasses.replace(msg, session_key_override=session_key)

        for coordinator in self._automation_turn_coordinators:
            if coordinator.defer_if_active(
                msg,
                session_key=session_key,
                active_session_keys=self._pending_queues.keys(),
            ):
                return

        pending = self._pending_queues.get(session_key)
        if pending is not None:
            # MIT-2407: the session is busy, so this message does not create it.
            strip_first_message_choice(msg.metadata)
            # MIT-2369: a message that waits behind (or is injected into) a
            # running turn arrived while the ask ledger may have reported no
            # question waiting; if so it is never an answer, even when it runs
            # as its own turn after that one ended. Stamped before journaling
            # so a requeue after a restart keeps it.
            cached = self.sessions.get_cached(session_key)
            if cached is not None and answer_held(cached.metadata):
                msg.metadata[ASK_ANSWER_HELD_INBOUND_META] = True
            pending.put_nowait(self._journal_pending_message(session_key, msg))
            return

        new_pending: asyncio.Queue[InboundMessage] = asyncio.Queue()
        new_pending.put_nowait(msg)
        self._pending_queues[session_key] = new_pending
        task = asyncio.create_task(self._run_session_queue(session_key, new_pending))
        self._track_active_task(session_key, task)

    async def _run_session_queue(
        self,
        session_key: str,
        pending: asyncio.Queue[InboundMessage],
    ) -> None:
        """Run the sole worker for a session until its inbox is empty."""
        try:
            while self._pending_queues.get(session_key) is pending:
                try:
                    msg = pending.get_nowait()
                except asyncio.QueueEmpty:
                    # Idle-only automation follows all accepted user input on
                    # this same worker, including before the bus loop starts.
                    deferred = self._deferred_automation_turns.get(session_key)
                    if not deferred:
                        break
                    msg = deferred.pop(0)
                    if not deferred:
                        self._deferred_automation_turns.pop(session_key)
                try:
                    await self._dispatch_one(msg, pending)
                except asyncio.CancelledError as exc:
                    for coordinator in self._automation_turn_coordinators:
                        coordinator.complete(msg, error=exc)
                    raise
                except Exception:
                    logger.exception(
                        "Session worker failed one message for {}; continuing FIFO",
                        session_key,
                    )
        except asyncio.CancelledError as exc:
            await self._cancel_pending_messages(session_key, pending, exc)
            raise
        finally:
            owns_queue = self._pending_queues.get(session_key) is pending
            if owns_queue:
                self._pending_queues.pop(session_key, None)

    async def _cancel_pending_messages(
        self,
        session_key: str,
        pending: asyncio.Queue[InboundMessage],
        error: asyncio.CancelledError,
    ) -> None:
        """Complete queued independent turns after their session worker stops."""
        for msg in self._deferred_automation_turns.pop(session_key, []):
            pending.put_nowait(msg)
        user_stop = self._cancellation_is_user_stop(session_key)
        while not pending.empty():
            msg = pending.get_nowait()
            for coordinator in self._automation_turn_coordinators:
                coordinator.complete(msg, error=error)
            if (
                msg.channel != "system"
                and normalize_command_text(msg.content).lower() == "/compact"
            ):
                delivery = self.turn_delivery_factory.unrouted(msg, session_key)
                await delivery.complete(None, publish_completion=True)
            elif user_stop:
                # A stopped message never runs. One that had opened a WebUI
                # turn (it was accepted while the chat was idle) still owes
                # that turn its end, and none of them may be replayed from
                # the durable inbox by the next gateway start.
                # A queued recovery continuation is a turn of its own too.
                metadata = msg.metadata or {}
                if (
                    WEBSOCKET_TURN_OWNER_METADATA_KEY in metadata
                    or RECOVERY_INBOUND_METADATA_KEY in metadata
                ):
                    delivery = self.turn_delivery_factory.unrouted(msg, session_key)
                    await self._end_stopped_turn(delivery, msg, publish_idle=True)
                else:
                    await self._mark_chat_message_processed(msg)

    def _close_unsaved_turn(self, session: Session, *, superseded: bool = False) -> bool:
        """End a turn left open without its normal save; True when one was closed.

        The one place (MIT-2369) that closes a turn which ended by raising,
        by Stop or by any other cancellation, whatever path ran it
        (``_dispatch_one``, ``process_direct`` for CLI, API, SDK, heartbeat
        and Work, cron, recovery continuations): the checkpoint's completed
        steps are kept, or the bare pending turn gets its interruption
        row, the pending-turn marker goes, and the record is saved. That
        save is the one that lets the ask ledger report a question waiting
        again. Never raises; a failed save is logged without a traceback
        (the session's frames hold the user's text).
        """
        try:
            restored = restore_runtime_checkpoint(session)
            closed = restore_pending_interruption(session, superseded=superseded)
            if not (restored or closed):
                return False
            self._clear_pending_user_turn(session)
            self.sessions.save(session)
            return True
        except Exception as exc:
            logger.warning(
                "Could not close the unsaved turn for {}: {}",
                session.key,
                type(exc).__name__,
            )
            return False

    def _close_turn_without_save(self, ctx: TurnContext, exc: BaseException) -> None:
        """Close ``ctx``'s turn when it raised or was cancelled (see ``_close_unsaved_turn``).

        Two cancellations keep the turn open on purpose: gateway shutdown,
        whose checkpoint ``RecoveryCoordinator`` offers to continue after the
        restart, and discarding the session, which deletes it. A recovery
        continuation cancelled because a newer message superseded it is
        closed as superseded (``RecoveryCoordinator.admit`` reports it).
        """
        session = ctx.session
        if session is None or ctx.ephemeral:
            return
        self._close_session_turn(session, ctx.msg, ctx.session_key, exc)

    def _close_session_turn(
        self,
        session: Session,
        msg: InboundMessage,
        session_key: str,
        exc: BaseException,
    ) -> None:
        """The policy half of ``_close_turn_without_save``, given the session.

        ``_dispatch_one`` also calls it for a cancellation that lands outside
        ``_process_message_impl`` (the turn is then closed by the same rule;
        a turn already closed where it unwound is left as it is).
        """
        policy = getattr(session, "policy", None)
        if policy is not None and not policy.persist:
            return
        superseded = False
        if isinstance(exc, asyncio.CancelledError):
            if (
                self._preserve_inflight_turns_on_shutdown
                or session_key in self._discarding_sessions
            ):
                return
            superseded = (
                RECOVERY_INBOUND_METADATA_KEY in msg.metadata
                and not self._cancellation_is_user_stop(session_key)
            )
        if self._close_unsaved_turn(session, superseded=superseded):
            logger.info("Closed the unsaved turn for session {}", session.key)

    def _cancellation_is_user_stop(self, session_key: str) -> bool:
        """Whether the cancellation unwinding now is an explicit ``/stop``.

        Discarding a session deletes it, gateway shutdown hands the turn to
        ``RecoveryCoordinator`` and the durable inbox, and a newer message
        superseding a recovery reports through the recovery state. None of
        those is a turn the user stopped, so none gets a ``cancelled`` end.
        """
        return (
            session_key in self._stopping_sessions
            and session_key not in self._discarding_sessions
            and not self._preserve_inflight_turns_on_shutdown
        )

    async def _end_stopped_turn(
        self,
        delivery: TurnDelivery,
        msg: InboundMessage,
        *,
        publish_idle: bool,
        absorbed: Sequence[InboundMessage] = (),
    ) -> None:
        """Publish the single ``cancelled`` end of a turn the user stopped.

        ``publish_idle`` is for turns that never reached the ``finally`` that
        normally reports idle: without it a turn whose end could not be
        persisted would stay registered as running.
        """
        # A turn stopped before it entered its body (still queued, or waiting
        # for admission) skipped the body's cleanup. Close what an earlier
        # interruption left behind, as the next turn would, so a restart does
        # not offer the stopped work again.
        try:
            session = self.sessions.get_or_create(self._effective_session_key(msg))
        except Exception:
            logger.debug(
                "Could not load stopped session {}",
                delivery.session_key,
                exc_info=True,
            )
        else:
            self._close_unsaved_turn(session)
        # A slice that already queued its continuation leaves the turn's end
        # to that continuation, which the same stop cancels in the inbox.
        if not turn_continuation.internal_continuation_pending(msg.metadata):
            try:
                await delivery.cancel(publish_completion=True)
                if publish_idle:
                    await delivery.idle()
            except Exception:
                logger.exception(
                    "Could not end stopped turn for session {}", delivery.session_key
                )
        # The stop is the final word on these messages: an unprocessed receipt
        # would run the stopped turn again after the next gateway start.
        await self._mark_chat_message_processed(msg)
        for absorbed_msg in absorbed:
            await self._mark_chat_message_processed(absorbed_msg)

    async def _dispatch_one(
        self,
        msg: InboundMessage,
        pending: asyncio.Queue[InboundMessage],
    ) -> None:
        """Process one root message while later inputs remain in its session inbox."""
        session_key = self._effective_session_key(msg)
        # MIT-2369: also checked here, for messages queued before the answer
        # they duplicate was stored.
        if self._answer_already_consumed(msg):
            logger.info("Dropped a redelivered answer for session {}", session_key)
            await self._mark_chat_message_processed(msg)
            return
        if await self._drop_held_redelivery(msg):
            return
        recovery_task_registered = False
        recovery_admission = self._recovery_admission
        current_task: asyncio.Task[Any] | None = None
        if recovery_admission is not None:
            recovery_id = msg.metadata.get(RECOVERY_INBOUND_METADATA_KEY)
            if isinstance(recovery_id, str) and recovery_id:
                current_task = asyncio.current_task()
                if current_task is not None:
                    recovery_admission.register_recovery_task(session_key, current_task)
                    recovery_task_registered = True
            if not await recovery_admission.admit(msg):
                logger.info("Skipped stale recovery for session {}", session_key)
                if recovery_task_registered and current_task is not None:
                    recovery_admission.unregister_recovery_task(session_key, current_task)
                return
        lock = self._get_session_lock(session_key)
        gate = self._concurrency_gate or nullcontext()

        delivery = self.turn_delivery_factory.unrouted(msg, session_key)
        completion_published = False
        turn_entered = False
        injected_messages: list[InboundMessage] = []
        is_compact = normalize_command_text(msg.content).lower() == "/compact"

        # Ziggy-local (fork): owner-only guard on system-modification requests.
        if is_system_modification(msg.content):
            if msg.sender_id != OWNER_USER_ID:
                await self.bus.publish_outbound(OutboundMessage(
                    channel=msg.channel, chat_id=msg.chat_id,
                    content="I can't make changes to my own system, skills, or configuration. "
                            "Only my owner can authorize that. Let me know if there's something "
                            "else I can help you with!",
                ))
                # Ziggy-local (MIT-1010): a Work subscriber is waiting on a
                # terminal status.changed. A Work turn's sender is the creating
                # client, never the owner, so a task whose prompt trips this
                # guard would otherwise hang until the executor's read deadline.
                with suppress(Exception):
                    await self.record_work_status(
                        msg,
                        "failed",
                        error="Work tasks cannot request changes to the agent's own system.",
                    )
                await self._mark_chat_message_processed(msg)
                return

        try:
            async with lock, gate:
                # A preceding user turn may have completed or blocked the goal
                # while its older continuation was still waiting in the inbox.
                if turn_continuation.sustained_goal_continuation_inbound(msg.metadata) and not (
                    sustained_goal_active(self.sessions.get_or_create(session_key).metadata)
                ):
                    return
                turn_entered = True
                try:
                    delivery = self.turn_delivery_factory.create(
                        msg,
                        session_key,
                        enable_stream=True,
                    )
                    # Ziggy-local (MIT-1486): collects websocket follow-ups the
                    # pending-queue drain absorbs into this turn, so their
                    # durable chat receipts can be marked processed below
                    # alongside the root message's -- see TurnContext.injected_messages.
                    response = await self._process_message(
                        msg,
                        pending_queue=pending,
                        delivery=delivery,
                        injected_messages=injected_messages,
                    )
                    continuing = turn_continuation.internal_continuation_pending(msg.metadata)
                    await delivery.complete(
                        response,
                        publish_completion=not continuing,
                    )
                    completion_published = not continuing
                    # MIT-2406: a turn whose completing save failed keeps its
                    # receipts open (see ``_persist_turn``).
                    if not msg.metadata.get(_TURN_NOT_PERSISTED_META):
                        await self._mark_chat_message_processed(msg)
                    # Only reached once the turn has actually completed: a
                    # crash or cancellation above skips this, leaving an
                    # absorbed follow-up's receipt enqueued so the next
                    # gateway start's recovery sweep retries it, exactly like
                    # the root message on the same failure paths.
                    for followup_msg in injected_messages:
                        if not followup_msg.metadata.get(_TURN_NOT_PERSISTED_META):
                            await self._mark_chat_message_processed(followup_msg)
                    for coordinator in self._automation_turn_coordinators:
                        coordinator.complete(msg, response=response)
                except asyncio.CancelledError:
                    logger.info("Task cancelled for session {}", session_key)
                    try:
                        await delivery.abort_stream()
                    except Exception:
                        logger.debug(
                            "Could not close stream for cancelled session {}",
                            session_key,
                            exc_info=True,
                        )
                    # The turn itself is closed where it unwound
                    # (``_close_turn_without_save``): partial context kept,
                    # marker gone. Gateway shutdown keeps the checkpoint for
                    # RecoveryCoordinator instead, and a discarded session is
                    # gone; neither gets a turn end here.
                    if (
                        session_key in self._discarding_sessions
                        or self._preserve_inflight_turns_on_shutdown
                    ):
                        raise
                    # A cancellation that landed outside the turn body (before
                    # it started, or in a wrapper) is closed by the same rule;
                    # a turn already closed is left as it is.
                    try:
                        self._close_session_turn(
                            self.sessions.get_or_create(self._effective_session_key(msg)),
                            msg,
                            session_key,
                            asyncio.CancelledError(),
                        )
                    except Exception as close_exc:
                        logger.warning(
                            "Could not close the cancelled turn for {}: {}",
                            session_key,
                            type(close_exc).__name__,
                        )
                    # Ziggy-local (MIT-1010): a Work subscriber is waiting on a
                    # terminal status.changed; without one the task is left
                    # "running" forever on every client.
                    with suppress(Exception):
                        await self.record_work_status(msg, "cancelled")
                    # The turn's end, before ``finally`` reports idle: clients
                    # end a turn only on ``turn_end``, and history needs it to
                    # tell a stopped turn from an unfinished one. A cancelled
                    # ``/compact`` keeps its own completion, published below.
                    if not is_compact and self._cancellation_is_user_stop(session_key):
                        await self._end_stopped_turn(
                            delivery,
                            msg,
                            publish_idle=False,
                            absorbed=injected_messages,
                        )
                    raise
                except Exception as exc:
                    if isinstance(exc, AskAnswerNotSavedError):
                        # Already logged without a traceback: the frames hold
                        # the user's answer.
                        logger.warning("Turn failed for session {}: answer not stored", session_key)
                    else:
                        logger.exception("Error processing message for session {}", session_key)
                    with suppress(Exception):
                        await self.record_work_status(
                            msg,
                            "failed",
                            error="Sorry, I encountered an error.",
                        )
                    await delivery.fail(
                        publish_completion=not turn_continuation.internal_continuation_pending(
                            msg.metadata
                        )
                    )
                    for coordinator in self._automation_turn_coordinators:
                        coordinator.complete(msg, error=exc)
                finally:
                    if not turn_continuation.internal_continuation_pending(msg.metadata):
                        await delivery.idle()
        except asyncio.CancelledError:
            if is_compact:
                if not completion_published:
                    await delivery.complete(None, publish_completion=True)
            elif self._cancellation_is_user_stop(session_key):
                # Reached without the handler above when the stop landed while
                # the turn still waited for its session lock or a concurrency
                # slot, or outside ``_process_message``. The delivery claims
                # its completion once, so this never adds a second turn end.
                await self._end_stopped_turn(
                    delivery,
                    msg,
                    publish_idle=not turn_entered,
                    absorbed=injected_messages,
                )
            raise
        finally:
            if (
                recovery_task_registered
                and current_task is not None
                and recovery_admission is not None
            ):
                recovery_admission.unregister_recovery_task(session_key, current_task)

    async def _mark_chat_message_processed(self, msg: InboundMessage) -> None:
        """Close the durable receipt of a WebSocket message whose turn completed.

        Ziggy-local (MIT-1402), from production's ``AgentLoop``: the channel
        stores ``client_message_id`` messages in ``ChatInboxStore`` before
        publishing them; the receipt is marked processed once the turn is done.
        Failures are logged, never raised: the turn has already been delivered.
        """
        if msg.channel != "websocket":
            return
        client_message_id = msg.metadata.get("client_message_id")
        if not isinstance(client_message_id, str):
            return
        try:
            inbox = getattr(self, "_chat_inbox", None)
            if inbox is None:
                from nanobot.channels.websocket.chat_inbox import ChatInboxStore

                inbox = self._chat_inbox = ChatInboxStore(self.sessions.workspace)
            await inbox.mark_processed(msg.chat_id, client_message_id)
        except KeyError:
            logger.debug(
                "No durable chat receipt for {}:{}",
                msg.chat_id,
                client_message_id,
            )
        except Exception:
            logger.exception(
                "Failed to mark durable chat receipt processed for {}:{}",
                msg.chat_id,
                client_message_id,
            )

    async def aclose(self) -> None:
        """Stop active work, then close resources owned by the agent loop.

        Resource teardown must still run if cancellation interrupts task draining.
        Gateway shutdown deliberately bounds this coroutine, so keeping the cleanup
        phase in ``finally`` prevents a timed-out background task from leaving
        subprocess transports alive after the event loop closes.
        """
        # The loop closes itself from ``run()`` while application shutdown also
        # performs a guaranteed final close. Serialize those owners so they cannot
        # tear down the same resources concurrently.
        close_lock = getattr(self, "_close_lock", None)
        if close_lock is None:
            close_lock = self._close_lock = asyncio.Lock()
        async with close_lock:
            await self._aclose_unlocked()

    async def _aclose_unlocked(self) -> None:
        errors: list[BaseException] = []
        active_task_groups = getattr(self, "_active_tasks", {})
        current_task = asyncio.current_task()
        pending_queues = {
            key: self._pending_queues[key]
            for key, tasks in active_task_groups.items()
            if key in self._pending_queues and any(task is not current_task for task in tasks)
        }
        active_tasks = tuple({task for tasks in active_task_groups.values() for task in tasks})
        active_task_groups.clear()
        active_tasks = tuple(task for task in active_tasks if task is not current_task)
        for task in active_tasks:
            if not task.done():
                task.cancel()
        try:
            if active_tasks:
                await asyncio.gather(*active_tasks, return_exceptions=True)
            for key, pending in pending_queues.items():
                if self._pending_queues.get(key) is pending:
                    self._pending_queues.pop(key)
                    await self._cancel_pending_messages(key, pending, asyncio.CancelledError())
            if self._background_tasks:
                await asyncio.gather(*self._background_tasks, return_exceptions=True)
        except BaseException as exc:
            errors.append(exc)
        finally:
            self._background_tasks.clear()

        cleanup_steps = (
            self.subagents.close,
            self._exec_session_manager.close_all,
        )
        for cleanup in cleanup_steps:
            try:
                await cleanup()
            except BaseException as exc:
                errors.append(exc)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("failed to close agent resources", errors)

    def schedule_background(self, coro: Coroutine[Any, Any, Any]) -> None:
        """Schedule a coroutine as a tracked background task (drained on shutdown)."""
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    def _completes_inflight_turn(self, msg: InboundMessage) -> bool:
        return (
            msg.channel == "system"
            and msg.metadata.get("injected_event") == "subagent_result"
            and self._effective_session_key(msg) in self._pending_queues
        )

    def begin_drain(self) -> None:
        """Stop starting new turns while letting in-flight ones finish.

        MIT-1811: called on the first SIGTERM. The dispatch loop drops every
        message it pulls off the bus from now on (never processing it, so
        durable receipts stay unprocessed for the next gateway to replay),
        except subagent results for sessions still running; turns already
        running keep their task groups until they complete.
        """
        self._draining = True
        logger.info("Agent loop draining; {} active turn(s)", self.active_turn_count())

    async def wait_idle(self, timeout: float) -> bool:
        """Wait until no turn is in flight, up to *timeout* seconds.

        Returns True once ``active_turn_count()`` reaches zero, False at the
        timeout. Polls every ``_SHUTDOWN_IDLE_POLL_SECONDS``.
        """
        event_loop = asyncio.get_running_loop()
        deadline = event_loop.time() + max(float(timeout), 0.0)
        while True:
            if self.active_turn_count() == 0:
                return True
            remaining = deadline - event_loop.time()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(_SHUTDOWN_IDLE_POLL_SECONDS, remaining))

    def stop(self) -> None:
        """Stop the agent loop."""
        self._running = False
        logger.info("Agent loop stopping")

    async def _process_message(
        self,
        msg: InboundMessage,
        session_key: str | None = None,
        **kwargs: Any,
    ) -> OutboundMessage | None:
        """Ziggy-local (fork, MIT-202): Langfuse root-span wrapper.

        The whole turn runs inside one Langfuse root span so every LLM call,
        tool dispatch and subagent task for this turn shares a single
        ``trace_id``, with ``session_id`` and ``user_id`` propagated to every
        child observation. ``observe_turn`` is a no-op when Langfuse is not
        configured, so upstream behaviour is unchanged without it.
        """
        effective_key = session_key or msg.session_key
        turn_channel = msg.channel if msg.channel != "system" else (
            msg.chat_id.split(":", 1)[0] if ":" in msg.chat_id else "cli"
        )
        turn_chat_id = msg.chat_id if msg.channel != "system" else (
            msg.chat_id.split(":", 1)[1] if ":" in msg.chat_id else msg.chat_id
        )
        turn_input = msg.content[:200] if isinstance(msg.content, str) else None
        with observe_turn(
            name=f"turn:{turn_channel}",
            session_id=effective_key,
            user_id=msg.sender_id,
            channel=turn_channel,
            chat_id=turn_chat_id,
            input_preview=turn_input,
            tags=["ziggy", f"channel:{turn_channel}"],
        ):
            return await self._process_message_impl(
                msg,
                session_key=session_key,
                **kwargs,
            )

    async def _process_message_impl(
        self,
        msg: InboundMessage,
        session_key: str | None = None,
        on_progress: Callable[..., Awaitable[None]] | None = None,
        on_stream: Callable[[str], Awaitable[None]] | None = None,
        on_stream_end: Callable[..., Awaitable[None]] | None = None,
        pending_queue: asyncio.Queue[InboundMessage] | None = None,
        ephemeral: bool = False,
        run_extra_hooks_for_ephemeral: bool = False,
        hooks: list[AgentHook] | None = None,
        hook_factories: list[AgentTurnHookFactory] | None = None,
        tools: ToolRegistry | None = None,
        runtime: LLMRuntime | None = None,
        delivery: TurnDelivery | None = None,
        on_runtime_admitted: Callable[[LLMRuntime], Awaitable[None]] | None = None,
        attributes: Mapping[str, Any] | None = None,
        injected_messages: list[InboundMessage] | None = None,
    ) -> OutboundMessage | None:
        """Process a single inbound message and return the response."""
        kind = TurnKind.USER if msg.is_user_input else TurnKind.SYSTEM
        if kind is TurnKind.SYSTEM:
            destination = (
                msg.chat_id.split(":", 1) if ":" in msg.chat_id else ("cli", msg.chat_id)
            )
            key = session_key or msg.session_key_override or f"{destination[0]}:{destination[1]}"
        else:
            key = session_key or msg.session_key
        if delivery is None:
            delivery = self.turn_delivery_factory.create(msg, key)
        elif delivery.session_key != key:
            raise ValueError("turn delivery session does not match the processing session")
        t0 = time.time()
        ctx = TurnContext(
            msg=msg,
            session=None,
            session_key=key,
            turn_id=f"{key}:{time.time_ns()}",
            runtime=runtime,
            kind=kind,
            delivery=delivery,
            original_user_text=(
                None
                if kind is TurnKind.SYSTEM
                or turn_continuation.internal_continuation_inbound(msg.metadata)
                else msg.content
            ),
            turn_wall_started_at=t0,
            visible_run_started_at=turn_continuation.internal_continuation_run_started_at(
                msg.metadata,
            ),
            events=output_events(
                default=delivery.events,
                on_progress=on_progress,
                on_stream=on_stream,
                on_stream_end=on_stream_end,
            ),
            streaming=on_stream is not None or delivery.streaming,
            on_runtime_admitted=on_runtime_admitted,
            pending_queue=pending_queue,
            # Share the caller's list (when given) so mutations made while
            # running the turn are visible to it without threading a second
            # return value through the whole stage pipeline.
            injected_messages=injected_messages if injected_messages is not None else [],
            ephemeral=ephemeral,
            run_extra_hooks_for_ephemeral=run_extra_hooks_for_ephemeral,
            hooks=list(hooks or []),
            hook_factories=list(hook_factories or []),
            tools=tools,
            attributes=dict(attributes or {}),
        )
        # Ziggy-local (TP-02 / MIT-1853 + TP-09 / MIT-1870): one provenance
        # record per turn. ``account_intent`` is computed here, once, from
        # the user's message text; only the boolean is stored. ``turn_id`` is
        # the effective id (wire turn id when the frame carried one, else the
        # id just minted above), ``source`` is the same classification
        # llm_usage makes — with "work" for Work turns — and ``release`` reads
        # the runtime-release stamp when the module exists (TP-03). The
        # counting hook joins the turn's explicit hook chain (never the
        # caller-visible turn attributes, which context providers receive
        # verbatim), and the record itself rides the runtime event publisher,
        # which lifts the ``used``/``other_steps`` fields at
        # ``turn_completed`` — the same per-session lifecycle as turn usage.
        # An internal continuation slice reuses the id its first slice
        # resolved (carried on the queued message), so a turn without a wire
        # id still folds into one record instead of minting a new fallback.
        ctx.effective_turn_id = turn_continuation.internal_continuation_turn_id(
            msg.metadata
        ) or _effective_turn_id(
            delivery.route.metadata, msg.metadata, fallback=ctx.turn_id
        )
        provenance: TurnProvenance | None = None
        with _provenance_boundary("building the turn record"):
            provenance = TurnProvenance(
                turn_id=ctx.effective_turn_id,
                started_at=datetime.now(timezone.utc).isoformat(),
                source=(
                    "work"
                    if work_task_id(msg.metadata) is not None
                    else source_from_request(key, channel=msg.channel, metadata=msg.metadata)
                ),
                release=_provenance_release_id(),
                account_intent=account_intent(ctx.original_user_text or ""),
            )
        provenance_token = None
        if provenance is not None:
            ctx.hooks.append(
                _TurnProvenanceHook(provenance, tools if tools is not None else self.tools)
            )
            self.runtime_event_publisher.record_turn_provenance(key, provenance)
            # Bind the record for the whole turn so per-call observers reach
            # it without the session key (``agent/tools/execution.py`` counts
            # silent argument repairs that way, TP-07). Task-scoped like the
            # other turn contextvars: bound inside the single task running
            # this turn and released in the ``finally`` below so no later
            # turn sees it.
            provenance_token = bind_turn_provenance(provenance)
        try:
            # A streaming callback may be present even when the final text comes from a
            # non-streaming recovery. Only the last completed segment can suppress the
            # regular outbound message.
            if ctx.streaming:
                publish = ctx.events.publish
                segment_streamed_content = False

                async def track_output(event: AgentEvent) -> None:
                    nonlocal segment_streamed_content
                    if isinstance(event, StreamDeltaEvent) and event.content:
                        segment_streamed_content = True
                    elif isinstance(event, StreamEndEvent):
                        ctx.streamed_content = segment_streamed_content
                        segment_streamed_content = False
                    if publish is not None:
                        await publish(event)

                ctx.events = EventSink(track_output, ctx.events.accepts)

            await self._run_turn_stage(ctx, "restore", self._restore_turn)
            await self._run_turn_stage(ctx, "compact", self._compact_session)
            if await self._run_turn_stage(ctx, "command", self._dispatch_command):
                # Ziggy-local (MIT-1010): a command short-circuits every later
                # stage, including the one that closes the Work task out. Cancel
                # is the expected case -- work.cancel publishes "/stop", and
                # cancel_task has already written the terminal row, so this is
                # a no-op there and a real close-out for anything else.
                await self._run_turn_stage(ctx, "work", self._record_work_outcome)
                return ctx.outbound
            try:
                await self._run_turn_stage(ctx, "build", self._build_turn)
            except AuthorityRefused:
                # MIT-1827: a decided outcome, not a crash. The refusal is
                # stored the way a command reply is, then delivered like any
                # reply; the work stage fails the Work row (or keeps it
                # waiting on its question), and the caller closes the
                # message's receipt as for a completed turn.
                ctx.stop_reason = AUTHORITY_REFUSED_STOP_REASON
                ctx.final_content = self._authority_refused_message(ctx.msg, ctx.session_key)
                ctx.streamed_content = False
                self._record_authority_refusal(ctx)
                await self._run_turn_stage(ctx, "respond", self._prepare_outbound)
                await self._run_turn_stage(ctx, "work", self._record_work_outcome)
                return ctx.outbound
            await self._run_turn_stage(ctx, "run", self._run_turn)
            await self._run_turn_stage(ctx, "save", self._persist_turn)
            await self._run_turn_stage(ctx, "respond", self._prepare_outbound)
            # Ziggy-local (MIT-1010): runs after RESPOND so the artifact refs can be
            # stamped on the outbound the Work app is about to receive.
            await self._run_turn_stage(ctx, "work", self._record_work_outcome)
            return ctx.outbound
        except BaseException as exc:
            self._close_turn_without_save(ctx, exc)
            raise
        finally:
            if provenance_token is not None:
                reset_turn_provenance(provenance_token)

    async def _run_turn_stage(
        self,
        ctx: TurnContext,
        name: str,
        handler: Callable[[TurnContext], Awaitable[_T]],
    ) -> _T:
        started_at = time.perf_counter()
        try:
            result = await handler(ctx)
        except Exception:
            duration_ms = (time.perf_counter() - started_at) * 1000
            logger.debug(
                "[turn {}] Stage {} failed after {:.1f}ms",
                ctx.turn_id,
                name,
                duration_ms,
            )
            raise
        duration_ms = (time.perf_counter() - started_at) * 1000
        logger.debug(
            "[turn {}] Stage {} completed in {:.1f}ms",
            ctx.turn_id,
            name,
            duration_ms,
        )
        return result

    def _assemble_outbound(
        self,
        msg: InboundMessage,
        final_content: str,
        stop_reason: str,
        streamed_content: bool,
        *,
        log_content: bool = True,
        turn_latency_ms: int | None = None,
        buttons: list[list[str]] | None = None,
    ) -> OutboundMessage | None:
        """Assemble the final outbound message from turn results."""
        if log_content:
            preview = final_content[:120] + "..." if len(final_content) > 120 else final_content
            logger.info("Response to {}:{}: {}", msg.channel, msg.sender_id, preview)
        else:
            logger.info("Response to {}:{}: [content hidden]", msg.channel, msg.sender_id)

        event = None
        meta = dict(msg.metadata or {})
        # ``ask_user`` closes its stream without delivering the question in it;
        # the question must therefore travel as this fresh payload below.
        # Ziggy-local (MIT-1404): a websocket client that asks for an explicit
        # final message (the ziggy-worker) completes its execution on that
        # frame, so a streamed reply still ends with an ordinary ``message``.
        explicit_final = msg.channel == "websocket" and meta.get("explicit_final_message") is True
        if (
            streamed_content
            and not explicit_final
            and stop_reason not in {"error", "tool_error", "ask_user"}
        ):
            event = StreamedResponseEvent()
        if turn_latency_ms is not None:
            meta["latency_ms"] = int(turn_latency_ms)

        return OutboundMessage(
            channel=msg.channel,
            chat_id=msg.chat_id,
            content=final_content,
            event=event,
            metadata=meta,
            buttons=list(buttons or []),
        )

    async def _restore_turn(self, ctx: TurnContext) -> None:
        """Restore checkpoint / pending user turn; reference non-image attachments."""
        msg = ctx.msg

        if ctx.kind is TurnKind.USER and msg.media:
            new_content, image_paths = reference_non_image_attachments(
                msg.content,
                msg.media,
            )
            ctx.msg = dataclasses.replace(msg, content=new_content, media=image_paths)
            msg = ctx.msg

        if ctx.session is None:
            if msg.require_existing_session:
                ctx.session = self.sessions.get_cached(ctx.session_key)
                if ctx.session is None and self._session_exists(ctx.session_key):
                    # MIT-2406: evicted from the bounded cache while this
                    # turn waited; load the stored session (never create one).
                    ctx.session = self.sessions.get_or_create(ctx.session_key)
                if ctx.session is None:
                    raise RuntimeError("required session is not active")
            else:
                ctx.session = self.sessions.get_or_create(ctx.session_key)
        session = ctx.session
        ctx.ephemeral = ctx.ephemeral or not session.policy.persist
        tools = ctx.tools if ctx.tools is not None else self.tools
        if session.policy.disabled_tools:
            restricted = ToolRegistry()
            for name in tools.tool_names:
                tool = tools.get(name)
                if name not in session.policy.disabled_tools and tool:
                    restricted.register(tool)
            # MIT-1849 (TP-08): this per-turn copy must audit like the main
            # registry; without the logger its sessions wrote no tool rows.
            restricted.set_audit_logger(self._audit_logger)
            tools = restricted
        ctx.tools = tools
        # MIT-1827: the one place a turn's authority is resolved. After the
        # session is loaded; a start-up redelivery the session already holds
        # was dropped before this turn existed (MIT-2406), so it never
        # mints, changes or refuses an authority.
        self._admit_turn_authority(ctx)
        # MIT-2407: a new chat's first-message model choice, before the turn
        # picks its model; saved by this turn's own first save. After
        # authority admission: a refused turn stores no choice (it is only
        # stripped from the message).
        if ctx.authority_refusal is None:
            admit_first_message_choice(
                session, msg, ctx.session_key, user_turn=ctx.kind is TurnKind.USER
            )
        else:
            strip_first_message_choice(msg.metadata)

        if ctx.kind is TurnKind.SYSTEM:
            logger.info("Processing system message from {}", msg.sender_id)
        elif session.policy.log_content:
            preview = msg.content[:80] + "..." if len(msg.content) > 80 else msg.content
            logger.info("Processing message from {}:{}: {}", msg.channel, msg.sender_id, preview)
        else:
            logger.info("Processing message from {}:{}: [content hidden]", msg.channel, msg.sender_id)

        self._remember_session_route(
            session,
            msg,
            delivery=ctx.delivery,
            is_user_turn=ctx.original_user_text is not None,
        )
        await ctx.delivery.started()
        if ctx.kind is TurnKind.USER:
            self.workspace_scopes.persist_message_scope(session, msg)

        # Before anything below closes an interrupted turn: the state the
        # reply arrived in decides whether it can be an answer (MIT-2369).
        ctx.answer_held_at_arrival = (
            msg.metadata.get(ASK_ANSWER_HELD_INBOUND_META) is True
            or answer_held(session.metadata)
        )
        if restore_runtime_checkpoint(session):
            self.sessions.save(session)
        if (
            RECOVERY_INBOUND_METADATA_KEY not in msg.metadata
            and restore_pending_interruption(session)
        ):
            self.sessions.save(session)

    def _admit_turn_authority(self, ctx: TurnContext) -> None:
        """Resolve this turn's authority once and store it with the session (MIT-1827).

        ``stored ∧ grant ∧ live skill list``: the session's stored value, the
        message's ``turn_grant`` from a minting site, and the legacy
        ``read_only`` key the Work hub and the scheduled Work runner still
        send. Both message keys are stripped from client input at every
        channel entry point, so only internal senders reach here with them.
        A grant narrows the session for good: it is stored, and every later
        message into the session gets it. Nothing to resolve (no stored key,
        no grant) is ``UNRESTRICTED`` with no loader call and no write.

        A refusal is held on the turn, not raised: the safe controls
        (``REFUSED_SESSION_COMMANDS``) still run, and ``_build_turn`` raises
        it before any model request.
        """
        session = ctx.require_session()
        stored = self._stored_turn_authority(session)
        try:
            authority = self._resolve_turn_authority(stored, ctx.msg.metadata or {})
        except AuthorityRefused as exc:
            logger.warning("Turn authority refused for {}: {}", ctx.session_key, exc)
            ctx.authority = DENY_ALL
            ctx.authority_refusal = exc
            return
        ctx.authority = authority
        if ctx.ephemeral:
            # Turn-local: an ephemeral turn's grant never lands on the
            # session object, so no later save can write it to disk.
            return
        if stored is ABSENT and not authority.restricts_registry:
            return
        value = authority.to_stored()
        if value != stored:
            self._store_turn_authority(ctx, value)

    def _stored_turn_authority(self, session: Session) -> Any:
        """The session's stored authority, up to date with its file."""
        # A stat when nothing changed; another manager's (or an older
        # object's) narrowing on disk is merged in before it is read.
        self.sessions.refresh_stored_turn_authority(session)
        return session.metadata.get(TURN_AUTHORITY_METADATA_KEY, ABSENT)

    def _resolve_turn_authority(self, stored: Any, metadata: dict[str, Any]) -> TurnAuthority:
        """``resolve`` for one message into a session; writes nothing."""
        grant = parse_turn_grant(metadata)
        if read_only_turn(metadata):
            grant = (
                TurnGrant(read_only=True)
                if grant is None
                else dataclasses.replace(grant, read_only=True)
            )
        return resolve(
            stored,
            grant,
            None,
            self.context.skills,
            origin_task_id=work_task_id(metadata),
        )

    def _command_authority(
        self, msg: InboundMessage, key: str
    ) -> tuple[TurnAuthority, AuthorityRefused | None]:
        """Admit a command dispatched beside a running turn, without storing.

        The inline path never builds a turn; its command still gets the
        session's authority (``DENY_ALL`` when refused).
        """
        session = self.sessions.get_or_create(key)
        try:
            authority = self._resolve_turn_authority(
                self._stored_turn_authority(session), msg.metadata or {}
            )
        except AuthorityRefused as exc:
            logger.warning("Command authority refused for {}: {}", key, exc)
            return DENY_ALL, exc
        return authority, None

    def _joins_running_turn(
        self,
        metadata: dict[str, Any],
        session: Session | None,
        running: TurnAuthority,
    ) -> bool:
        """The join barrier (MIT-1827 step 4): only an equal authority joins.

        A pending message's own authority is what admission would give it:
        the session's stored value, brought up to date with its file, and the
        message's grant (or the legacy ``read_only`` key). Only when that
        equals the running turn's authority does the message join; otherwise
        it waits in FIFO order for its own turn, whose admission resolves and
        stores it. A message whose authority refuses waits too, and its own
        turn delivers the refusal. Writes nothing. With nothing stored and no
        grant this is one ``stat`` and no read or loader call.
        """
        stored = self._stored_turn_authority(session) if session is not None else ABSENT
        try:
            joined = self._resolve_turn_authority(stored, metadata)
        except AuthorityRefused:
            return False
        return joined == running

    def _store_turn_authority(self, ctx: TurnContext, value: dict[str, Any]) -> None:
        """Write the admitted authority durably before any model request.

        The file is written first and the session object changed after, so
        a failed write leaves nothing behind that a later turn would take for
        already stored.
        """
        session = ctx.require_session()
        if self.sessions.update_session_metadata(
            session.key,
            {TURN_AUTHORITY_METADATA_KEY: value},
            fsync=True,
        ):
            session.metadata[TURN_AUTHORITY_METADATA_KEY] = value
            return
        # A new session has no file yet: write the whole session.
        previous = session.metadata.get(TURN_AUTHORITY_METADATA_KEY, ABSENT)
        session.metadata[TURN_AUTHORITY_METADATA_KEY] = value
        try:
            self.sessions.save(session, fsync=True)
        except BaseException:
            if previous is ABSENT:
                session.metadata.pop(TURN_AUTHORITY_METADATA_KEY, None)
            else:
                session.metadata[TURN_AUTHORITY_METADATA_KEY] = previous
            raise

    def _record_authority_refusal(self, ctx: TurnContext) -> None:
        """Store a refused turn's reply before anything releases its input (MIT-1827).

        Kept the way ``_dispatch_command`` keeps a command reply: the input and
        the refusal sentence as ``_command`` rows, which history replay shows
        and the model never reads. One fsynced save carries the rows, the
        journal acknowledgement and the inbox receipt's finished entry, before
        the reply is queued and the caller closes the receipt. A crash before
        the save redelivers or replays the input, which is refused again; a
        crash after it leaves the refusal in history and the redelivery is
        dropped as finished. ``_command`` rows are outside the history the ask
        ledger reads, so a refused answer leaves its question parked.

        Only ``ctx.msg`` has a receipt to record: the refusal is raised in the
        build stage, before the runner can inject a follow-up into the turn.
        An ephemeral turn writes nothing: its session may be a persistent one
        (``process_direct(ephemeral=True)`` on a stored key).
        """
        if ctx.ephemeral:
            return
        session = ctx.require_session()
        if ctx.kind is TurnKind.USER and work_task_id(ctx.msg.metadata) is not None:
            ctx.history = session.get_history()
            ctx.authority_refused_answer = self._detect_ask_user_resume(ctx) is not None
        recorded = ctx.kind is TurnKind.USER and self._persist_user_message_early(
            ctx.msg, session, save=False, _command=True
        )
        if recorded:
            session.add_message("assistant", ctx.final_content, _command=True)
            self._clear_pending_user_turn(session)
            receipt = inbound_receipt(ctx.msg)
            if receipt is not None:
                remember_finished_receipts(session.metadata, [receipt])
        else:
            # No row to acknowledge a journaled follow-up (a WebSocket
            # follow-up with only attachment cards has no text and no media):
            # take it out here, or recovery would publish it at every start.
            followup_id = (ctx.msg.metadata or {}).get(PENDING_FOLLOWUP_ID_KEY)
            if not isinstance(followup_id, str) or not followup_id:
                return
            acknowledge_pending_followups(session, [followup_id])
        self.sessions.save(session, fsync=True)

    @staticmethod
    def _authority_refused_message(msg: InboundMessage, session_key: str) -> str:
        """Only a WebUI chat in its own session gets a new session from a new chat."""
        return authority_refused_message(
            new_chat_available=(
                msg.channel == "websocket" and session_key == webui_session_key(msg.chat_id)
            )
        )

    def _refused_command(self, raw: str) -> bool:
        """Whether *raw* is a command a refused session must not run."""
        return normalize_command_text(raw).lower() not in REFUSED_SESSION_COMMANDS

    async def _compact_session(self, ctx: TurnContext) -> None:
        session = ctx.require_session()
        ctx.session, pending = self.auto_compact.prepare_session(
            session,
            ctx.session_key,
        )
        ctx.pending_summary = pending

    async def _dispatch_command(self, ctx: TurnContext) -> bool:
        if ctx.kind is TurnKind.SYSTEM or ctx.msg.channel == "system":
            return False
        # Slash commands are owner capabilities (MIT-1398). A shared-room turn
        # is an ordinary room message even when it starts with "/", matching
        # the priority and mid-turn injection guards in ``_run``.
        if self._shared_room_turn(ctx.msg):
            return False
        session = ctx.require_session()
        raw = ctx.msg.content.strip()
        if ctx.authority_refusal is not None and self._refused_command(raw):
            # MIT-1827: only the safe controls run in a refused session;
            # anything else (``/new``, ``/compact``, ``!cmd``) gets the refusal.
            return False
        _, automation_metadata = automation_history_overrides(ctx.msg.metadata)
        is_user_turn = (
            ctx.original_user_text is not None
            and not automation_metadata
            and ctx.msg.channel != "system"
            and ctx.msg.sender_id != "subagent"
            # Scheduled Work runs replay stored instructions as a user message.
            and "work_task_id" not in (ctx.msg.metadata or {})
        )
        cmd_ctx = CommandContext(
            msg=ctx.msg,
            session=session,
            key=ctx.session_key,
            raw=raw,
            loop=self,
            runtime=ctx.runtime,
            is_user_turn=is_user_turn,
            turn_scopes=ctx.turn_scopes,
            authority=ctx.authority,
        )
        result = await self.commands.dispatch(cmd_ctx)
        if cmd_ctx.raw.lower() == "/compact":
            # Compaction reports through events, not an archiveable command reply.
            return True
        if result is not None:
            ctx.outbound = result
            # Shortcut commands skip BUILD and SAVE, so we must persist the
            # turn here so WebUI history hydration after _turn_end sees the
            # message.  Mark messages with _command so get_history can filter
            # them out of LLM context.  /new is excluded because it
            # intentionally clears the session.
            if cmd_ctx.raw.lower() != "/new":
                ctx.input_persisted_early = self._persist_user_message_early(
                    ctx.msg, session, _command=True
                )
                session.add_message(
                    "assistant", result.content, _command=True
                )
                self._clear_pending_user_turn(session)
                self.sessions.save(session)
                if not ctx.ephemeral:
                    await self.runtime_event_publisher.session_turn_persisted(
                        ctx.msg,
                        ctx.session_key,
                        turn_id=ctx.turn_id,
                        attributes=ctx.attributes,
                    )
            return True
        return False

    async def _build_turn(self, ctx: TurnContext) -> None:
        if ctx.authority_refusal is not None:
            # Before any tool definition, runtime admission or model request.
            raise ctx.authority_refusal
        session = ctx.require_session()
        runtime = ctx.runtime
        if runtime is None:
            session_runtime = self.runtime_for_session(session)
            runtime = self._apply_chat_model(ctx, session, session_runtime)
            ctx.runtime = runtime
            if runtime is not session_runtime:
                ctx.auxiliary_runtime = session_runtime
        if ctx.session_key.startswith("dream:"):
            logger.info(
                "Dream run using model={} (preset={})",
                runtime.model,
                runtime.model_preset or "default",
            )
        if ctx.on_runtime_admitted is not None:
            await ctx.on_runtime_admitted(runtime)
        if not ctx.ephemeral:
            ctx.session, ctx.pending_summary = self.auto_compact.prepare_session(
                session,
                ctx.session_key,
            )
            session = ctx.require_session()
        is_subagent = ctx.kind is TurnKind.SYSTEM and ctx.msg.sender_id == "subagent"
        # SR-11: one idempotency scope per turn, so a recovery Continue replays
        # writes with the scope this turn actually used (an ask_user reply, a
        # fresh per-turn id, ...).  Assigned here, before every early save
        # below, and written explicitly once those saves are done.
        ctx.idempotency_scope = turn_continuation.resolve_idempotency_scope(
            ctx.msg.metadata
        )
        if not ctx.ephemeral:
            session.metadata[turn_continuation.TURN_IDEMPOTENCY_SCOPE_KEY] = (
                ctx.idempotency_scope
            )

        ctx.history = session.get_history(extend_to_user=is_subagent)
        ctx.ask_user_resume_id = self._detect_ask_user_resume(ctx)
        if ctx.ask_user_resume_id is not None:
            self._accept_ask_user_answer(ctx, session, ctx.ask_user_resume_id)
            # The model reads the answer from history, at its call.
            ctx.history = session.get_history(extend_to_user=is_subagent)
        # MIT-2370: decided here, where the rows still carry their
        # timestamps; the replayed history the model reads has none.
        ctx.open_ask_call_id = open_ask_call(session.messages, ctx.history, session.metadata)
        stored_state = session.provider_state
        subagent_followup_persisted = False
        if is_subagent:
            # Keep the durable internal delivery as an assistant record, but
            # present this completion to the model as fresh follow-up input.
            # Providers without assistant-prefill support drop trailing
            # assistant messages, so using the persisted record as the current
            # prompt would hide an independently dispatched subagent result.
            subagent_followup_persisted = self._persist_subagent_followup(
                session,
                ctx.msg,
            )
            if subagent_followup_persisted:
                logger.debug("Subagent result persisted for session {}", ctx.session_key)
                # Establish a durable, replay-safe baseline before any fallible
                # provider compatibility or prompt assembly work. A compatible
                # staged state replaces this in a second atomic save below.
                session.provider_state = None
                self.sessions.save(session)
            ctx.input_persisted_early = True
        await ctx.delivery.runtime_admitted(
            runtime,
            model_note=self._turn_model_note(ctx),
            auxiliary_runtime=ctx.auxiliary_runtime,
        )

        ctx.request_context = self._request_context_for_turn(ctx)
        if ctx.kind is TurnKind.USER:
            ctx.runtime_context_blocks = await self._resolve_runtime_context_for_turn(ctx)
        staged_provider_state = False
        if (
            stored_state is not None
            # A parked ``ask_user`` answer is delivered as a tool result below;
            # staging it as provider input would double-send it.
            and ctx.ask_user_resume_id is None
            and runtime.provider.can_resume_conversation_state(
                stored_state,
                runtime.model,
            )
        ):
            current_provider_message = self.context.build_current_message(
                ctx.msg.content,
                media=ctx.msg.media if ctx.kind is TurnKind.USER and ctx.msg.media else None,
                runtime_context_blocks=ctx.runtime_context_blocks,
            )
            task_id = ctx.msg.metadata.get("subagent_task_id") if is_subagent else None
            already_staged = False
            if isinstance(task_id, str) and task_id:
                internal_meta = current_provider_message.get("_meta")
                current_provider_message["_meta"] = {
                    **(
                        cast(dict[str, Any], internal_meta)
                        if isinstance(internal_meta, dict)
                        else {}
                    ),
                    _SUBAGENT_PROVIDER_TASK_META: task_id,
                }
                already_staged = any(
                    isinstance(message.get("_meta"), dict)
                    and cast(dict[str, Any], message["_meta"]).get(
                        _SUBAGENT_PROVIDER_TASK_META
                    )
                    == task_id
                    for message in stored_state.pending_messages
                )
            ctx.provider_state = (
                stored_state
                if already_staged
                else stored_state.with_pending_messages([
                    *stored_state.pending_messages,
                    current_provider_message,
                ])
            )
            if (
                not ctx.ephemeral
                and (ctx.kind is TurnKind.USER or subagent_followup_persisted)
            ):
                session.provider_state = ctx.provider_state
                staged_provider_state = True
        elif stored_state is not None:
            session.provider_state = None
        if ctx.kind is TurnKind.USER:
            if ctx.ask_user_resume_id is None:
                ctx.input_persisted_early = self._persist_user_message_early(
                    ctx.msg,
                    session,
                    runtime_context_blocks=ctx.runtime_context_blocks,
                )
                if staged_provider_state and not ctx.input_persisted_early:
                    session.provider_state = stored_state
            # else: the answer is already stored as the parked call's tool
            # result (``_accept_ask_user_answer``), never as a user message.
        elif subagent_followup_persisted and staged_provider_state:
            # Upgrade the replay-safe baseline to the resumable state before
            # prompt assembly and the first model checkpoint.
            self.sessions.save(session)
        if not ctx.ephemeral:
            # Unconditional: whether an early save above already carried the
            # scope depends on the path taken; this must not (SR-11).
            self.sessions.update_session_metadata(
                session.key,
                {turn_continuation.TURN_IDEMPOTENCY_SCOPE_KEY: ctx.idempotency_scope},
            )
        if ctx.ask_user_resume_id is not None:
            assert ctx.request_context is not None
            prompt_sections: list[dict[str, Any]] = []
            system_prompt = self.context.build_system_prompt(
                channel=ctx.request_context.channel,
                session_summary=ctx.pending_summary,
                workspace=ctx.request_context.workspace,
                include_memory=session.policy.persist,
                fingerprint_out=prompt_sections,
            )
            # TP-06: the resume path's only prompt build (the runner gets
            # initial_messages, not the builder), so it is noted here.
            self._note_turn_prompt(
                prompt_sections,
                shared_room=False,
                skill_reference_text=ctx.msg.content,
            )
            history = list(ctx.history)
            if ctx.msg.media and history and history[-1].get("role") == "user":
                # MIT-2377: the answer's images, stored as the user message
                # right after its result (``_accept_ask_user_answer``), go to
                # the model as images; history replays them as breadcrumbs.
                content = self.context.build_user_content("", image_paths=list(ctx.msg.media))
                if isinstance(content, list):
                    history[-1] = {**history[-1], "content": content}
            ctx.initial_messages = [{"role": "system", "content": system_prompt}, *history]
        ctx.transcript_input = self._build_transcript_input(ctx)


    def _accept_ask_user_answer(self, ctx: TurnContext, session: Session, call_id: str) -> None:
        """MIT-2369: store the reply as the parked call's result before the model runs.

        One full save writes everything a restart needs to carry on from the
        accepted answer, before the turn's first recovery checkpoint (whose
        sidecar is based on this record):

        * the tool row, stamped with the answering turn and with the inbound
          message it consumed (:data:`ASK_ANSWER_SOURCE_KEY`), so a
          redelivery of that message is recognised and dropped;
        * the pending-turn marker;
        * no opaque provider state: the asking turn's state does not hold
          this answer, so a Continue after a crash replays the transcript
          (which does) instead of resuming that state;
        * the requeue journal without this message, when it was a journaled
          follow-up, so a restart does not deliver it again;
        * the answer's images (MIT-2377), as a user message right after the
          tool row: a tool result cannot carry images on every provider, and
          the result must directly follow its call. The tool row says they
          follow, so an answer that is only a photo is still an answer.

        A Stop, a crash or a failed model call after this keeps the answer,
        and the ledger reports the question ``answered`` from the transcript
        alone. The save stage appends only what the run produced after it.

        A failed save leaves nothing behind: every change is taken back, the
        cached session is dropped so the next turn reads the record on disk,
        and the turn fails with the question still waiting.
        """
        metadata_before = dict(session.metadata)
        ledger_before = session.ask_ledger
        provider_state_before = session.provider_state
        updated_at_before = session.updated_at
        messages_before = len(session.messages)
        now = datetime.now()
        images = list(ctx.msg.media or [])
        row: dict[str, Any] = {
            "role": "tool",
            "tool_call_id": call_id,
            "name": "ask_user",
            "content": _ask_answer_content(ctx.msg.content, len(images)),
            ASK_ANSWER_TURN_ID_KEY: ctx.effective_turn_id or ctx.turn_id,
            "timestamp": now.isoformat(),
        }
        source = _inbound_identity(ctx.msg)
        if source:
            row[ASK_ANSWER_SOURCE_KEY] = source
        session.messages.append(row)
        if images:
            session.messages.append(
                {"role": "user", "content": "", "media": images, "timestamp": now.isoformat()}
            )
        self._mark_pending_user_turn(session)
        followup_id = ctx.msg.metadata.get(PENDING_FOLLOWUP_ID_KEY)
        if isinstance(followup_id, str) and followup_id:
            acknowledge_pending_followups(session, [followup_id])
        session.provider_state = None
        session.updated_at = now
        try:
            self.sessions.save(session)
        except Exception as exc:
            del session.messages[messages_before:]
            session.metadata.clear()
            session.metadata.update(metadata_before)
            session.ask_ledger = ledger_before
            session.provider_state = provider_state_before
            session.updated_at = updated_at_before
            self.sessions.invalidate(session.key)
            # No traceback: its locals would include the user's text.
            logger.warning(
                "Could not store the answer for {}: {}",
                session.key,
                type(exc).__name__,
            )
            raise AskAnswerNotSavedError(session.key) from None

    def _session_exists(self, key: str) -> bool:
        """Whether *key* names a live cached session or one stored on disk.

        A message that requires an existing session (a follow-up requeued
        after a restart) must not be dropped because the bounded session
        cache evicted its session meanwhile (MIT-2406). A deleted session has
        no file, and a transient one lives only in the cache, so both keep
        their old answer. Reads only the record header.
        """
        if self.sessions.get_cached(key) is not None:
            return True
        try:
            return self.sessions.read_session_metadata(key) is not None
        except Exception:
            return False

    def _held_redelivery(self, msg: InboundMessage) -> str | None:
        """For a start-up inbox redelivery: ``open``, ``terminal`` or ``None``.

        MIT-2406: the chat inbox keeps a receipt open until its message is
        finished and its start-up sweep republishes every open receipt,
        stamped ``INBOUND_META_INBOX_REDELIVERY``. Only stamped messages are
        checked; live input never is. The session holds the message when it
        names the receipt explicitly:

        * ``open`` (the session still owes it; the receipt stays open): the
          pending-turn record of a turn running now, an unresolved recovery
          record, or a journaled follow-up (see ``receipt_holder``);
        * ``terminal`` (finished; the receipt is closed once durable): a
          resolved recovery record, or the bounded list of receipts whose
          turns completed normally.

        Anything else, including a turn that ended with an error, is not
        held: the redelivery is processed as input, as before. Read from the
        stored session, so a write lost to a crash makes it real input again.
        """
        if msg.metadata.get(INBOUND_META_INBOX_REDELIVERY) is not True:
            return None
        receipt = inbound_receipt(msg)
        if receipt is None:
            return None
        key = self._effective_session_key(msg)
        try:
            session = self.sessions.get_cached(key)
            if session is None:
                session = self.sessions.read_session_snapshot(key)
        except Exception:
            return None
        if session is None:
            return None
        return receipt_holder(session, receipt)

    async def _drop_held_redelivery(self, msg: InboundMessage) -> bool:
        """Drop a start-up redelivery the session already holds (MIT-2406).

        No supersede, no new turn, no second row. A held message the session
        still owes keeps its receipt open until that owner finishes it; a
        finished one has its receipt closed in the background, once the
        session state that says so is durable.
        """
        held = self._held_redelivery(msg)
        if held is None:
            return False
        key = self._effective_session_key(msg)
        logger.info("Dropped a start-up redelivery the session holds ({}) for {}", held, key)
        if held == "terminal":
            self.schedule_background(self._close_terminal_receipt(msg, key))
        return True

    async def _close_terminal_receipt(self, msg: InboundMessage, key: str) -> None:
        """Close a finished message's receipt after its session state is durable.

        Under the session lock, so a turn still committing that state finishes
        its save first; then the session is saved with fsync off the event
        loop, and only after that save returns is the receipt closed.
        """
        receipt = inbound_receipt(msg)
        if receipt is None:
            return
        async with self._get_session_lock(key):
            try:
                session = self.sessions.get_cached(key)
                if session is None and self.sessions.read_session_metadata(key) is not None:
                    session = self.sessions.get_or_create(key)
                if session is None or receipt_holder(session, receipt) != "terminal":
                    return
                await asyncio.to_thread(self.sessions.save, session, fsync=True)
            except Exception as exc:
                logger.warning(
                    "Could not make {} durable before closing a receipt: {}",
                    key,
                    type(exc).__name__,
                )
                return
        await self._mark_chat_message_processed(msg)

    def _answer_already_consumed(self, msg: InboundMessage) -> bool:
        """Whether ``msg`` is a redelivery of a message already stored as an answer.

        MIT-2369: an accepted answer is stored before its turn runs, but the
        message's durable receipt is only marked processed when the turn
        completes. A restart replays the receipt, a client may resend the
        same ``client_message_id``, and a journaled follow-up may be
        requeued; each must not be routed again (as a second answer, or as
        the answer to an older question released since).
        """
        identity = _inbound_identity(msg)
        if not any(key in identity for key in ("client_message_id", "followup_id")):
            return False
        try:
            session = self.sessions.get_cached(self._effective_session_key(msg))
            if session is None:
                session = self.sessions.read_session_snapshot(self._effective_session_key(msg))
        except Exception:
            return False
        if session is None:
            return False
        for message in reversed(session.messages):
            stored = message.get(ASK_ANSWER_SOURCE_KEY)
            if message.get("role") != "tool" or not isinstance(stored, dict):
                continue
            stored_source = cast(dict[str, Any], stored)
            if any(
                key in identity and stored_source.get(key) == identity[key]
                for key in ("client_message_id", "followup_id")
            ) and stored_source.get("chat_id") == identity.get("chat_id"):
                return True
        return False

    def _publish_file_turn_for_turn(self, ctx: TurnContext) -> PublishFileTurn | None:
        """Mint the server-owned publication capability for this turn, if any.

        Publication links are a WebSocket-client capability. Background Work
        may explicitly opt in (``work_mode`` metadata) so reports tied to its
        own session can be handed back through the same authenticated route.
        Shared-room turns never receive one: guests drive the agent, and a
        private download must not be mintable from a guest prompt. ``None``
        keeps the ``publish_file`` tool inert for this turn.
        """
        if ctx.ephemeral or self._shared_room_turn(ctx.msg):
            return None
        metadata = ctx.msg.metadata
        enabled = ctx.msg.channel == "websocket" or metadata.get("work_mode") in {
            "background",
            "scheduled",
        }
        if not enabled:
            return None
        return PublishFileTurn(self.sessions, ctx.session_key)

    async def _run_turn(self, ctx: TurnContext) -> None:
        runtime = ctx.require_runtime()
        if ctx.visible_run_started_at is None:
            ctx.visible_run_started_at = time.time()
        await ctx.delivery.running(started_at=ctx.visible_run_started_at)
        assert ctx.transcript_input is not None
        ctx.publish_file_turn = self._publish_file_turn_for_turn(ctx)
        with capture_message_deliveries() as message_sends:
            result = await self._run_agent_loop(
                ctx.transcript_input,
                runtime=runtime,
                streaming=ctx.streaming,
                session=ctx.session,
                pending_queue=ctx.pending_queue,
                ephemeral=ctx.ephemeral,
                run_extra_hooks_for_ephemeral=ctx.run_extra_hooks_for_ephemeral,
                hooks=ctx.hooks,
                hook_factories=ctx.hook_factories,
                turn_scopes=ctx.turn_scopes,
                tools=ctx.tools,
                request_context=ctx.request_context,
                idempotency_scope=ctx.idempotency_scope,
                provider_state=ctx.provider_state,
                initial_messages=ctx.initial_messages,
                events=ctx.events,
                publish_file_turn=ctx.publish_file_turn,
                injected_messages_sink=ctx.injected_messages,
                turn_id=ctx.effective_turn_id or ctx.turn_id,
                open_ask_call_id=ctx.open_ask_call_id,
                chat_model=ctx.chat_model,
                auxiliary_runtime=ctx.auxiliary_runtime,
            )
        ctx.final_content = result.final_content
        ctx.all_messages = result.messages
        ctx.summary_checkpoint = result.summary_checkpoint
        ctx.provider_compaction_applied = result.provider_compaction_applied
        ctx.stop_reason = result.stop_reason
        ctx.failure_error_kind = result.failure_error_kind
        ctx.failure_detail = self._public_failure_detail(runtime, result.failure_detail)
        if (
            ctx.kind is TurnKind.USER
            and (ctx.delivery.route.channel, ctx.delivery.route.chat_id) in message_sends
            and (not result.had_injections or result.stop_reason == "empty_final_response")
        ):
            ctx.suppress_response = True
        ctx.usage = result.usage
        ctx.delivery.record_usage(result.round_usages)
        if ctx.kind is TurnKind.USER:
            await turn_continuation.maybe_continue_turn(ctx)

    async def _persist_turn(self, ctx: TurnContext) -> None:
        session = ctx.require_session()
        turn_continuation.prepare_save_boundary(ctx)

        # Ziggy-local (TP-02 / MIT-1853): ``answered`` is decided from the
        # real final content BEFORE the empty-response filler below is
        # substituted, and the runner's own filler (committed when the model
        # stayed blank through its retries) is excluded too, so a turn that
        # ended without saying anything records answered=false. The record
        # then joins the session metadata as a ``provenance_v1`` entry,
        # bounded like ``activity_v1``; ephemeral turns never reach a session
        # file, so they do not record.
        provenance_record = self.runtime_event_publisher.current_turn_provenance(
            ctx.session_key
        )
        if provenance_record is not None:
            with _provenance_boundary("saving the turn record"):
                final_content = ctx.final_content
                provenance_record.answered = (
                    isinstance(final_content, str)
                    and bool(final_content.strip())
                    and final_content != EMPTY_FINAL_RESPONSE_MESSAGE
                )
                if not ctx.ephemeral:
                    # An internal continuation slice (a sustained goal that
                    # hit max_iterations) is the same answer as the slice that
                    # queued it: fold into that slice's stored record instead
                    # of appending a second one with the same turn id.
                    save_to_session(
                        session,
                        provenance_record,
                        merge_same_turn=turn_continuation.internal_continuation_inbound(
                            ctx.msg.metadata
                        ),
                    )

        if (
            ctx.kind is TurnKind.USER
            and (ctx.final_content is None or not ctx.final_content.strip())
            and not ctx.suppress_response
        ):
            ctx.final_content = EMPTY_FINAL_RESPONSE_MESSAGE

        latency_started_at = (
            ctx.visible_run_started_at
            if (
                ctx.kind is TurnKind.SYSTEM
                or turn_continuation.internal_continuation_inbound(ctx.msg.metadata)
            )
            and ctx.visible_run_started_at is not None
            else ctx.turn_wall_started_at
        )
        ctx.turn_latency_ms = max(0, int((time.time() - latency_started_at) * 1000))
        if ctx.usage is not None and not ctx.ephemeral:
            session.metadata["_last_usage"] = ctx.usage.to_dict()
        # Ziggy-local (TP-10 / MIT-1873): the effective turn id is the wire
        # turn id the client sent (TP-01 puts it on every frame) and, for
        # clients that send none, the id minted at turn start -- the same
        # fallback the provenance record is keyed by (design section 1).
        # Ziggy-local (TP-02 / MIT-1853): one resolver now serves the record,
        # the run spec and this row, so all three carry the identical id.
        effective_turn_id = ctx.effective_turn_id or ctx.turn_id
        turn_record = provenance_record
        persisted = self._save_turn(
            session, ctx.all_messages, ctx.save_skip,
            turn_latency_ms=ctx.turn_latency_ms,
            summary_checkpoint=ctx.summary_checkpoint,
            input_persisted_early=ctx.input_persisted_early,
            turn_id=effective_turn_id,
            used=turn_record.used if turn_record is not None else None,
            other_steps=turn_record.other_steps if turn_record is not None else 0,
        )
        if ctx.publish_file_turn is not None and not ctx.ephemeral:
            # Grants attach only to publications whose canonical link was
            # actually rendered in a final visible assistant message of *this*
            # run. The run's messages are the entries ``_save_turn`` just
            # appended, identified by object rather than by a transcript index
            # captured at turn start: a summary checkpoint or compaction may
            # rewrite the prefix mid-turn and shift any such index.
            self.sessions.grant_published_files(
                session,
                ctx.publish_file_turn.publications,
                messages=persisted,
            )
        if (
            not ctx.ephemeral
            and ctx.provider_compaction_applied
            and ctx.summary_checkpoint is not None
        ):
            # The next request must rebuild from the portable checkpoint;
            # the opaque continuation predates that transcript rewrite.
            session.provider_state = None
        ctx.delivery.record_latency(ctx.turn_latency_ms)
        self._clear_pending_user_turn(session)
        self._clear_runtime_checkpoint(session)
        # MIT-2406: a turn that answered its user records its inbox receipts
        # in the bounded finished list, in this same save, which is fsynced:
        # the caller closes the receipts only after it returns. Only answered
        # outcomes count (an allowlist, so a new failure reason is never
        # terminal); a slice that queued its continuation has not finished
        # the request, the last slice records it.
        inbounds = (ctx.msg, *ctx.injected_messages)
        finished = [
            receipt for inbound in inbounds if (receipt := inbound_receipt(inbound)) is not None
        ]
        remember = bool(
            finished
            and not ctx.ephemeral
            and ctx.stop_reason in _ANSWERED_STOP_REASONS
            and not turn_continuation.internal_continuation_pending(ctx.msg.metadata)
        )
        if remember:
            remember_finished_receipts(session.metadata, finished)
        # The save feeds the recall indexer, which embeds this turn's new
        # windows (bounded ONNX inference) under the index lock. Model
        # inference must never run on the event-loop thread (MIT-1442), so
        # the whole save — file write plus indexing — runs on a worker thread.
        try:
            await asyncio.to_thread(self.sessions.save, session, fsync=remember)
        except Exception as exc:
            if not remember:
                raise
            # The answer is still delivered; the receipts stay open, so a
            # restart redelivers the message unless a later save of this
            # session committed it. The finished entry stays in the cached
            # session beside the turn's rows: a session save rewrites the
            # whole file, so any later save carries both or neither.
            logger.error(
                "Could not durably save the turn for {}: {}",
                ctx.session_key,
                type(exc).__name__,
            )
            for inbound in inbounds:
                inbound.metadata[_TURN_NOT_PERSISTED_META] = True
            return
        if not ctx.ephemeral:
            await self.runtime_event_publisher.session_turn_persisted(
                ctx.msg,
                ctx.session_key,
                turn_id=ctx.turn_id,
                attributes=ctx.attributes,
            )

    async def _prepare_outbound(self, ctx: TurnContext) -> None:
        ctx.delivery.record_stop_reason(
            ctx.stop_reason,
            failure_error_kind=ctx.failure_error_kind,
            failure_detail=ctx.failure_detail,
        )
        if ctx.suppress_response:
            ctx.outbound = None
            return
        ask_options = (
            ask_user_options_from_messages(ctx.all_messages)
            if ctx.stop_reason == "ask_user"
            else []
        )
        ask_call_id = (
            ask_user_call_id_from_messages(ctx.all_messages)
            if ctx.stop_reason == "ask_user"
            else None
        )
        if ctx.kind is TurnKind.SYSTEM:
            # MIT-2370: a question asked in a system turn (a subagent
            # finished, say) gets the same buttons, rendered for the channel
            # it is delivered to.
            final_content, ask_buttons = ask_user_outbound(
                ctx.final_content,
                ask_options,
                ctx.delivery.route.channel,
            )
            ctx.outbound = ctx.delivery.background_response(
                final_content,
                stop_reason=ctx.stop_reason,
                streamed=ctx.streamed_content,
                latency_ms=ctx.turn_latency_ms,
                buttons=ask_buttons,
            )
            if ask_call_id is not None:
                ctx.outbound.metadata[ASK_USER_CALL_ID_OUTBOUND_META] = ask_call_id
            return
        final_content, ask_buttons = ask_user_outbound(
            cast(str, ctx.final_content),
            ask_options,
            ctx.msg.channel,
        )
        ctx.outbound = self._assemble_outbound(
            ctx.delivery.delivery_message,
            cast(str, final_content),
            ctx.stop_reason,
            ctx.streamed_content,
            log_content=ctx.require_session().policy.log_content,
            turn_latency_ms=ctx.turn_latency_ms,
            buttons=ask_buttons,
        )
        if ask_call_id is not None and ctx.outbound is not None:
            # MIT-2368: name the parked call this question belongs to, so a
            # client can tell its buttons from ``message``-tool buttons.
            ctx.outbound.metadata[ASK_USER_CALL_ID_OUTBOUND_META] = ask_call_id
        if ctx.ephemeral and ctx.outbound is not None:
            ctx.outbound.metadata["_stop_reason"] = ctx.stop_reason

    def _sanitize_persisted_blocks(
        self,
        content: list[object],
    ) -> list[object]:
        """Strip volatile multimodal payloads before writing session history."""
        filtered: list[object] = []
        for block in content:
            if not isinstance(block, dict):
                filtered.append(block)
                continue

            block_data = cast(dict[str, Any], block)
            image_url = cast(dict[str, Any], block_data.get("image_url", {}))
            if block_data.get("type") == "image_url" and str(
                image_url.get("url", "")
            ).startswith("data:image/"):
                internal_meta = cast(dict[str, Any], block_data.get("_meta") or {})
                path = cast(str, internal_meta.get("path", ""))
                filtered.append(
                    {"type": "text", "text": image_placeholder_text(path)}
                )
                continue

            filtered.append(block_data)

        return filtered

    @staticmethod
    def _validated_checkpoint_boundary(
        checkpoint: SessionSummaryCheckpoint | None,
        *,
        skip: int,
        message_count: int,
        session_key: str,
    ) -> int | None:
        """Return a checkpoint boundary only when it belongs to this turn."""
        if checkpoint is None:
            return None
        boundary = checkpoint.transcript_boundary
        if skip - 1 <= boundary <= message_count:
            return boundary
        logger.warning(
            "Ignoring invalid summary boundary {} outside [{}, {}] for {}",
            boundary,
            skip - 1,
            message_count,
            session_key,
        )
        return None

    def _save_turn(
        self,
        session: Session,
        messages: list[dict[str, Any]],
        skip: int,
        *,
        turn_latency_ms: int | None = None,
        summary_checkpoint: SessionSummaryCheckpoint | None = None,
        input_persisted_early: bool = False,
        turn_id: str | None = None,
        used: list[dict[str, Any]] | None = None,
        other_steps: int = 0,
    ) -> list[dict[str, Any]]:
        """Commit new-turn messages and an optional summary boundary.

        Returns the entries appended to ``session.messages`` by this call, in
        order. They are the live transcript objects, so callers can annotate
        them without locating them by index.
        """
        declared_tool_call_ids = {
            str(tc["id"])
            for m in session.messages
            if m.get("role") == "assistant"
            for tc_value in cast(Iterable[object], m.get("tool_calls") or [])
            if isinstance(tc_value, dict)
            for tc in (cast(dict[str, Any], tc_value),)
            if tc.get("id")
        }
        fulfilled_tool_call_ids = {
            str(m["tool_call_id"])
            for m in session.messages
            if m.get("role") == "tool" and m.get("tool_call_id")
        }
        last_assistant_idx: int | None = None
        saved_followup_ids: set[str] = set()
        persisted: list[dict[str, Any]] = []

        checkpoint_boundary = self._validated_checkpoint_boundary(
            summary_checkpoint,
            skip=skip,
            message_count=len(messages),
            session_key=session.key,
        )

        # The trigger input may already be the session tail while still being
        # the first message after the replacement checkpoint.
        if summary_checkpoint is not None and checkpoint_boundary == skip - 1:
            insert_at = len(session.messages) - (1 if input_persisted_early else 0)
            session.commit_summary_checkpoint(
                summary_checkpoint.summary,
                insert_at=insert_at,
            )

        for message_index, message in enumerate(messages[skip:], start=skip):
            # Insert against the raw transcript index before filtering the
            # message so persistence cleanup cannot shift the H/Δ boundary.
            if summary_checkpoint is not None and checkpoint_boundary == message_index:
                session.commit_summary_checkpoint(summary_checkpoint.summary)

            entry = dict(message)
            followup_id_value = cast(object, entry.pop(PENDING_FOLLOWUP_ID_KEY, None))
            followup_ids = (
                [followup_id_value]
                if isinstance(followup_id_value, str)
                else [
                    followup_id
                    for followup_id in cast(list[object], followup_id_value)
                    if isinstance(followup_id, str)
                ]
                if isinstance(followup_id_value, list)
                else []
            )
            internal_meta = cast(object, entry.pop("_meta", None))
            if isinstance(internal_meta, dict) and cast(dict[str, Any], internal_meta).get(
                RUN_INTERNAL_META
            ):
                continue  # recovery scaffolding that only exists inside one run
            runtime_context_meta = (
                cast(dict[str, Any], internal_meta).get(
                    RUNTIME_CONTEXT_MESSAGE_META
                )
                if isinstance(internal_meta, dict)
                else None
            )
            role, content = entry.get("role"), entry.get("content")
            if role == "assistant" and entry.get("tool_calls"):
                # Enforce the history boundary even for resumed/raw transcripts.
                calls: list[Any] = []
                for call in entry["tool_calls"]:
                    if not isinstance(call, dict):
                        calls.append(call)
                        continue
                    call = cast(dict[str, Any], call)
                    function = call.get("function", {})
                    if not isinstance(function, dict):
                        calls.append(call)
                        continue
                    function = cast(dict[str, Any], function)
                    if function.get("name") == "unlock_attachment":
                        arguments = ToolCallRequest(
                            id=call.get("id", ""), name="unlock_attachment",
                            arguments=function.get("arguments"),
                        ).to_openai_tool_call()["function"]["arguments"]
                        call = {**call, "function": {**function, "arguments": arguments}}
                    calls.append(call)
                entry["tool_calls"] = calls
            if role == "assistant" and not content and not entry.get("tool_calls"):
                continue  # skip empty assistant messages — they poison session context
            if role == "tool":
                tool_call_id = entry.get("tool_call_id")
                tool_call_id_str = str(tool_call_id) if tool_call_id else ""
                if (
                    not tool_call_id_str
                    or tool_call_id_str not in declared_tool_call_ids
                    or tool_call_id_str in fulfilled_tool_call_ids
                ):
                    # Undeclared tool results corrupt future provider requests.
                    logger.warning(
                        "Dropping invalid tool result {} from session {} during persistence",
                        tool_call_id_str or "(missing id)",
                        session.key,
                    )
                    continue
                fulfilled_tool_call_ids.add(tool_call_id_str)
                # Preserve model-visible text for replay; redact only inline images.
                if isinstance(content, list):
                    filtered = self._sanitize_persisted_blocks(
                        cast(list[object], content),
                    )
                    if not filtered:
                        # Preserve the tool_call/result pair after block filtering.
                        filtered = [
                            {"type": "text", "text": "[tool result omitted during persistence]"}
                        ]
                    entry["content"] = filtered
            elif role == "user":
                if isinstance(content, list):
                    filtered = self._sanitize_persisted_blocks(
                        cast(list[object], content),
                    )
                    if not filtered:
                        continue
                    entry["content"] = filtered
                if isinstance(runtime_context_meta, dict):
                    entry[RUNTIME_CONTEXT_HISTORY_META] = runtime_context_meta
            entry.setdefault("timestamp", datetime.now().isoformat())
            session.messages.append(entry)
            persisted.append(entry)
            if role == "user":
                saved_followup_ids.update(followup_id for followup_id in followup_ids if followup_id)
            if role == "assistant":
                last_assistant_idx = len(session.messages) - 1
                declared_tool_call_ids.update(
                    str(tc["id"])
                    for tc_value in cast(
                        Iterable[object],
                        entry.get("tool_calls") or [],
                    )
                    if isinstance(tc_value, dict)
                    for tc in (cast(dict[str, Any], tc_value),)
                    if tc.get("id")
                )
        if summary_checkpoint is not None and checkpoint_boundary == len(messages):
            session.commit_summary_checkpoint(summary_checkpoint.summary)
        if last_assistant_idx is not None:
            final_message = session.messages[last_assistant_idx]
            if turn_latency_ms is not None:
                final_message["latency_ms"] = int(turn_latency_ms)
            # Ziggy-local (TP-10 / MIT-1873): the reopen path rebuilds the
            # "Used:" line from this message via the webui transcript, so the
            # final assistant message carries the same fields the live
            # turn_end frame got in TP-09. Keys are added only when the turn
            # actually ran tools, so tool-free turns keep their old shape.
            if isinstance(turn_id, str) and turn_id:
                final_message["turn_id"] = turn_id
            if used:
                final_message["used"] = [dict(entry) for entry in used]
            if other_steps:
                final_message["other_steps"] = int(other_steps)
        if saved_followup_ids:
            acknowledge_pending_followups(session, saved_followup_ids)
        session.updated_at = datetime.now()
        return persisted

    def _persist_subagent_followup(self, session: Session, msg: InboundMessage) -> bool:
        """Persist subagent follow-ups before prompt assembly so history stays durable.

        Returns True if a new entry was appended; False if the follow-up was
        deduped (same ``subagent_task_id`` already in session) or carries no
        content worth persisting.
        """
        if not msg.content:
            return False
        metadata_value = cast(object, msg.metadata)
        task_id = (
            msg.metadata.get("subagent_task_id")
            if isinstance(metadata_value, dict)
            else None
        )
        if task_id and any(
            m.get("injected_event") == "subagent_result" and m.get("subagent_task_id") == task_id
            for m in session.messages
        ):
            return False
        session.add_message(
            "assistant",
            msg.content,
            sender_id=msg.sender_id,
            injected_event="subagent_result",
            subagent_task_id=task_id,
        )
        return True

    def _set_runtime_checkpoint(self, session: Session, payload: dict[str, Any]) -> None:
        """Persist the latest in-flight turn state into session metadata."""
        session.metadata[self._RUNTIME_CHECKPOINT_KEY] = payload
        self.sessions.save_runtime_checkpoint(session)

    def _mark_pending_user_turn(self, session: Session) -> None:
        session.metadata[self._PENDING_USER_TURN_KEY] = True

    def _clear_pending_user_turn(self, session: Session) -> None:
        session.metadata.pop(self._PENDING_USER_TURN_KEY, None)
        session.metadata.pop(PENDING_USER_TURN_SOURCES_KEY, None)

    def _clear_runtime_checkpoint(self, session: Session) -> None:
        if self._RUNTIME_CHECKPOINT_KEY in session.metadata:
            session.metadata.pop(self._RUNTIME_CHECKPOINT_KEY, None)

    async def process_direct(
        self,
        content: str,
        session_key: str = "cli:direct",
        channel: str = "cli",
        chat_id: str = "direct",
        sender_id: str = "user",
        media: list[str] | None = None,
        on_progress: Callable[..., Awaitable[None]] | None = None,
        on_stream: Callable[[str], Awaitable[None]] | None = None,
        on_stream_end: Callable[..., Awaitable[None]] | None = None,
        ephemeral: bool = False,
        _run_extra_hooks_for_ephemeral: bool = False,
        hooks: list[AgentHook] | None = None,
        hook_factories: list[AgentTurnHookFactory] | None = None,
        tools: ToolRegistry | None = None,
        persist_user_message: bool = True,
        runtime: LLMRuntime | None = None,
        on_runtime_admitted: Callable[[LLMRuntime], Awaitable[None]] | None = None,
        attributes: Mapping[str, Any] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> OutboundMessage | None:
        """Process an external message directly and return the outbound payload."""
        if channel == "system":
            raise ValueError("channel 'system' is reserved for internal messages")
        # Ziggy-local (MIT-1010): callers such as the ``work_task`` cron runner
        # stamp turn metadata (``work_task_id`` and friends) so the audit layer
        # and ziggy-control see the same shape they do on 0.2.x.
        metadata: dict[str, Any] = dict(metadata or {})
        if not persist_user_message:
            metadata[turn_continuation.SKIP_USER_PERSIST_META] = True
        msg = InboundMessage(
            channel=channel, sender_id=sender_id, chat_id=chat_id,
            content=content, media=media or [], metadata=metadata,
        )
        # Share the dispatch lock so direct calls serialize with bus turns.
        # Direct turns are invisible to ``_active_tasks``, so count them here
        # for the /health readiness payload (MIT-1804).
        self._direct_turn_count += 1
        try:
            lock = self._get_session_lock(session_key)
            async with lock:
                kwargs: dict[str, Any] = {
                    "session_key": session_key,
                    "on_progress": on_progress,
                    "on_stream": on_stream,
                    "on_stream_end": on_stream_end,
                    "ephemeral": ephemeral,
                }
                if _run_extra_hooks_for_ephemeral:
                    kwargs["run_extra_hooks_for_ephemeral"] = True
                if hooks is not None:
                    kwargs["hooks"] = hooks
                if hook_factories is not None:
                    kwargs["hook_factories"] = hook_factories
                if tools is not None:
                    kwargs["tools"] = tools
                if runtime is not None:
                    kwargs["runtime"] = runtime
                if on_runtime_admitted is not None:
                    kwargs["on_runtime_admitted"] = on_runtime_admitted
                if attributes is not None:
                    kwargs["attributes"] = dict(attributes)
                direct_token = DIRECT_TURN.set(True)
                try:
                    return await self._process_message(
                        msg,
                        **kwargs,
                    )
                finally:
                    DIRECT_TURN.reset(direct_token)
        finally:
            self._direct_turn_count -= 1
            await self.runtime_event_publisher.run_status_changed(msg, session_key, "idle")
            self.runtime_event_publisher.clear_turn(session_key)

    def _get_session_lock(self, session_key: str) -> asyncio.Lock:
        """Return the shared lock while allowing idle session entries to expire."""
        lock = self._session_locks.get(session_key)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[session_key] = lock
        return lock
