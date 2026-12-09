"""Keep runtime-local schedule plans in step with the cron store (Ziggy-local).

Before SR-24, ``schedule_work`` wrote two things for each schedule: a
``work_task`` cron job and a ``scheduled_plan`` Work task that the job names in
its ``work_plan_task_id`` routing hint. ziggy-work mirrors that plan task as the
schedule's row in Inbox and Automations.

Removing the job (``cron`` action ``remove``, or a one-time job deleted after
its run) never touched the plan, so the plan stayed ``scheduled`` forever and
ziggy-work kept showing a canceled schedule as Scheduled, under Ongoing, once
per edit (MIT-2299). The functions here cancel such plans:

* :func:`cancel_plan_for_removed_job` runs right after a job is removed;
* :func:`cancel_orphaned_plan_tasks` runs once at gateway startup and corrects
  plans whose job disappeared earlier.

The cron store is the source of truth: a plan is orphaned only when no job in
the store, enabled or disabled, names it. Nothing is deleted; the plan moves to
``cancelled`` with a ``schedule.removed`` event, and ziggy-work's reconciler
mirrors that state.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from loguru import logger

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
_PAGE = 200


def plan_task_id_for_job(job: CronJob) -> str | None:
    """The plan task a ``work_task`` job names, or ``None``."""
    if job.payload.kind != "work_task":
        return None
    value = work_routing(job).get("work_plan_task_id")
    return value if isinstance(value, str) and value.startswith("work_") else None


def _referenced_plan_ids(jobs: Iterable[CronJob]) -> set[str]:
    return {plan for job in jobs if (plan := plan_task_id_for_job(job)) is not None}


def _is_ziggy_work_copy(task: dict) -> bool:
    # MIT-2272 copies of ziggy-work schedules never had a cron job. ziggy-work's
    # reconciler recognises them by this summary prefix and never imports
    # them; rewriting the summary would make them importable.
    return str(task.get("result_summary") or "").startswith(ZIGGY_WORK_COPY_PREFIX)


def _cancel_plan(store: WorkStore, task_id: str, *, cron_job_id: str | None, reason: str) -> bool:
    task = store.get_task(task_id)
    if (
        task is None
        or task.get("mode") != PLAN_MODE
        or task.get("status") not in _OPEN_PLAN_STATUSES
        or _is_ziggy_work_copy(task)
    ):
        return False
    store.append_event(
        task_id,
        "schedule.removed",
        {"cron_job_id": cron_job_id, "reason": reason},
        actor="scheduler",
    )
    return (
        store.update_status(task_id, "cancelled", result_summary=CANCELED_PLAN_SUMMARY) is not None
    )


def cancel_plan_for_removed_job(
    store: WorkStore, removed: CronJob, remaining: Iterable[CronJob]
) -> str | None:
    """Cancel *removed*'s plan task unless another remaining job still names it.

    Returns the cancelled plan task id, or ``None`` when nothing changed.
    """
    plan_id = plan_task_id_for_job(removed)
    if plan_id is None or plan_id in _referenced_plan_ids(remaining):
        return None
    if _cancel_plan(store, plan_id, cron_job_id=removed.id, reason="job_removed"):
        return plan_id
    return None


def _open_plan_ids(store: WorkStore) -> list[str]:
    ids: list[str] = []
    for status in _OPEN_PLAN_STATUSES:
        after: str | None = None
        while True:
            page = store.list_tasks(
                limit=_PAGE, status=status, after_task_id=after, order_by_task_id=True
            )
            ids.extend(task["task_id"] for task in page if task.get("mode") == PLAN_MODE)
            if len(page) < _PAGE:
                break
            after = page[-1]["task_id"]
    return ids


def cancel_orphaned_plan_tasks(store: WorkStore, jobs: list[CronJob]) -> list[str]:
    """Cancel every open plan task that no job in *jobs* names.

    *jobs* must be the whole cron store, disabled jobs included. An empty list
    is treated as "store not readable" and changes nothing: a loaded store
    always holds the protected system jobs, and cancelling every plan because
    of a missing file would wrongly cancel live schedules.
    """
    if not jobs:
        logger.warning("Work plans: cron store is empty; skipping the orphaned-plan sweep")
        return []
    referenced = _referenced_plan_ids(jobs)
    cancelled = [
        task_id
        for task_id in _open_plan_ids(store)
        if task_id not in referenced
        and _cancel_plan(store, task_id, cron_job_id=None, reason="job_missing")
    ]
    return cancelled
