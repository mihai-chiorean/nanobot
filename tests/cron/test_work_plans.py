"""MIT-2299: a removed ``work_task`` job's plan task must not stay Scheduled.

ziggy-work mirrors each runtime plan task as the schedule's Inbox/Automations
row. Before this fix, ``cron remove`` deleted the job and left the plan
``scheduled`` forever, so a reminder edited from 10 to 11 AM and then canceled
showed twice under Ongoing, both Scheduled.
"""

from __future__ import annotations

from pathlib import Path

from nanobot.agent.tools.cron import CronTool
from nanobot.cron.service import CronService
from nanobot.cron.types import CronJob, CronPayload, CronSchedule
from nanobot.cron.work_plans import CANCELED_PLAN_SUMMARY, cancel_plan_for_removed_job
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


def test_removing_a_legacy_job_reads_its_channel_meta_linkage(tmp_path: Path) -> None:
    """Pre-0.3.0 jobs carry ``work_plan_task_id`` in ``channel_meta`` only."""
    store = _store(tmp_path)
    plan = _plan(store)
    legacy = CronJob(
        id="legacy01",
        name="Legacy digest",
        schedule=CronSchedule(kind="cron", expr="0 15 * * *", tz="UTC"),
        payload=CronPayload(
            kind="work_task",
            message="Digest.",
            channel_meta={"work_plan_task_id": plan},
            origin_metadata={"work_title": "Digest"},
        ),
    )

    assert cancel_plan_for_removed_job(store, legacy, []) == plan
    assert store.get_task(plan)["status"] == "cancelled"


def test_removal_never_touches_a_ziggy_work_copy_or_a_non_plan_task(tmp_path: Path) -> None:
    store, cron = _store(tmp_path), _cron(tmp_path)
    tool = CronTool(cron, work_store=store)
    copy = _plan(store, "ziggy-work copy")
    store.update_status(copy, "scheduled", result_summary="Scheduled in ziggy-work: schedule_x")
    background = store.create_task(chat_id="chat-1", content="Not a plan", status="scheduled")[
        "task_id"
    ]

    for task_id in (copy, background):
        job = _work_job(cron, task_id)
        assert tool._remove_job(job.id) == f"Removed job {job.id}"
        assert store.get_task(task_id)["status"] == "scheduled"


def test_removing_a_job_whose_plan_already_finished_changes_nothing(tmp_path: Path) -> None:
    store, cron = _store(tmp_path), _cron(tmp_path)
    plan = _plan(store)
    store.update_status(plan, "succeeded", result_summary="One-time scheduled work ran as work_x.")
    job = _work_job(cron, plan)

    assert CronTool(cron, work_store=store)._remove_job(job.id) == f"Removed job {job.id}"
    assert store.get_task(plan)["status"] == "succeeded"
