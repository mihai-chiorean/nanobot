"""Subagent manager for background task execution."""

import asyncio
import json
import time
import uuid
import warnings
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from loguru import logger

from nanobot.agent.hook import AgentHook, AgentHookContext
from nanobot.agent.runner import AgentRunner, AgentRunSpec
from nanobot.agent.tools.base import ToolResult
from nanobot.agent.tools.context import (
    RequestContext,
    ToolContext,
    bind_request_context,
    reset_request_context,
)
from nanobot.agent.tools.exec_session import ExecSessionManager
from nanobot.agent.tools.file_state import FileStates
from nanobot.agent.tools.loader import ToolLoader
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.agent.turn_provenance import (
    TurnProvenance,
    bind_turn_provenance,
    log_recording_failure,
    reset_turn_provenance,
)
from nanobot.bus.events import INBOUND_META_ROOM_SCOPE, InboundMessage
from nanobot.bus.queue import MessageBus
from nanobot.config.schema import AgentDefaults, ToolsConfig
from nanobot.llm_usage.context import (
    LLMUsageSource,
    current_llm_usage_source,
    current_llm_usage_turn_id,
)

# Ziggy-local (fork, MIT-202/MIT-186): Langfuse subagent span helpers.
from nanobot.observability import capture_trace_context, observe_subagent
from nanobot.providers.base import LLMProvider, LLMUsage
from nanobot.security.workspace_access import (
    WorkspaceScope,
    bind_workspace_scope,
    reset_workspace_scope,
    workspace_sandbox_status,
)
from nanobot.utils.llm_runtime import LLMRuntime
from nanobot.utils.prompt_templates import render_template
from nanobot.work.context import reset_work_context, set_work_context


def _inherited_room_scope() -> dict[str, Any] | None:
    """The spawning turn's room scope, so a subagent cannot escape the room."""
    from nanobot.agent.tools.context import current_request_context
    from nanobot.agent.tools.room_policy import room_scope

    ctx = current_request_context()
    return room_scope(ctx.metadata) if ctx is not None else None


def _inherited_allowed_tools() -> frozenset[str] | None:
    """The spawning turn's tool allowlist, so a child cannot escape it.

    A turn scoped to a skill's ``allowed-tools`` (MIT-1827) must pass the
    same ceiling to every subagent it spawns, background or inline: the
    child's registry gate re-checks the metadata the child is bound with.
    ``None`` (no scoping on the parent) leaves the child unchanged.
    """
    from nanobot.agent.tools.allowed_tools import allowed_tools_for_turn
    from nanobot.agent.tools.context import current_request_context

    ctx = current_request_context()
    return allowed_tools_for_turn(ctx.metadata) if ctx is not None else None


def _inherited_work_task_id() -> str | None:
    """The spawning turn's Work task id, so its inbounds stay attributable.

    A background subagent spawned from a Work-scoped turn announces its
    result as a new inbound; carrying the originating ``work_task_id`` keeps
    that announcement bound to the task (and to the skill ceiling resolved
    for it) instead of opening a fresh unrelated turn (MIT-1827, PR review
    round two). The turn's contextvars binding is authoritative (the agent
    loop binds it per turn); the request metadata is the fallback for callers
    that stamp the id without running under the loop's binding.
    """
    from nanobot.agent.tools.context import current_request_context
    from nanobot.work.context import current_task_id

    bound = current_task_id.get()
    if bound:
        return bound
    ctx = current_request_context()
    if ctx is None:
        return None
    value = ctx.metadata.get("work_task_id") if isinstance(ctx.metadata, dict) else None
    return value if isinstance(value, str) and value else None


