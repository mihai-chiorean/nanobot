"""Runtime context for tool construction."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Protocol, runtime_checkable

from nanobot.agent.tools.read_only import read_only_turn
from nanobot.agent.turn_authority import UNRESTRICTED, TurnAuthority

if TYPE_CHECKING:
    from nanobot.agent.subagent import SubagentManager
    from nanobot.agent.tools.exec_session import ExecSessionManager
    from nanobot.agent.tools.file_state import FileStates
    from nanobot.agent.tools.registry import ToolRegistry
    from nanobot.agent.tools.runtime_control import RuntimeControl
    from nanobot.bus.queue import MessageBus
    from nanobot.config.schema import ProviderConfig, ToolsConfig
    from nanobot.cron.service import CronService
    from nanobot.providers.factory import ProviderSnapshot
    from nanobot.security.workspace_access import WorkspaceSandboxStatus
    from nanobot.session.manager import SessionManager
    from nanobot.utils.llm_runtime import LLMRuntime
    from nanobot.work.store import WorkStore

_CURRENT_REQUEST_CONTEXT: ContextVar["RequestContext | None"] = ContextVar(
    "nanobot_tool_request_context",
    default=None,
)

#: ``RequestContext.attributes`` key carrying a park signal a tool stamped during
#: the turn (MCP result ``_meta["ziggy.dev/park"]``, D4-36/D5).  The carrier is
#: the per-turn ``RequestContext`` (bound through ``_CURRENT_REQUEST_CONTEXT``),
#: which tools can reach; ``TurnContext.attributes`` is a snapshot copy and is
#: *not* visible to tool calls.  ``AgentLoop._record_work_outcome`` reads this
#: key back to end a Work turn in ``waiting`` instead of ``succeeded``.
ZIGGY_PARK_ATTRIBUTE = "ziggy_park"

#: Turn-scoped idempotency scope (SR-11): the identity of the logical turn
#: every non-read-only MCP call in it hashes into ``ziggy.dev/idempotency_key``.
#: ``AgentLoop`` resolves it once per turn
#: (``turn_continuation.resolve_idempotency_scope``),
#: persists it on the session before any tool runs, and binds it here around
#: the runner; recovery reads the persisted value back so a Continue replays
#: with the exact scope the interrupted turn used.  A context var, not a
#: ``RequestContext`` field: the caller-visible metadata/attributes bags stay
#: exactly what the caller sent (facade contract).
_CURRENT_TURN_IDEMPOTENCY_SCOPE: ContextVar[str | None] = ContextVar(
    "nanobot_turn_idempotency_scope",
    default=None,
)


def bind_turn_idempotency_scope(scope: str | None) -> Token[str | None]:
    return _CURRENT_TURN_IDEMPOTENCY_SCOPE.set(scope)


def reset_turn_idempotency_scope(token: Token[str | None]) -> None:
    _CURRENT_TURN_IDEMPOTENCY_SCOPE.reset(token)


def current_turn_idempotency_scope() -> str | None:
    return _CURRENT_TURN_IDEMPOTENCY_SCOPE.get()


@contextmanager
def turn_idempotency_scope(scope: str | None):
    """Bind the running turn's idempotency scope for tool calls."""
    token = bind_turn_idempotency_scope(scope)
    try:
        yield scope
    finally:
        reset_turn_idempotency_scope(token)


@dataclass(frozen=True)
class RequestContext:
    """Per-request context injected into tools at message-processing time."""
    channel: str
    chat_id: str
    message_id: str | None = None
    session_key: str | None = None
    original_user_text: str | None = None
    runtime: LLMRuntime | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    sender_id: str | None = None
    turn_id: str | None = None
    workspace: Path | None = None
    attributes: dict[str, Any] = field(default_factory=dict)
    # MIT-2378: the session's own runtime when the turn runs a chat's chosen
    # gateway model; background work started from the turn uses it.
    auxiliary_runtime: LLMRuntime | None = None
    # MIT-1827: the turn's tool authority. The registry reads only this field
    # (definitions and execution); ``read_only`` lives on it.
    authority: TurnAuthority = UNRESTRICTED

    def __post_init__(self) -> None:
        # TEMPORARY BRIDGE (MIT-1827 steps 1-2; removed by step 3, admission):
        # until the loop resolves and stores the authority itself, a context
        # built with today's ``read_only`` message-metadata key gets a
        # read-only authority, so every place that builds a RequestContext
        # keeps exactly today's behaviour. It only ever narrows: an explicit
        # authority is kept and intersected with the flag.
        if read_only_turn(self.metadata):
            object.__setattr__(
                self,
                "authority",
                self.authority.intersect(_READ_ONLY_BRIDGE),
            )


_READ_ONLY_BRIDGE = TurnAuthority(read_only=True)


@runtime_checkable
class ContextAware(Protocol):
    def set_context(self, ctx: RequestContext) -> None:
        ...


def bind_request_context(ctx: RequestContext) -> Token[RequestContext | None]:
    return _CURRENT_REQUEST_CONTEXT.set(ctx)


def reset_request_context(token: Token[RequestContext | None]) -> None:
    _CURRENT_REQUEST_CONTEXT.reset(token)


@contextmanager
def request_context(ctx: RequestContext):
    """Bind one immutable request snapshot and restore the previous value."""
    token = bind_request_context(ctx)
    try:
        yield ctx
    finally:
        reset_request_context(token)


def current_request_context() -> RequestContext | None:
    return _CURRENT_REQUEST_CONTEXT.get()


def current_request_session_key() -> str | None:
    ctx = current_request_context()
    return ctx.session_key if ctx else None


@dataclass
class ToolContext:
    config: ToolsConfig
    workspace: str
    bus: MessageBus | None = None
    subagent_manager: SubagentManager | None = None
    cron_service: CronService | None = None
    exec_session_manager: ExecSessionManager | None = None
    sessions: SessionManager | None = None
    file_state_store: FileStates | None = None
    provider_snapshot_loader: Callable[..., ProviderSnapshot] | None = None
    image_generation_provider_configs: dict[str, ProviderConfig] | None = None
    timezone: str = "UTC"
    workspace_sandbox: WorkspaceSandboxStatus | None = None
    runtime_control: RuntimeControl | None = None
    # Ziggy-local (MIT-1010): durable Work store backing the scheduled-work tools.
    work_store: WorkStore | None = None
    # Ziggy-local (MIT-1859): lets schedule_work find the ziggy-work connector
    # tool (work_schedule_create) registered from the MCP servers.
    tool_registry: "ToolRegistry | None" = None
    model_name: str = ""
