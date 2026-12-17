"""Execution of ``work_task`` cron jobs (Ziggy-local, MIT-1010).

A ``work_task`` job creates a durable Work task and then runs its prompt in a
**dedicated** ``cron:<job_id>`` session.  The job is still session-bound in the
upstream sense -- ``payload.session_key`` names the session it was created from
and is recorded on the Work row -- but execution deliberately does not happen
inside that session: a scheduled run can take tens of minutes, and running it in
the owner's live chat would serialize against interactive turns and inject
scheduled history into the conversation.

Routing that the pre-0.3.0 payload carried in ``channel_meta`` (``work_chat_id``,
``work_title``, ``work_plan_task_id``, ``work_deliverable``) is read from
``payload.origin_metadata`` after ``_normalize_agent_turn_job`` migrates it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Protocol

from loguru import logger

from nanobot.agent.tools.read_only import READ_ONLY_META_KEY, read_only_value
from nanobot.cron.types import CronJob
from nanobot.work.context import reset_work_context, set_work_context

if TYPE_CHECKING:  # pragma: no cover - typing only
    from pathlib import Path

    from nanobot.work.store import WorkStore

WORK_TASK_META_TASK_ID = "work_task_id"
WORK_TASK_META_MODE = "work_mode"
WORK_TASK_META_CRON_JOB_ID = "cron_job_id"
WORK_TASK_META_READ_ONLY = READ_ONLY_META_KEY
WORK_TASK_ROUTING_READ_ONLY = "work_read_only"


class WorkCronAgent(Protocol):
    """The slice of ``AgentLoop`` a ``work_task`` run needs."""

    work_store: WorkStore
    workspace: Path
    model: str

    async def process_direct(self, content: str, **kwargs: Any) -> Any: ...


def work_routing(job: CronJob) -> dict[str, Any]:
    """Return the ``work_*`` routing hints for *job*, whichever field holds them.

    Reads ``origin_metadata`` first (post-migration shape) and falls back to the
    legacy ``channel_meta`` so a store written by the 0.2.x runtime still works
    before it has been normalized and saved back.
    """
    payload = job.payload
    merged: dict[str, Any] = {}
    merged.update(payload.channel_meta or {})
    merged.update(payload.origin_metadata or {})
    return merged


def work_session_key(job: CronJob) -> str:
    """The dedicated execution session for *job*. Never the bound session."""
    return f"cron:{job.id}"


def _plan_task_id(routing: dict[str, Any]) -> str | None:
    value = routing.get("work_plan_task_id")
    return value if isinstance(value, str) and value.startswith("work_") else None


def _work_skill_loader(agent: WorkCronAgent) -> Any:
    """The skill resolver a scheduled run validates and scopes itself with.

    Prefers the agent loop's configured loader (which honors
    ``disabled_skills``) so a disabled skill resolves as unknown, and falls
    back to a fresh loader for test doubles that carry no ``context``.
    """
    from nanobot.agent.skills import SkillsLoader

    context = getattr(agent, "context", None)
    loader = getattr(context, "skills", None) if context is not None else None
    if loader is not None:
        return loader
    return SkillsLoader(agent.workspace)


async def _fail_missing_skill(
    store: WorkStore,
    job: CronJob,
    plan_task_id: str | None,
    skill: str,
    model: str,
    reason: str,
) -> None:
    """Mark the scheduled run failed, naming the skill, before any turn.

    A Work row is created first so the failure is visible in the Work app and
    the scheduler's plan task records why nothing ran. No model call happens:
    the caller returns before ``process_direct``.
    """
    from nanobot.work.context import reset_work_context, set_work_context

    task = await store.run_io(
        store.create_task,
        session_key=work_session_key(job),
        chat_id=str(
            work_routing(job).get("work_chat_id")
            or job.payload.origin_chat_id
            or job.payload.to
            or f"scheduled:{job.id}"
        ),
        content=job.payload.message,
        mode="scheduled",
        title=str(work_routing(job).get("work_title") or job.name or "Scheduled work"),
        model=model,
        skill=skill,
    )
    task_id = str(task["task_id"])
    logger.warning(
        "Cron: job '{}' names skill '{}' which cannot run ({}); the run fails",
        job.name,
        skill,
        reason,
    )
    tokens = set_work_context(store=store, task_id=task_id, workspace=None)
    try:
        await store.run_io(
            store.update_status,
            task_id,
            "failed",
            error=f"Scheduled work failed: skill '{skill}' cannot run ({reason})",
        )
    finally:
        reset_work_context(tokens)
    if plan_task_id:
        await store.run_io(
            store.append_event,
            plan_task_id,
            "scheduled_run.failed",
            {
                "cron_job_id": job.id,
                "run_task_id": task_id,
                "error_type": "SkillUnavailable",
            },
            actor="scheduler",
        )


async def run_work_task_cron_job(
    job: CronJob,
    *,
    agent: WorkCronAgent,
    deliver: Callable[[Any], Awaitable[None]] | None = None,
) -> str | None:
    """Create the Work task for *job*, run it, deliver it, and record the status.

    ``deliver`` publishes the response to the originating channel. It is not
    optional in practice: all four owner jobs are ``deliver: false`` at the cron
    layer and ``process_direct`` does not publish, so without it a scheduled run
    burns tokens, writes a Work row, and posts nothing.
    """
    store = agent.work_store
    routing = work_routing(job)
    session_key = work_session_key(job)
    chat_id = str(
        routing.get("work_chat_id")
        or job.payload.origin_chat_id
        or job.payload.to
        or f"scheduled:{job.id}"
    )
    channel = job.payload.origin_channel or job.payload.channel or "websocket"
    title = str(routing.get("work_title") or job.name or "Scheduled work")
    plan_task_id = _plan_task_id(routing)
    read_only = read_only_value(routing.get(WORK_TASK_ROUTING_READ_ONLY, False))
    # MIT-1827: a job created for a skill runs scoped to that skill's
    # ``allowed-tools`` list, with the skill content injected the way an
    # explicit ``$skill`` invocation injects it.
    skill = job.payload.skill
    skill = skill.strip() if isinstance(skill, str) and skill.strip() else None

    # MIT-1827 (PR review): a job naming a skill that is gone, disabled, or
    # unreadable fails the run *before* any model call. Running unscoped was
    # the one outcome that could silently hand a scoped pipeline the full
    # registry; a failed Work row naming the skill is visible instead.
    if skill is not None:
        from nanobot.agent.tools.allowed_tools import AllowedToolsError

        loader = _work_skill_loader(agent)
        try:
            skill_resolves = loader.skill_exists(skill)
            # ``skill_exists`` only walks the directory and never parses
            # frontmatter; probe the turn metadata so a skill with a malformed
            # allowed-tools field fails here -- before the task row and before
            # any model call -- rather than surfacing mid-turn.
            loader.build_skill_turn_metadata(skill)
        except AllowedToolsError as exc:
            await _fail_missing_skill(store, job, plan_task_id, skill, agent.model, str(exc))
            return None
        if not skill_resolves:
            await _fail_missing_skill(
                store,
                job,
                plan_task_id,
                skill,
                agent.model,
                f"skill '{skill}' is not installed or is disabled",
            )
            return None

    task = await store.run_io(
        store.create_task,
        session_key=session_key,
        chat_id=chat_id,
        content=job.payload.message,
        mode="scheduled",
        title=title,
        model=agent.model,
        read_only=read_only,
        skill=skill,
    )
    task_id = str(task["task_id"])
    logger.info(
        "Cron: created scheduled Work task {} for job '{}' ({}) bound to {}",
        task_id,
        job.name,
        job.id,
        job.payload.session_key,
    )
    if plan_task_id:
        await store.run_io(
            store.append_event,
            plan_task_id,
            "scheduled_run.created",
            {
                "cron_job_id": job.id,
                "run_task_id": task_id,
                "title": title,
                "bound_session_key": job.payload.session_key,
            },
            actor="scheduler",
        )

    async def _silent(*_args: Any, **_kwargs: Any) -> None:
        return None

    tokens = set_work_context(
        store=store,
        task_id=task_id,
        workspace=agent.workspace,
    )
    try:
        turn_metadata: dict[str, Any] = {
            WORK_TASK_META_TASK_ID: task_id,
            WORK_TASK_META_MODE: "scheduled",
            WORK_TASK_META_CRON_JOB_ID: job.id,
        }
        if read_only_value(task.get("read_only", False)):
            turn_metadata[WORK_TASK_META_READ_ONLY] = True
        if skill:
            turn_metadata.update(_work_skill_loader(agent).build_skill_turn_metadata(skill))
        response = await agent.process_direct(
            job.payload.message,
            session_key=session_key,
            channel=channel,
            chat_id=chat_id,
            metadata=turn_metadata,
            on_progress=_silent,
        )
    except asyncio.CancelledError:
        await store.run_io(
            store.update_status,
            task_id,
            "interrupted",
            error="Scheduled work was interrupted.",
        )
        if plan_task_id:
            await store.run_io(
                store.append_event,
                plan_task_id,
                "scheduled_run.interrupted",
                {"cron_job_id": job.id, "run_task_id": task_id},
                actor="scheduler",
            )
        raise
    except Exception as exc:
        logger.exception("Scheduled Work task {} failed", task_id)
        await store.run_io(
            store.update_status,
            task_id,
            "failed",
            error=f"Scheduled work failed: {type(exc).__name__}",
        )
        if plan_task_id:
            await store.run_io(
                store.append_event,
                plan_task_id,
                "scheduled_run.failed",
                {
                    "cron_job_id": job.id,
                    "run_task_id": task_id,
                    "error_type": type(exc).__name__,
                },
                actor="scheduler",
            )
        raise
    finally:
        reset_work_context(tokens)

    # Deliver before recording terminal status, mirroring the snapshot: the
    # owner sees the digest even if the bookkeeping write below fails.
    if response is not None and deliver is not None and channel == "websocket":
        await deliver(response)

    content = response.content if response is not None else None
    await store.run_io(
        store.update_status,
        task_id,
        "succeeded",
        result_summary=(content or "")[:2000] or None,
    )
    if plan_task_id:
        await store.run_io(
            store.append_event,
            plan_task_id,
            "scheduled_run.completed",
            {"cron_job_id": job.id, "run_task_id": task_id},
            actor="scheduler",
        )
        if job.delete_after_run:
            await store.run_io(
                store.update_status,
                plan_task_id,
                "succeeded",
                result_summary=f"One-time scheduled work ran as {task_id}.",
            )
    return content