class _SubagentOrigin(TypedDict):
    channel: str
    chat_id: str
    session_key: str | None
    llm_usage_source: NotRequired[LLMUsageSource]
    # Ziggy-local (MIT-1010): the parent turn's room scope, if any. A subagent
    # spawned from a shared-room turn must stay inside that room's authority;
    # building its RequestContext without this silently drops the gate that
    # ToolRegistry.prepare_call keys off.
    room_scope: NotRequired[dict[str, Any] | None]
    # Ziggy-local (MIT-1827): the parent turn's tool allowlist, if any. A
    # turn scoped to a skill's ``allowed-tools`` must not be able to hand the
    # restriction to a subagent that then calls everything else.
    allowed_tools: NotRequired[frozenset[str] | None]
    # Ziggy-local (MIT-1827, PR review round two): the parent turn's identity,
    # carried onto every inbound the child generates. A background child that
    # finishes after its parent turn publishes a result announcement; without
    # the parent's ceiling and Work task id on it, that announcement starts a
    # fresh, unrestricted turn in the parent's session.
    allowed_tools_list: NotRequired[list[str] | None]
    work_task_id: NotRequired[str | None]
    # Ziggy-local (TP-05 / MIT-1862): the spawning turn's effective turn id,
    # captured at spawn time. The child's provider usage rows and model_call
    # log lines carry it; the child keeps its own provenance record (with
    # ``parent_turn_id``) and never writes into the parent's.
    parent_turn_id: NotRequired[str | None]


@dataclass(slots=True)
class SubagentStatus:
    """Real-time status of a running subagent."""

    task_id: str
    label: str
    task_description: str
    started_at: float          # time.monotonic()
    # queued | initializing | awaiting_tools | tools_completed | final_response | done | error
    phase: str = "initializing"
    iteration: int = 0
    tool_events: list[dict[str, Any]] = field(default_factory=list)
    usage: LLMUsage | None = None
    stop_reason: str | None = None
    error: str | None = None


class _SubagentHook(AgentHook):
    """Hook for subagent execution — logs tool calls and updates status."""

    def __init__(self, task_id: str, status: SubagentStatus | None = None) -> None:
        super().__init__()
        self._task_id = task_id
        self._status = status

    async def before_execute_tools(self, context: AgentHookContext) -> None:
        for tool_call in context.tool_calls:
            args_str = json.dumps(tool_call.arguments, ensure_ascii=False)
            logger.debug(
                "Subagent [{}] executing: {} with arguments: {}",
                self._task_id, tool_call.name, args_str,
            )

    async def after_iteration(self, context: AgentHookContext) -> None:
        if self._status is None:
            return
        self._status.iteration = context.iteration
        self._status.tool_events = list(context.tool_events)
        self._status.usage = context.usage
        if context.error:
            self._status.error = str(context.error)


