"""Cancel a schedule's plan task when its cron job is removed (Ziggy-local).

Before SR-24, ``schedule_work`` wrote two things for each schedule: a
``work_task`` cron job and a ``scheduled_plan`` Work task that the job names in
its ``work_plan_task_id`` routing hint. ziggy-work mirrors that plan task as the
schedule's row in Inbox and Automations.

Removing the job (``cron`` action ``remove``) never touched the plan, so the
plan stayed ``scheduled`` forever and ziggy-work kept showing a canceled
schedule as Scheduled, under Ongoing, once per edit (MIT-2299).

Only an explicit removal cancels a plan: the removed job is in hand and names
its plan. The absence of a job is never taken as evidence of removal (a
missing, quarantined or partly parsed cron store looks the same). Nothing is
deleted; the plan moves to ``cancelled`` with a ``schedule.removed`` event and
ziggy-work's reconciler mirrors that state.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from nanobot.cron.types import CronJob
from nanobot.cron.work_runner import work_routing

if TYPE_CHECKING:  # pragma: no cover - typing only
    from nanobot.work.store import WorkStore

PLAN_MODE = "scheduled_plan"
CANCELED_PLAN_SUMMARY = "Canceled. Its schedule was removed, so it has no future runs."
ZIGGY_WORK_COPY_PREFIX = "Scheduled in ziggy-work:"
# A plan waits in "scheduled"; the other open states are listed so a plan that
# somehow left "scheduled" without finishing is still corrected.
_OPEN_PLAN_STATUSES = ("scheduled", "queued", "running", "waiting")


def plan_task_id_for_job(job: CronJob) -> str | None:
    """The plan task a ``work_task`` job names, or ``None``.

    ``work_routing`` reads both the post-migration ``origin_metadata`` and the
    legacy ``channel_meta``.
    """
    if job.payload.kind != "work_task":
        return None
    value = work_routing(job).get("work_plan_task_id")
    return value if isinstance(value, str) and value.startswith("work_") else None


def _is_ziggy_work_copy(task: dict[str, Any]) -> bool:
    # MIT-2272 copies of ziggy-work schedules never had a cron job. ziggy-work's
    # reconciler recognises them by this summary prefix and never imports
    # them; rewriting the summary would make them importable.
    return str(task.get("result_summary") or "").startswith(ZIGGY_WORK_COPY_PREFIX)


def cancel_plan_for_removed_job(
    store: WorkStore, removed: CronJob, remaining: Iterable[CronJob]
) -> str | None:
    """Cancel *removed*'s plan task unless another remaining job still names it.

    Returns the cancelled plan task id, or ``None`` when nothing changed.
    """
    plan_id = plan_task_id_for_job(removed)
    if plan_id is None or any(plan_task_id_for_job(job) == plan_id for job in remaining):
        return None
    task = store.get_task(plan_id)
    if (
        task is None
        or task.get("mode") != PLAN_MODE
        or task.get("status") not in _OPEN_PLAN_STATUSES
        or _is_ziggy_work_copy(task)
    ):
        return None
    store.append_event(
        plan_id,
        "schedule.removed",
        {"cron_job_id": removed.id, "reason": "job_removed"},
        actor="scheduler",
    )
    if store.update_status(plan_id, "cancelled", result_summary=CANCELED_PLAN_SUMMARY) is None:
        return None
    return plan_id
