"""MIT-2299: a removed ``work_task`` job's plan task must not stay Scheduled.

ziggy-work mirrors each runtime plan task as the schedule's Inbox/Automations
row. Before this fix, ``cron remove`` deleted the job and left the plan
``scheduled`` forever, so a reminder edited from 10 to 11 AM and then canceled
showed twice under Ongoing, both Scheduled.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from nanobot.agent.tools.cron import CronTool
from nanobot.cli.gateway_runtime import _cancel_orphaned_work_plans
from nanobot.cron.service import CronService
from nanobot.cron.types import CronJob, CronSchedule
from nanobot.cron.work_plans import (
    CANCELED_PLAN_SUMMARY,
    cancel_orphaned_plan_tasks,
)
from nanobot.work.store import WorkStore

FUTURE_MS = 4_102_444_800_000  # 2100-01-01


def _store(tmp_path: Path) -> WorkStore:
    return WorkStore(tmp_path / "workspace")


def _cron(tmp_path: Path) -> CronService:
    return CronService(tmp_path / "cron" / "jobs.json")


def _plan(store: WorkStore, title: str = "Ziggy QA reschedule check") -> str:
    task = store.create_task(
        chat_id="chat-1",
        content=f"Plan for {title}",
        mode="scheduled_plan",
        title=title,
        status="scheduled",
    )
    return task["task_id"]


def _work_job(cron: CronService, plan_id: str, *, at_ms: int = FUTURE_MS) -> CronJob:
    return cron.add_job(
        name="Ziggy QA reschedule check",
        schedule=CronSchedule(kind="at", at_ms=at_ms),
        message="Remind me.",
        delete_after_run=True,
        session_key="websocket:chat-1",
        origin_channel="websocket",
        origin_chat_id="chat-1",
        origin_metadata={"work_plan_task_id": plan_id, "work_title": "Ziggy QA reschedule check"},
        payload_kind="work_task",
    )


def _event_types(store: WorkStore, task_id: str) -> list[str]:
    return [event["type"] for event in store.list_events(task_id)]


def test_edit_then_cancel_leaves_no_open_plan(tmp_path: Path) -> None:
    """The reviewed sequence: 10 AM job, moved to 11 AM (new job), then canceled."""
    store, cron = _store(tmp_path), _cron(tmp_path)
    tool = CronTool(cron, work_store=store)
    ten = _plan(store)
    ten_job = _work_job(cron, ten, at_ms=FUTURE_MS)
    eleven = _plan(store)
    eleven_job = _work_job(cron, eleven, at_ms=FUTURE_MS + 3_600_000)

    edit = tool._remove_job(ten_job.id)  # the "edit" removes the original job
    cancel = tool._remove_job(eleven_job.id)

    assert "Work item is now canceled" in edit
    assert "Work item is now canceled" in cancel
    for plan in (ten, eleven):
        task = store.get_task(plan)
        assert task is not None
        assert task["status"] == "cancelled"
        assert task["result_summary"] == CANCELED_PLAN_SUMMARY
        assert "schedule.removed" in _event_types(store, plan)
    assert cron.list_jobs(include_disabled=True) == []


def test_removing_a_plain_reminder_touches_no_work_task(tmp_path: Path) -> None:
    store, cron = _store(tmp_path), _cron(tmp_path)
    tool = CronTool(cron, work_store=store)
    plan = _plan(store)
    job = cron.add_job(
        name="stretch",
        schedule=CronSchedule(kind="at", at_ms=FUTURE_MS),
        message="Stretch.",
        session_key="websocket:chat-1",
        origin_channel="websocket",
        origin_chat_id="chat-1",
    )

    assert tool._remove_job(job.id) == f"Removed job {job.id}"
    task = store.get_task(plan)
    assert task is not None and task["status"] == "scheduled"


def test_remove_without_work_store_still_removes(tmp_path: Path) -> None:
    store, cron = _store(tmp_path), _cron(tmp_path)
    plan = _plan(store)
    job = _work_job(cron, plan)

    assert CronTool(cron)._remove_job(job.id) == f"Removed job {job.id}"
    task = store.get_task(plan)
    assert task is not None and task["status"] == "scheduled"


def test_plan_still_named_by_another_job_stays_scheduled(tmp_path: Path) -> None:
    store, cron = _store(tmp_path), _cron(tmp_path)
    plan = _plan(store)
    first = _work_job(cron, plan)
    _work_job(cron, plan, at_ms=FUTURE_MS + 60_000)

    assert CronTool(cron, work_store=store)._remove_job(first.id) == f"Removed job {first.id}"
    task = store.get_task(plan)
    assert task is not None and task["status"] == "scheduled"


def test_sweep_cancels_only_plans_without_a_job(tmp_path: Path) -> None:
    store, cron = _store(tmp_path), _cron(tmp_path)
    live = _plan(store, "Daily digest")
    _work_job(cron, live)
    paused = _plan(store, "Paused digest")
    paused_job = _work_job(cron, paused, at_ms=FUTURE_MS + 1)
    cron.enable_job(paused_job.id, enabled=False)
    orphan = _plan(store, "Removed reminder")
    finished = _plan(store, "Ran once")
    store.update_status(finished, "succeeded", result_summary="One-time scheduled work ran.")
    copy = _plan(store, "ziggy-work copy")
    store.update_status(copy, "scheduled", result_summary="Scheduled in ziggy-work: schedule_x")
    background = store.create_task(chat_id="chat-1", content="Not a plan", status="scheduled")

    cancelled = cancel_orphaned_plan_tasks(store, cron.list_jobs(include_disabled=True))

    assert cancelled == [orphan]
    statuses = {
        task_id: store.get_task(task_id)["status"]
        for task_id in (live, paused, orphan, finished, copy, background["task_id"])
    }
    assert statuses == {
        live: "scheduled",
        paused: "scheduled",
        orphan: "cancelled",
        finished: "succeeded",
        copy: "scheduled",
        background["task_id"]: "scheduled",
    }
    assert "schedule.removed" in _event_types(store, orphan)
    # A second sweep changes nothing.
    assert cancel_orphaned_plan_tasks(store, cron.list_jobs(include_disabled=True)) == []


def test_sweep_with_an_empty_cron_store_changes_nothing(tmp_path: Path) -> None:
    store = _store(tmp_path)
    plan = _plan(store)

    assert cancel_orphaned_plan_tasks(store, []) == []
    assert store.get_task(plan)["status"] == "scheduled"


def test_sweep_pages_past_one_listing_page(tmp_path: Path) -> None:
    store, cron = _store(tmp_path), _cron(tmp_path)
    live = _plan(store, "Live")
    _work_job(cron, live)
    orphans = {_plan(store, f"Old {index}") for index in range(205)}

    cancelled = cancel_orphaned_plan_tasks(store, cron.list_jobs(include_disabled=True))

    assert set(cancelled) == orphans
    assert store.get_task(live)["status"] == "scheduled"


def test_gateway_startup_sweep(tmp_path: Path) -> None:
    store, cron = _store(tmp_path), _cron(tmp_path)
    live = _plan(store, "Live")
    _work_job(cron, live)
    orphan = _plan(store, "Removed")

    assert asyncio.run(_cancel_orphaned_work_plans(SimpleNamespace(work_store=store), cron)) == 1
    assert store.get_task(orphan)["status"] == "cancelled"
    assert store.get_task(live)["status"] == "scheduled"


@pytest.mark.parametrize("failure", [RuntimeError("store unreadable"), ValueError("bad")])
def test_gateway_startup_sweep_never_blocks_startup(tmp_path: Path, failure: Exception) -> None:
    class BrokenCron:
        def list_jobs(self, include_disabled: bool = False) -> list[CronJob]:
            raise failure

    store = _store(tmp_path)
    plan = _plan(store)

    assert (
        asyncio.run(_cancel_orphaned_work_plans(SimpleNamespace(work_store=store), BrokenCron()))
        == 0
    )
    assert store.get_task(plan)["status"] == "scheduled"


def test_gateway_startup_sweep_without_a_work_store_is_a_no_op(tmp_path: Path) -> None:
    assert asyncio.run(_cancel_orphaned_work_plans(SimpleNamespace(), _cron(tmp_path))) == 0