class SubagentManager:
    """Manages background subagent execution."""

    def __init__(
        self,
        provider: LLMProvider | None = None,
        workspace: Path | None = None,
        bus: MessageBus | None = None,
        max_tool_result_chars: int | None = None,
        model: str | None = None,
        tools_config: ToolsConfig | None = None,
        restrict_to_workspace: bool = False,
        disabled_skills: list[str] | None = None,
        max_iterations: int | None = None,
        max_concurrent_subagents: int | None = None,
    ):
        if workspace is None:
            raise TypeError("SubagentManager.__init__() missing required argument: 'workspace'")
        if bus is None:
            raise TypeError("SubagentManager.__init__() missing required argument: 'bus'")
        if max_tool_result_chars is None:
            raise TypeError(
                "SubagentManager.__init__() missing required argument: 'max_tool_result_chars'"
            )
        if model is not None and provider is None:
            raise TypeError("SubagentManager model compatibility argument requires provider")

        defaults = AgentDefaults()
        self._compat_runtime: LLMRuntime | None = None
        if provider is not None:
            warnings.warn(
                "SubagentManager provider/model constructor arguments are deprecated; "
                "pass runtime=... to spawn() instead",
                DeprecationWarning,
                stacklevel=2,
            )
            self._compat_runtime = LLMRuntime.capture(
                provider,
                model or provider.get_default_model(),
                context_window_tokens=defaults.context_window_tokens,
            )
        self.workspace = workspace
        self.bus = bus
        self.tools_config = tools_config or ToolsConfig()
        self.max_tool_result_chars = max_tool_result_chars
        self.restrict_to_workspace = restrict_to_workspace
        self.disabled_skills = set(disabled_skills or [])
        self.max_iterations = (
            max_iterations
            if max_iterations is not None
            else defaults.max_tool_iterations
        )
        self.max_concurrent_subagents = (
            max_concurrent_subagents
            if max_concurrent_subagents is not None
            else defaults.max_concurrent_subagents
        )
        self._run_slots = asyncio.Semaphore(self.max_concurrent_subagents)
        self.runner = AgentRunner()
        self._exec_session_manager = ExecSessionManager()
        self._running_tasks: dict[str, asyncio.Task[str]] = {}
        self._task_statuses: dict[str, SubagentStatus] = {}
        self._session_tasks: dict[str, set[str]] = {}  # session_key -> {task_id, ...}

    def runtime_statuses(self) -> Mapping[str, SubagentStatus]:
        """Return the observable task statuses used by runtime-control snapshots."""
        return self._task_statuses

    def set_provider(self, provider: LLMProvider, model: str) -> None:
        """Update the deprecated runtime source used by legacy ``spawn`` calls."""
        warnings.warn(
            "SubagentManager.set_provider() is deprecated; pass runtime=... to spawn() instead",
            DeprecationWarning,
            stacklevel=2,
        )
        context_window_tokens = (
            self._compat_runtime.context_window_tokens
            if self._compat_runtime is not None
            else AgentDefaults().context_window_tokens
        )
        self._compat_runtime = LLMRuntime.capture(
            provider,
            model,
            context_window_tokens=context_window_tokens,
        )

    def _compat_spawn_runtime(self) -> LLMRuntime:
        runtime = self._compat_runtime
        if runtime is None:
            raise TypeError(
                "SubagentManager.spawn() missing required keyword-only argument: 'runtime'"
            )
        warnings.warn(
            "SubagentManager.spawn() without runtime is deprecated; pass runtime=... explicitly",
            DeprecationWarning,
            stacklevel=3,
        )
        return LLMRuntime.capture(
            runtime.provider,
            runtime.model,
            context_window_tokens=runtime.context_window_tokens,
        )

    def _subagent_tools_config(self) -> ToolsConfig:
        """Build a ToolsConfig scoped for subagent use."""
        return ToolsConfig(
            exec=self.tools_config.exec,
            web=self.tools_config.web,
            file=self.tools_config.file,
            restrict_to_workspace=self.restrict_to_workspace,
        )

    def _build_tools(
        self,
        workspace: Path | None = None,
        tools_config: ToolsConfig | None = None,
    ) -> ToolRegistry:
        """Build an isolated subagent tool registry via ToolLoader."""
        root = self.workspace if workspace is None else workspace
        registry = ToolRegistry()
        cfg = tools_config if tools_config is not None else self._subagent_tools_config()
        ctx = ToolContext(
            config=cfg,
            workspace=str(root.resolve()),
            exec_session_manager=self._exec_session_manager,
            file_state_store=FileStates(),
            workspace_sandbox=workspace_sandbox_status(
                restrict_to_workspace=cfg.restrict_to_workspace,
                workspace=root,
            ),
        )
        ToolLoader().load(ctx, registry, scope="subagent")
        return registry

    async def spawn(
        self,
        task: str,
        label: str | None = None,
        origin_channel: str = "cli",
        origin_chat_id: str = "direct",
        session_key: str | None = None,
        origin_message_id: str | None = None,
        temperature: float | None = None,
        workspace_scope: WorkspaceScope | None = None,
        *,
        runtime: LLMRuntime | None = None,
    ) -> str:
        """Spawn a subagent to execute a task in the background."""
        if runtime is None:
            runtime = self._compat_spawn_runtime()
        if temperature is not None:
            runtime = runtime.with_generation_overrides(temperature=temperature)
        task_id = str(uuid.uuid4())[:8]
        display_label = label or task[:30] + ("..." if len(task) > 30 else "")
        origin: _SubagentOrigin = {
            "channel": origin_channel,
            "chat_id": origin_chat_id,
            "session_key": session_key,
            "llm_usage_source": current_llm_usage_source(),
            "room_scope": _inherited_room_scope(),
            "parent_turn_id": current_llm_usage_turn_id(),
            "allowed_tools": _inherited_allowed_tools(),
            "allowed_tools_list": (
                sorted(allowed) if (allowed := _inherited_allowed_tools()) is not None else None
            ),
            "work_task_id": _inherited_work_task_id(),
        }

        status = SubagentStatus(
            task_id=task_id,
            label=display_label,
            task_description=task,
            started_at=time.monotonic(),
        )
        self._task_statuses[task_id] = status

        # MIT-202 / MIT-186: capture the parent turn's trace context on
        # the main-loop side — *before* the subagent task is scheduled —
        # so subagent work attaches as child observations of the same
        # trace rather than starting a fresh one.  None when Langfuse is
        # disabled; observe_subagent degrades to a no-op.
        parent_trace_context = capture_trace_context()

        bg_task = asyncio.create_task(
            self._run_subagent(
                task_id,
                task,
                display_label,
                origin,
                status,
                runtime,
                origin_message_id,
                workspace_scope,
                trace_context=parent_trace_context,
            )
        )
        self._running_tasks[task_id] = bg_task
        if session_key:
            self._session_tasks.setdefault(session_key, set()).add(task_id)

        def _cleanup(_: asyncio.Task[str]) -> None:
            self._running_tasks.pop(task_id, None)
            self._task_statuses.pop(task_id, None)
            if session_key and (ids := self._session_tasks.get(session_key)):
                ids.discard(task_id)
                if not ids:
                    del self._session_tasks[session_key]

        bg_task.add_done_callback(_cleanup)

        logger.info("Spawned subagent [{}]: {}", task_id, display_label)
        return f"Subagent [{display_label}] started (id: {task_id}). I'll notify you when it completes."

    async def run_inline(
        self,
        task: str,
        label: str | None = None,
        origin_channel: str = "cli",
        origin_chat_id: str = "direct",
        session_key: str | None = None,
        origin_message_id: str | None = None,
        temperature: float | None = None,
        workspace_scope: WorkspaceScope | None = None,
        *,
        runtime: LLMRuntime | None = None,
    ) -> str:
        """Run a subagent synchronously and return its result to the caller."""
        if runtime is None:
            runtime = self._compat_spawn_runtime()
        if temperature is not None:
            runtime = runtime.with_generation_overrides(temperature=temperature)
        task_id = str(uuid.uuid4())[:8]
        display_label = label or task[:30] + ("..." if len(task) > 30 else "")
        origin: _SubagentOrigin = {
            "channel": origin_channel,
            "chat_id": origin_chat_id,
            "session_key": session_key,
            "llm_usage_source": current_llm_usage_source(),
            "room_scope": _inherited_room_scope(),
            "parent_turn_id": current_llm_usage_turn_id(),
            "allowed_tools": _inherited_allowed_tools(),
            "allowed_tools_list": (
                sorted(allowed) if (allowed := _inherited_allowed_tools()) is not None else None
            ),
            "work_task_id": _inherited_work_task_id(),
        }
        status = SubagentStatus(
            task_id=task_id,
            label=display_label,
            task_description=task,
            started_at=time.monotonic(),
        )
        self._task_statuses[task_id] = status
        logger.info("Running inline subagent [{}]: {}", task_id, display_label)
        inline_task = asyncio.create_task(
            self._run_subagent(
                task_id,
                task,
                display_label,
                origin,
                status,
                runtime,
                origin_message_id,
                workspace_scope,
                announce=False,
            )
        )
        self._running_tasks[task_id] = inline_task
        if session_key:
            self._session_tasks.setdefault(session_key, set()).add(task_id)
        try:
            result = await inline_task
            if status.phase == "error" or status.stop_reason == "error":
                return ToolResult.error(result)
            return result
        finally:
            self._running_tasks.pop(task_id, None)
            self._task_statuses.pop(task_id, None)
            if session_key and (ids := self._session_tasks.get(session_key)):
                ids.discard(task_id)
                if not ids:
                    del self._session_tasks[session_key]

    async def _run_subagent(
        self,
        task_id: str,
        task: str,
        label: str,
        origin: _SubagentOrigin,
        status: SubagentStatus,
        runtime: LLMRuntime,
        origin_message_id: str | None = None,
        workspace_scope: WorkspaceScope | None = None,
        *,
        announce: bool = True,
        # Ziggy-local (fork, MIT-202): links this subagent under the parent
        # turn's Langfuse trace (same trace_id, new parent_span_id).
        trace_context: dict[str, str] | None = None,
    ) -> str:
        """Wait for capacity, then execute one subagent task."""
        status.phase = "queued"
        async with self._run_slots:
            status.phase = "initializing"
            return await self._run_admitted_subagent(
                task_id,
                task,
                label,
                origin,
                status,
                runtime,
                origin_message_id,
                workspace_scope,
                announce=announce,
                trace_context=trace_context,
            )

    async def _run_admitted_subagent(
        self,
        task_id: str,
        task: str,
        label: str,
        origin: _SubagentOrigin,
        status: SubagentStatus,
        runtime: LLMRuntime,
        origin_message_id: str | None = None,
        workspace_scope: WorkspaceScope | None = None,
        *,
        announce: bool = True,
        # Ziggy-local (fork, MIT-202): links this subagent under the parent
        # turn's Langfuse trace (same trace_id, new parent_span_id).
        trace_context: dict[str, str] | None = None,
    ) -> str:
        """Execute the subagent task and announce the result."""
        logger.info("Subagent [{}] starting task: {}", task_id, label)

        async def _on_checkpoint(payload: dict[str, Any]) -> None:
            status.phase = payload.get("phase", status.phase)
            status.iteration = payload.get("iteration", status.iteration)

        try:
            root = workspace_scope.project_path if workspace_scope is not None else self.workspace
            cfg = None
            if workspace_scope is not None:
                cfg = self._subagent_tools_config()
                cfg.restrict_to_workspace = workspace_scope.restrict_to_workspace
            # Construct from the agent workspace; the bound scope below supplies the project cwd.
            tools = self._build_tools(tools_config=cfg)
            system_prompt = self._build_subagent_prompt(workspace=root)
            messages: list[dict[str, Any]] = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": task},
            ]

            sess_key = origin.get("session_key")
            inherited_room_scope = origin.get("room_scope")
            # MIT-1827: the parent turn's allowlist, if any, is the child's
            # ceiling. Both filters compose (read-only applies on its own
            # metadata), so the metadata carries the parent's value verbatim.
            inherited_allowed_tools = origin.get("allowed_tools")
            child_metadata: dict[str, Any] = (
                {INBOUND_META_ROOM_SCOPE: inherited_room_scope}
                if inherited_room_scope
                else {}
            )
            if inherited_allowed_tools is not None:
                from nanobot.agent.tools.allowed_tools import ALLOWED_TOOLS_META_KEY

                child_metadata[ALLOWED_TOOLS_META_KEY] = sorted(inherited_allowed_tools)
            request_token = bind_request_context(RequestContext(
                channel=origin["channel"],
                chat_id=origin["chat_id"],
                message_id=origin_message_id,
                session_key=sess_key,
                runtime=runtime,
                metadata=child_metadata,
            ))
            token = bind_workspace_scope(workspace_scope) if workspace_scope is not None else None
            # Ziggy-local (MIT-1010): a subagent coroutine is created with a
            # *copy* of the spawning turn's context, so a spawn during a Work
            # turn inherits that turn's Work store, task id and workspace. No
            # Work tool is registered at subagent scope today, which is the only
            # reason that is currently harmless -- and relying on a tool-scope
            # table to keep a contextvar gate honest is exactly the mistake
            # REBASE-SHARED-ROOMS.md §4 records for the room scope. Clear it
            # here so the property holds by construction: subagent-originated
            # progress can never be attributed to the parent's Work task.
            work_tokens = set_work_context(store=None, task_id=None, workspace=None)
            # Ziggy-local (TP-05 / MIT-1862): one rule for inline and
            # background children alike -- the child gets its own provenance
            # record keyed ``subagent:<task id>`` with ``parent_turn_id``, so
            # its model calls never append to the parent's mutable record
            # (whose inclusion would otherwise depend on whether the child ran
            # before the parent saved). Usage rows and logs carry the parent
            # turn id via the run spec below.
            parent_turn_id = origin.get("parent_turn_id")
            child_record = TurnProvenance(
                turn_id=f"subagent:{task_id}",
                parent_turn_id=parent_turn_id,
            )
            provenance_token = bind_turn_provenance(child_record)
            try:
                # Ziggy-local (fork, MIT-202/MIT-186): open the subagent root span
                # as a child of the parent turn's trace. The llm-iteration and tool
                # spans opened inside runner.run() nest under it, giving the
                # "turn -> subagent -> iteration -> tool" hierarchy. No-op when
                # Langfuse is not configured.
                with observe_subagent(
                    task_id=task_id,
                    label=label,
                    trace_context=trace_context,
                    input_preview=task,
                ):
                    result = await self.runner.run(AgentRunSpec(
                        initial_messages=messages,
                        tools=tools,
                        runtime=runtime,
                        max_iterations=self.max_iterations,
                        max_tool_result_chars=self.max_tool_result_chars,
                        hook=_SubagentHook(task_id, status),
                        max_iterations_message="Task completed but no final response was generated.",
                        finalize_on_max_iterations=False,
                        error_message=None,
                        checkpoint_callback=_on_checkpoint,
                        session_key=sess_key,
                        workspace=root,
                        llm_usage_source=origin.get(
                            "llm_usage_source",
                            current_llm_usage_source(),
                        ),
                        turn_id=parent_turn_id,
                    ))
            finally:
                reset_turn_provenance(provenance_token)
                try:
                    logger.info(
                        "subagent_provenance {}",
                        json.dumps(child_record.to_dict(), sort_keys=True),
                    )
                except Exception as exc:
                    log_recording_failure("logging a subagent record", exc)
                reset_work_context(work_tokens)
                if token is not None:
                    reset_workspace_scope(token)
                reset_request_context(request_token)
            status.phase = "done"
            status.stop_reason = result.stop_reason

            if result.stop_reason == "error":
                final_result = result.error or "Error: subagent execution failed."
                final_status = "error"
            else:
                final_result = result.final_content or "Task completed but no final response was generated."
                final_status = "ok"
                logger.info("Subagent [{}] completed successfully", task_id)
            if announce:
                await self._announce_result(
                    task_id,
                    label,
                    task,
                    final_result,
                    origin,
                    final_status,
                    origin_message_id,
                )
            return final_result

        except Exception as e:
            status.phase = "error"
            status.error = str(e)
            logger.exception("Subagent [{}] failed", task_id)
            final_result = f"Error: {e}"
            if announce:
                await self._announce_result(
                    task_id,
                    label,
                    task,
                    final_result,
                    origin,
                    "error",
                    origin_message_id,
                )
            return final_result

    async def _announce_result(
        self,
        task_id: str,
        label: str,
        task: str,
        result: str,
        origin: _SubagentOrigin,
        status: str,
        origin_message_id: str | None = None,
    ) -> None:
        """Announce the subagent result to the main agent via the message bus."""
        status_text = "completed successfully" if status == "ok" else "failed"

        announce_content = render_template(
            "agent/subagent_announce.md",
            label=label,
            status_text=status_text,
            task=task,
            result=result,
        )

        # Inject as system message to trigger main agent.
        # Use session_key_override to align with the main agent's effective
        # session key (which accounts for unified sessions) so the result is
        # routed to the correct pending queue (mid-turn injection) instead of
        # being dispatched as a competing independent task.
        override = origin.get("session_key") or f"{origin['channel']}:{origin['chat_id']}"
        # MIT-1827 (PR review round two): a background child that finishes
        # after its parent turn announces its result as a new inbound. The
        # announcement must carry the parent turn's ceiling (``allowed_tools``)
        # and its Work task identity, so the follow-up turn it starts is
        # scoped the same way instead of opening fresh and unrestricted.
        metadata: dict[str, Any] = {
            "injected_event": "subagent_result",
            "subagent_task_id": task_id,
        }
        inherited_allowed = origin.get("allowed_tools_list")
        if inherited_allowed is not None:
            from nanobot.agent.tools.allowed_tools import ALLOWED_TOOLS_META_KEY

            metadata[ALLOWED_TOOLS_META_KEY] = sorted(inherited_allowed)
        parent_work_task_id = origin.get("work_task_id")
        if parent_work_task_id:
            metadata["work_task_id"] = parent_work_task_id
        if origin_message_id:
            metadata["origin_message_id"] = origin_message_id
        msg = InboundMessage(
            channel="system",
            sender_id="subagent",
            chat_id=f"{origin['channel']}:{origin['chat_id']}",
            content=announce_content,
            session_key_override=override,
            metadata=metadata,
        )

        await self.bus.publish_inbound(msg)
        logger.debug("Subagent [{}] announced result to {}:{}", task_id, origin['channel'], origin['chat_id'])

    def _build_subagent_prompt(self, workspace: Path | None = None) -> str:
        """Build a focused system prompt for the subagent."""
        from nanobot.agent.skills import SkillsLoader

        agent_workspace = self.workspace.expanduser().resolve()
        project_workspace = workspace.expanduser().resolve() if workspace else agent_workspace
        skills_summary = SkillsLoader(
            self.workspace,
            disabled_skills=self.disabled_skills,
        ).build_skills_summary(workspace=project_workspace)
        history_log = (
            str(agent_workspace / "memory" / "history.jsonl")
            if agent_workspace != project_workspace
            else "memory/history.jsonl"
        )
        return render_template(
            "agent/subagent_system.md",
            workspace=str(project_workspace),
            agent_workspace=str(agent_workspace),
            history_log=history_log,
            skills_summary=skills_summary or "",
        )

    async def cancel_by_session(self, session_key: str) -> int:
        """Cancel all subagents for the given session. Returns count cancelled."""
        tasks = [self._running_tasks[tid] for tid in self._session_tasks.get(session_key, [])
                 if tid in self._running_tasks and not self._running_tasks[tid].done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self._exec_session_manager.terminate_by_owner(session_key)
        return len(tasks)

    async def close(self) -> None:
        """Cancel running subagents and close their shared exec sessions."""
        tasks = [task for task in self._running_tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self._exec_session_manager.close_all()

    def get_running_count(self) -> int:
        """Return the number of currently running subagents."""
        return len(self._running_tasks)

    def get_running_count_by_session(self, session_key: str) -> int:
        """Return the number of currently running subagents for a session."""
        tids = self._session_tasks.get(session_key, set())
        return sum(
            1 for tid in tids
            if tid in self._running_tasks and not self._running_tasks[tid].done()
        )
