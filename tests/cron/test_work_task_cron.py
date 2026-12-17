"""Ziggy-local (MIT-1010): ``work_task`` cron kind and tolerant job loading.

Regression cover for the 0.3.0 cutover:

* the four owner ``work_task`` jobs survive a store round-trip, migrate to the
  session-bound shape, schedule, and fire;
* one malformed entry in ``jobs.json`` is quarantined instead of taking the
  whole gateway down, while a genuinely unparseable file still hard-fails.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from nanobot.cron.service import CronService
from nanobot.cron.session_turns import is_bound_cron_job
from nanobot.cron.types import CronJob, CronPayload, CronRunFailedError, CronSchedule
from nanobot.cron.work_runner import (
    run_work_task_cron_job,
    work_routing,
    work_session_key,
)

# The four owner jobs as they exist on spark-094a, trimmed to the fields the
# scheduler reads.  Shapes captured 2026-09-15 from
# ~/.nanobot/workspace/cron/jobs.json (read-only).
OWNER_WORK_JOBS: list[dict[str, Any]] = [
    {
        "id": "cbc6a67c",
        "name": "Daily backend health & upstream updates digest",
        "enabled": True,
        "schedule": {"kind": "cron", "expr": "16 19 * * *", "tz": "UTC"},
        "payload": {
            "kind": "work_task",
            "message": "Create a daily backend health digest.",
            "deliver": False,
            "channel": "websocket",
            "to": "bbed5fcf-25b6-44e1-ad52-ba5f489dac34",
            "channelMeta": {
                "remote": ["127.0.0.1", 37962],
                "_scope": "owner",
                "_wants_stream": True,
                "work_scope": "owner",
                "work_title": "Daily backend health & upstream updates digest",
                "work_chat_id": "bbed5fcf-25b6-44e1-ad52-ba5f489dac34",
                "work_plan_task_id": "work_d52a3a497f664e5fb329322cecc796d4",
                "work_deliverable": "markdown_digest",
            },
            "sessionKey": "websocket:bbed5fcf-25b6-44e1-ad52-ba5f489dac34",
        },
        "createdAtMs": 1787598960000,
        "updatedAtMs": 1789499760000,
        "deleteAfterRun": False,
    },
    {
        "id": "2ccb6d82",
        "name": "Weekly Acquire.com Deal Analysis",
        "enabled": True,
        "schedule": {"kind": "cron", "expr": "0 10 * * 1", "tz": "Pacific/Auckland"},
        "payload": {
            "kind": "work_task",
            "message": "You are analyzing Acquire.com business listings.",
            "deliver": False,
            "channel": "websocket",
            "to": "D29F9818-D757-4545-A8EF-C43ECC05B3C4",
            "channelMeta": {
                "remote": ["100.86.74.94", 44202],
                "_wants_stream": True,
                "work_title": "Weekly Acquire.com Deal Analysis",
                "work_chat_id": "D29F9818-D757-4545-A8EF-C43ECC05B3C4",
                "work_plan_task_id": "work_d11a273b839b4afaba5768821a80a8ef",
                "work_deliverable": "markdown_digest",
            },
            "sessionKey": "websocket:D29F9818-D757-4545-A8EF-C43ECC05B3C4",
        },
        "createdAtMs": 1785103200000,
        "updatedAtMs": 1789336800000,
        "deleteAfterRun": False,
    },
    {
        "id": "e971284f",
        "name": "Daily Newsletter Digest with App Update",
        "enabled": True,
        "schedule": {"kind": "cron", "expr": "0 15 * * *", "tz": "America/Los_Angeles"},
        "payload": {
            "kind": "work_task",
            "message": "DAILY NEWSLETTER DIGEST WORKFLOW",
            "deliver": False,
            "channel": "websocket",
            "to": "a519f4a3-d034-4836-a0ea-a7da3a99fde5",
            "channelMeta": {
                "_wants_stream": True,
                "client_message_id": "6cbeadb5-2fa4-4992-8eb6-36a5df57b9c9",
                "reasoning_profile": "auto",
                "remote": ["100.86.74.94", 35402],
                "work_title": "Daily Newsletter Digest with App Update",
                "work_chat_id": "a519f4a3-d034-4836-a0ea-a7da3a99fde5",
                "work_plan_task_id": "work_14df5cab30d542fa9acc7c3e0f1bd752",
                "work_deliverable": "curated_digest_in_work_app",
            },
            "sessionKey": "websocket:a519f4a3-d034-4836-a0ea-a7da3a99fde5",
        },
        "createdAtMs": 1787608800000,
        "updatedAtMs": 1789509600000,
        "deleteAfterRun": False,
    },
    {
        "id": "92d1142e",
        "name": "Daily Acquire.com Opportunity Digest + Briefs",
        "enabled": True,
        "schedule": {"kind": "cron", "expr": "30 18 * * *", "tz": "America/Los_Angeles"},
        "payload": {
            "kind": "work_task",
            "message": "Run the daily Acquire.com ingestion + brief pipeline.",
            "deliver": False,
            "channel": "websocket",
            "to": "chat_619ae8b697b6424187dfc9f7511b16d7",
            "channelMeta": {
                "_wants_stream": True,
                "client_message_id": "3eaa9d43-34d0-45cf-8d1e-34fa0376a138",
                "explicit_final_message": True,
                "reasoning_profile": "auto",
                "remote": ["100.86.74.94", 43838],
                "work_title": "Daily Acquire.com Opportunity Digest + Briefs",
                "work_chat_id": "chat_619ae8b697b6424187dfc9f7511b16d7",
                "work_plan_task_id": "work_bbff5c5e7508494dbc5f06241dc021ca",
                "work_deliverable": "report",
            },
            "sessionKey": "websocket:chat_619ae8b697b6424187dfc9f7511b16d7",
        },
        "createdAtMs": 1788831000000,
        "updatedAtMs": 1789435800000,
        "deleteAfterRun": False,
    },
]


def _write_store(path: Path, jobs: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "jobs": jobs}), encoding="utf-8")


# --------------------------------------------------------------------------
# Payload round-trip
# --------------------------------------------------------------------------


@pytest.mark.parametrize("raw", OWNER_WORK_JOBS, ids=lambda job: job["id"])
def test_owner_work_task_payload_round_trip(raw: dict[str, Any]) -> None:
    """Each owner job parses, keeps ``work_task``, and keeps its routing hints."""
    job = CronJob.from_store_dict(raw)

    assert job.payload.kind == "work_task"
    assert job.payload.session_key == raw["payload"]["sessionKey"]
    assert job.payload.channel_meta == raw["payload"]["channelMeta"]
    assert job.schedule.expr == raw["schedule"]["expr"]
    assert job.schedule.tz == raw["schedule"]["tz"]

    routing = work_routing(job)
    meta = raw["payload"]["channelMeta"]
    assert routing["work_chat_id"] == meta["work_chat_id"]
    assert routing["work_title"] == meta["work_title"]
    assert routing["work_plan_task_id"] == meta["work_plan_task_id"]
    assert routing["work_deliverable"] == meta["work_deliverable"]


@pytest.mark.parametrize("raw", OWNER_WORK_JOBS, ids=lambda job: job["id"])
def test_owner_work_task_jobs_migrate_to_bound_shape(tmp_path: Path, raw) -> None:
    """Loading migrates legacy delivery fields and leaves the job session-bound."""
    store_path = tmp_path / "cron" / "jobs.json"
    _write_store(store_path, [raw])

    service = CronService(store_path)
    loaded = service._load_jobs()
    assert loaded is not None
    jobs, _version = loaded
    (job,) = jobs

    assert job.payload.kind == "work_task"
    assert is_bound_cron_job(job), "work_task must satisfy the 0.3.0 binding contract"
    assert job.payload.session_key == raw["payload"]["sessionKey"]
    assert job.payload.origin_channel == "websocket"
    assert job.payload.origin_chat_id == raw["payload"]["to"]
    # Legacy delivery fields are cleared, but the work_* hints survive.
    assert job.payload.channel is None
    assert job.payload.to is None
    assert job.payload.channel_meta == {}
    routing = work_routing(job)
    assert routing["work_chat_id"] == raw["payload"]["channelMeta"]["work_chat_id"]

    # Execution never uses the bound session; it gets its own.
    assert work_session_key(job) == f"cron:{raw['id']}"
    assert work_session_key(job) != job.payload.session_key


def test_all_four_owner_work_jobs_remain_enabled(tmp_path: Path) -> None:
    """Regression for C4: none of the four is silently disabled at load."""
    store_path = tmp_path / "cron" / "jobs.json"
    _write_store(store_path, OWNER_WORK_JOBS)

    service = CronService(store_path)
    loaded = service._load_jobs()
    assert loaded is not None
    jobs, _ = loaded
    assert len(jobs) == 4
    assert all(job.enabled for job in jobs)
    assert all(job.payload.kind == "work_task" for job in jobs)
    assert all(is_bound_cron_job(job) for job in jobs)


# --------------------------------------------------------------------------
# Scheduling and firing
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_work_task_job_schedules_and_fires(tmp_path: Path) -> None:
    """A due ``work_task`` job reaches the executor instead of being skipped."""
    store_path = tmp_path / "cron" / "jobs.json"
    fired: list[CronJob] = []

    async def executor(job: CronJob) -> str:
        fired.append(job)
        return "ran"

    service = CronService(store_path, on_job=executor, max_sleep_ms=20)
    await service.start()
    try:
        job = service.add_job(
            name="scheduled work",
            schedule=CronSchedule(kind="every", every_ms=1000),
            message="do the thing",
            payload_kind="work_task",
            channel="websocket",
            to="chat-1",
            channel_meta={"work_chat_id": "chat-1", "work_title": "scheduled work"},
            session_key="websocket:chat-1",
        )
        assert job.payload.kind == "work_task"
        assert is_bound_cron_job(job)
        assert job.state.next_run_at_ms is not None

        # Make it due now and let the timer pick it up.
        job.state.next_run_at_ms = int(time.time() * 1000) - 1
        service._arm_timer()

        deadline = time.monotonic() + 3.0
        while not fired and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert fired, "work_task job never fired"
        assert fired[0].payload.kind == "work_task"
    finally:
        service.stop()


class _FakeResponse:
    def __init__(self, content: str) -> None:
        self.content = content


class _FakeWorkStore:
    def __init__(self) -> None:
        self.tasks: list[dict[str, Any]] = []
        self.events: list[tuple[str, str, dict[str, Any]]] = []
        self.statuses: list[tuple[str, str]] = []

    async def run_io(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def create_task(self, **kwargs: Any) -> dict[str, Any]:
        task = {"task_id": f"work_{len(self.tasks)}", **kwargs}
        self.tasks.append(task)
        return task

    def append_event(self, task_id: str, name: str, payload: dict[str, Any], **_: Any) -> None:
        self.events.append((task_id, name, payload))

    def update_status(self, task_id: str, status: str, **kwargs: Any) -> None:
        self.statuses.append((task_id, status))
        for task in self.tasks:
            if task["task_id"] == task_id and task.get("status") not in _TERMINAL:
                task["status"] = status
                task["error"] = kwargs.get("error")

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        return next((task for task in self.tasks if task["task_id"] == task_id), None)


_TERMINAL = {"succeeded", "failed", "cancelled", "interrupted"}


class _FakeAgent:
    def __init__(self, store: _FakeWorkStore, workspace: Path) -> None:
        self.work_store = store
        self.workspace = workspace
        self.model = "test-model"
        self.calls: list[dict[str, Any]] = []

    async def process_direct(self, content: str, **kwargs: Any):
        self.calls.append({"content": content, **kwargs})
        return _FakeResponse("digest body")


@pytest.mark.asyncio
async def test_work_task_runs_in_its_own_session(tmp_path: Path) -> None:
    """The run executes in ``cron:<job_id>``, not in the bound session."""
    job = CronJob.from_store_dict(OWNER_WORK_JOBS[0])
    store = _FakeWorkStore()
    agent = _FakeAgent(store, tmp_path)

    result = await run_work_task_cron_job(job, agent=agent)

    assert result == "digest body"
    (call,) = agent.calls
    assert call["session_key"] == "cron:cbc6a67c"
    assert call["session_key"] != job.payload.session_key
    assert call["chat_id"] == "bbed5fcf-25b6-44e1-ad52-ba5f489dac34"
    assert call["metadata"]["cron_job_id"] == "cbc6a67c"
    assert call["metadata"]["work_mode"] == "scheduled"
    assert call["metadata"]["work_task_id"] == store.tasks[0]["task_id"]

    # The plan task gets the scheduled-run breadcrumbs.
    names = [name for _task, name, _payload in store.events]
    assert "scheduled_run.created" in names
    assert "scheduled_run.completed" in names
    assert ("work_0", "succeeded") in store.statuses


@pytest.mark.asyncio
async def test_work_task_records_failure_on_the_task(tmp_path: Path) -> None:
    job = CronJob.from_store_dict(OWNER_WORK_JOBS[1])
    store = _FakeWorkStore()
    agent = _FakeAgent(store, tmp_path)

    async def boom(_content: str, **_kwargs: Any):
        raise RuntimeError("provider down")

    agent.process_direct = boom  # type: ignore[assignment]

    with pytest.raises(RuntimeError):
        await run_work_task_cron_job(job, agent=agent)

    assert ("work_0", "failed") in store.statuses
    assert any(name == "scheduled_run.failed" for _t, name, _p in store.events)


_LOOP_GUARD_ERROR = (
    "This run stopped after the same shell command returned identical output "
    "six times, despite recovery prompts.\n\nWhat was done: staged the inputs."
)


@pytest.mark.asyncio
async def test_a_turn_that_left_its_task_failed_is_reported_as_a_failed_run(
    tmp_path: Path,
) -> None:
    """The turn records ``failed`` itself and returns normally (loop guard, max
    iterations, model error). The runner must surface that, not report success."""
    job = CronJob.from_store_dict(OWNER_WORK_JOBS[3])
    store = _FakeWorkStore()
    agent = _FakeAgent(store, tmp_path)

    async def guarded(_content: str, **kwargs: Any):
        store.update_status(kwargs["metadata"]["work_task_id"], "failed", error=_LOOP_GUARD_ERROR)
        return _FakeResponse(_LOOP_GUARD_ERROR)

    agent.process_direct = guarded  # type: ignore[assignment]
    delivered: list[Any] = []

    async def _deliver(message: Any) -> None:
        delivered.append(message)

    with pytest.raises(CronRunFailedError) as caught:
        await run_work_task_cron_job(job, agent=agent, deliver=_deliver)

    assert str(caught.value) == "Work task work_0: run failed: repeated the same command"
    names = [name for _task, name, _payload in store.events]
    assert "scheduled_run.failed" in names
    assert "scheduled_run.completed" not in names
    assert store.get_task("work_0")["status"] == "failed"
    # The owner still sees the turn's own explanation.
    assert [m.content for m in delivered] == [_LOOP_GUARD_ERROR]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["interrupted", "cancelled"])
async def test_an_interrupted_or_cancelled_task_is_a_failed_run(
    tmp_path: Path, status: str
) -> None:
    job = CronJob.from_store_dict(OWNER_WORK_JOBS[0])
    store = _FakeWorkStore()
    agent = _FakeAgent(store, tmp_path)

    async def stopped(_content: str, **kwargs: Any):
        store.update_status(kwargs["metadata"]["work_task_id"], status)
        return None

    agent.process_direct = stopped  # type: ignore[assignment]

    with pytest.raises(CronRunFailedError, match=f"^Work task work_0: run {status}$"):
        await run_work_task_cron_job(job, agent=agent)


@pytest.mark.asyncio
async def test_a_failed_run_against_the_real_work_store(tmp_path: Path) -> None:
    from nanobot.work.store import WorkStore

    job = CronJob.from_store_dict(OWNER_WORK_JOBS[3])
    store = WorkStore(tmp_path)
    agent = _FakeAgent(store, tmp_path)  # type: ignore[arg-type]
    seen: list[str] = []

    async def stalled(_content: str, **kwargs: Any):
        task_id = kwargs["metadata"]["work_task_id"]
        seen.append(task_id)
        store.update_status(task_id, "running")
        store.update_status(
            task_id,
            "failed",
            error="Error calling LLM: stream stalled for more than 90 seconds",
        )
        return _FakeResponse("Error calling LLM: stream stalled for more than 90 seconds")

    agent.process_direct = stalled  # type: ignore[assignment]

    with pytest.raises(CronRunFailedError) as caught:
        await run_work_task_cron_job(job, agent=agent)
    assert str(caught.value).endswith(": run failed: model did not answer")
    (task_id,) = seen
    task = store.get_task(task_id)
    assert task is not None and task["status"] == "failed"


_PERSONAL_REPORT = (
    "Done: read the message from Jane Doe about account 4471 and drafted a reply.\n"
    "Remaining: send it."
)


class _FakeOutbound:
    def __init__(self, content: str, stop_reason: str | None) -> None:
        self.content = content
        self.metadata = {"_stop_reason": stop_reason} if stop_reason else {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "stop_reason", "expected"),
    [
        (_PERSONAL_REPORT, "max_iterations", "run failed: step limit reached"),
        (_PERSONAL_REPORT, None, "run failed"),
        (
            "This run reached its limit of 200 tool iterations without completing the task.",
            None,
            "run failed: step limit reached",
        ),
        (
            "I completed the tool steps but couldn't produce a final answer. Please try again.",
            None,
            "run failed: no final answer",
        ),
        (None, None, "run failed"),
        (
            # The failing-call guard's stop line (tool and site vary), then the
            # model's report.
            "This run stopped because a tool kept failing: `web_fetch` failed 15 "
            "times in a row for example.com, and was called again after being told "
            f"that site could not be read.\n\n{_PERSONAL_REPORT}",
            "incomplete_response",
            "run failed: a tool kept failing",
        ),
    ],
)
async def test_the_cron_failure_reason_never_copies_model_text(
    tmp_path: Path, error: str | None, stop_reason: str | None, expected: str
) -> None:
    """``Work.error`` can hold the model's own report; only a fixed class leaves it."""
    job = CronJob.from_store_dict(OWNER_WORK_JOBS[1])
    store = _FakeWorkStore()
    agent = _FakeAgent(store, tmp_path)

    async def failed(_content: str, **kwargs: Any):
        store.update_status(kwargs["metadata"]["work_task_id"], "failed", error=error)
        return _FakeOutbound(error or "", stop_reason)

    agent.process_direct = failed  # type: ignore[assignment]

    with pytest.raises(CronRunFailedError) as caught:
        await run_work_task_cron_job(job, agent=agent)

    assert str(caught.value) == f"Work task work_0: {expected}"
    for fragment in ("Jane", "4471", "Done:", "Remaining", "example.com"):
        assert fragment not in str(caught.value)


@pytest.mark.asyncio
async def test_cron_history_records_a_failed_run_as_an_error(tmp_path: Path) -> None:
    """``lastStatus``/``runHistory`` say ``error`` with the reason, not ``ok``."""

    async def executor(job: CronJob) -> str:
        raise CronRunFailedError("Work task work_9 failed: model stalled")

    service = CronService(tmp_path / "cron" / "jobs.json", on_job=executor)
    await service.start()
    try:
        job = service.add_job(
            name="scheduled work",
            schedule=CronSchedule(kind="every", every_ms=3_600_000),
            message="do the thing",
            payload_kind="work_task",
            channel="websocket",
            to="chat-1",
            channel_meta={"work_chat_id": "chat-1"},
            session_key="websocket:chat-1",
        )
        assert await service.run_job(job.id)
        stored = service.get_job(job.id)
        assert stored is not None
        assert stored.state.last_status == "error"
        assert stored.state.last_error == "Work task work_9 failed: model stalled"
        assert stored.state.run_history[-1].status == "error"
        assert stored.state.run_history[-1].error == "Work task work_9 failed: model stalled"
        assert stored.enabled  # a failed run never disables the job
    finally:
        service.stop()


# --------------------------------------------------------------------------
# Tolerant job loading (C6)
# --------------------------------------------------------------------------


def test_one_malformed_entry_is_quarantined_and_the_rest_load(tmp_path: Path) -> None:
    store_path = tmp_path / "cron" / "jobs.json"
    good = OWNER_WORK_JOBS[0]
    # Missing the required "name" key: CronJob.from_store_dict raises KeyError.
    bad = {"id": "broken", "schedule": {"kind": "every", "everyMs": 1000}}
    _write_store(store_path, [good, bad, OWNER_WORK_JOBS[1]])

    service = CronService(store_path)
    loaded = service._load_jobs()

    assert loaded is not None, "one bad entry must not fail the whole store"
    jobs, _version = loaded
    assert [job.id for job in jobs] == ["cbc6a67c", "2ccb6d82"]
    # The original file is untouched; the bad record is preserved beside it.
    assert store_path.exists()
    quarantine = list(store_path.parent.glob("jobs.json.quarantine-*.jsonl"))
    assert len(quarantine) == 1
    records = [json.loads(line) for line in quarantine[0].read_text().splitlines()]
    assert len(records) == 1
    assert records[0]["entry"]["id"] == "broken"
    assert "reason" in records[0]


def test_unparseable_store_still_hard_fails(tmp_path: Path) -> None:
    """Upstream's whole-file protection is preserved: garbage still returns None."""
    store_path = tmp_path / "cron" / "jobs.json"
    store_path.parent.mkdir(parents=True)
    store_path.write_text("{not json", encoding="utf-8")

    service = CronService(store_path)
    assert service._load_jobs() is None
    assert not store_path.exists()
    assert list(store_path.parent.glob("jobs.json.corrupt-*"))


def test_non_object_root_hard_fails(tmp_path: Path) -> None:
    store_path = tmp_path / "cron" / "jobs.json"
    store_path.parent.mkdir(parents=True)
    store_path.write_text('["not", "a", "store"]', encoding="utf-8")

    service = CronService(store_path)
    assert service._load_jobs() is None
    assert list(store_path.parent.glob("jobs.json.corrupt-*"))


@pytest.mark.asyncio
async def test_gateway_starts_with_a_malformed_entry(tmp_path: Path) -> None:
    """The quarantine path must let ``CronService.start`` succeed."""
    store_path = tmp_path / "cron" / "jobs.json"
    bad = {"id": "broken", "schedule": {"kind": "every", "everyMs": 1000}}
    _write_store(store_path, [OWNER_WORK_JOBS[2], bad])

    service = CronService(store_path)
    await service.start()
    try:
        ids = [job.id for job in service.list_jobs(include_disabled=True)]
        assert ids == ["e971284f"]
    finally:
        service.stop()


def test_cron_payload_kind_literal_includes_work_task() -> None:
    """Guard the Literal itself: a silent drop is how C4 happened."""
    payload = CronPayload.from_store_dict({"kind": "work_task", "message": "x"})
    assert payload.kind == "work_task"


# --------------------------------------------------------------------------
# Skill-scoped runs (MIT-1827)
# --------------------------------------------------------------------------


def _write_fare_watch_skill(workspace: Path) -> None:
    skill_dir = workspace / "skills" / "fare-watch"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: fare-watch\n"
        "description: Watch fares.\n"
        "allowed-tools: read_file message\n"
        "---\n"
        "\n"
        "Check the fare table and report.\n",
        encoding="utf-8",
    )


def _skill_job_entry() -> dict[str, Any]:
    entry = json.loads(json.dumps(OWNER_WORK_JOBS[3]))
    entry["payload"]["skill"] = "fare-watch"
    return entry


def test_cron_payload_skill_round_trips() -> None:
    job = CronJob.from_store_dict(_skill_job_entry())
    assert job.payload.skill == "fare-watch"
    # The store persists jobs via dataclasses.asdict; skill must survive it.
    from dataclasses import asdict

    assert asdict(job)["payload"]["skill"] == "fare-watch"

    plain = CronJob.from_store_dict(OWNER_WORK_JOBS[3])
    assert plain.payload.skill is None


@pytest.mark.asyncio
async def test_work_task_job_with_skill_scopes_the_run(tmp_path: Path) -> None:
    """``payload.skill`` reaches the run as the tool filter + content."""
    job = CronJob.from_store_dict(_skill_job_entry())
    store = _FakeWorkStore()
    agent = _FakeAgent(store, tmp_path)
    _write_fare_watch_skill(tmp_path)

    await run_work_task_cron_job(job, agent=agent)

    (call,) = agent.calls
    # Raw keys, not the module constants: the wire shape the registry reads.
    assert call["metadata"]["allowed_tools"] == ["message", "read_file"]
    [block] = call["metadata"]["_runtime_context_blocks"]
    assert block.source == "explicit_skills"
    assert "Check the fare table and report." in block.content
    assert "fare-watch" in block.content


@pytest.mark.asyncio
async def test_a_scheduled_run_naming_a_missing_skill_fails_before_any_model_call(
    tmp_path: Path,
) -> None:
    """A job whose skill is gone fails the run: a failed Work row naming the
    skill, a ``scheduled_run.failed`` event with ``SkillUnavailable``, and no
    ``process_direct`` -- the one outcome that silently handed a scoped
    pipeline the full registry must not exist."""
    job = CronJob.from_store_dict(_skill_job_entry())
    store = _FakeWorkStore()
    agent = _FakeAgent(store, tmp_path)  # no skill written at all

    result = await run_work_task_cron_job(job, agent=agent)

    assert result is None
    assert agent.calls == []  # no model call
    (task,) = store.tasks
    assert task["skill"] == "fare-watch"
    assert ("work_0", "failed") in store.statuses
    failures = [p for _t, name, p in store.events if name == "scheduled_run.failed"]
    assert failures and failures[0]["error_type"] == "SkillUnavailable"


@pytest.mark.asyncio
async def test_a_scheduled_run_naming_a_disabled_skill_fails_naming_it(
    tmp_path: Path,
) -> None:
    """The runner resolves skills through the agent's loader (which honors
    ``disabled_skills``), so a tenant-disabled skill cannot scope a run."""
    from nanobot.agent.skills import SkillsLoader

    job = CronJob.from_store_dict(_skill_job_entry())
    store = _FakeWorkStore()
    agent = _FakeAgent(store, tmp_path)
    _write_fare_watch_skill(tmp_path)
    agent.context = SimpleNamespace(
        skills=SkillsLoader(tmp_path, disabled_skills={"fare-watch"}),
    )

    result = await run_work_task_cron_job(job, agent=agent)

    assert result is None
    assert agent.calls == []
    (task,) = store.tasks
    assert task["skill"] == "fare-watch"
    assert ("work_0", "failed") in store.statuses
    failures = [p for _t, name, p in store.events if name == "scheduled_run.failed"]
    assert failures and failures[0]["error_type"] == "SkillUnavailable"


@pytest.mark.asyncio
async def test_a_scheduled_run_naming_a_broken_skill_fails_before_the_task_turn(
    tmp_path: Path,
) -> None:
    """Unparseable frontmatter fails the run before any model call: the
    skill's restriction is unreadable, so running unscoped is not an option."""
    job = CronJob.from_store_dict(_skill_job_entry())
    store = _FakeWorkStore()
    agent = _FakeAgent(store, tmp_path)
    skill_dir = tmp_path / "skills" / "fare-watch"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: fare-watch\ndescription: Watch fares.\n"
        "allowed-tools: [unclosed\n---\nbody",
        encoding="utf-8",
    )

    result = await run_work_task_cron_job(job, agent=agent)

    assert result is None
    assert agent.calls == []
    (task,) = store.tasks
    assert task["skill"] == "fare-watch"
    assert ("work_0", "failed") in store.statuses


@pytest.mark.asyncio
async def test_work_task_job_without_skill_is_unscoped(tmp_path: Path) -> None:
    job = CronJob.from_store_dict(OWNER_WORK_JOBS[3])
    store = _FakeWorkStore()
    agent = _FakeAgent(store, tmp_path)

    await run_work_task_cron_job(job, agent=agent)

    (call,) = agent.calls
    assert "allowed_tools" not in call["metadata"]
    assert "_runtime_context_blocks" not in call["metadata"]


@pytest.mark.asyncio
async def test_a_skill_deleted_between_the_precheck_and_admission_fails_the_run(
    tmp_path: Path,
) -> None:
    """Regression (PR review round two, MIT-1827 finding 1, cron side): the
    runner re-resolves the skill at the turn admission itself.

    The pre-check passes while the skill exists; awaited store operations
    (task creation) happen between the check and the admission, and the
    skill is gone by then. The run must fail closed -- the old path built
    the metadata again without re-checking and admitted an unscoped turn."""
    import shutil

    job = CronJob.from_store_dict(_skill_job_entry())

    class _DeletingStore(_FakeWorkStore):
        """Deletes the skill inside create_task: after the pre-check, before
        the admission re-resolve."""

        def __init__(self, workspace: Path) -> None:
            super().__init__()
            self._workspace = workspace

        def create_task(self, **kwargs: Any) -> dict[str, Any]:
            shutil.rmtree(self._workspace / "skills" / "fare-watch")
            return super().create_task(**kwargs)

    store = _DeletingStore(tmp_path)
    agent = _FakeAgent(store, tmp_path)
    _write_fare_watch_skill(tmp_path)

    with pytest.raises(CronRunFailedError) as caught:
        await run_work_task_cron_job(job, agent=agent)

    assert "skill" in str(caught.value)
    # No model call ever saw the turn: the admission refused it.
    assert agent.calls == []
    (task,) = store.tasks
    assert ("work_0", "failed") in store.statuses
    failures = [p for _t, name, p in store.events if name == "scheduled_run.failed"]
    assert failures and failures[0]["error_type"] == "SkillUnavailable"


@pytest.mark.asyncio
async def test_work_task_skill_also_honours_read_only(tmp_path: Path) -> None:
    """Both filters reach the same turn; the registry intersects them."""
    entry = _skill_job_entry()
    entry["payload"]["channelMeta"]["work_read_only"] = True
    entry["payload"]["originMetadata"] = entry["payload"]["channelMeta"]
    job = CronJob.from_store_dict(entry)
    store = _FakeWorkStore()
    agent = _FakeAgent(store, tmp_path)
    _write_fare_watch_skill(tmp_path)

    await run_work_task_cron_job(job, agent=agent)

    (call,) = agent.calls
    assert call["metadata"]["read_only"] is True
    assert call["metadata"]["allowed_tools"] == ["message", "read_file"]


# --------------------------------------------------------------------------
# Delivery (tech-lead review, P0-3)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_work_task_publishes_its_response(tmp_path: Path) -> None:
    """Without this the four owner digests run, cost tokens, and post nothing.

    All four jobs are ``deliver: false`` at the cron layer and
    ``process_direct`` does not publish, so the runner has to deliver.
    """
    job = CronJob.from_store_dict(OWNER_WORK_JOBS[0])
    store = _FakeWorkStore()
    agent = _FakeAgent(store, tmp_path)
    delivered: list[Any] = []

    async def _deliver(message: Any) -> None:
        delivered.append(message)

    await run_work_task_cron_job(job, agent=agent, deliver=_deliver)

    assert len(delivered) == 1
    assert delivered[0].content == "digest body"


@pytest.mark.asyncio
async def test_work_task_does_not_deliver_for_a_non_websocket_origin(
    tmp_path: Path,
) -> None:
    raw = dict(OWNER_WORK_JOBS[0])
    raw["payload"] = {**raw["payload"], "channel": "discord"}
    job = CronJob.from_store_dict(raw)
    store = _FakeWorkStore()
    agent = _FakeAgent(store, tmp_path)
    delivered: list[Any] = []

    async def _deliver(message: Any) -> None:
        delivered.append(message)

    await run_work_task_cron_job(job, agent=agent, deliver=_deliver)
    assert delivered == []


@pytest.mark.asyncio
async def test_a_failed_run_delivers_nothing(tmp_path: Path) -> None:
    job = CronJob.from_store_dict(OWNER_WORK_JOBS[0])
    store = _FakeWorkStore()
    agent = _FakeAgent(store, tmp_path)
    delivered: list[Any] = []

    async def _deliver(message: Any) -> None:
        delivered.append(message)

    async def boom(_content: str, **_kwargs: Any):
        raise RuntimeError("provider down")

    agent.process_direct = boom  # type: ignore[assignment]
    with pytest.raises(RuntimeError):
        await run_work_task_cron_job(job, agent=agent, deliver=_deliver)
    assert delivered == []


# --------------------------------------------------------------------------
# Quarantine hygiene (tech-lead review, P1-9)
# --------------------------------------------------------------------------


def test_a_repeated_load_does_not_re_quarantine_the_same_entry(tmp_path: Path) -> None:
    """``_load_jobs`` runs on nearly every public call; one bad record must not
    produce a file and an ERROR line per reload, forever."""
    store_path = tmp_path / "cron" / "jobs.json"
    bad = {"id": "broken", "schedule": {"kind": "every", "everyMs": 1000}}
    _write_store(store_path, [OWNER_WORK_JOBS[0], bad])

    service = CronService(store_path)
    for _ in range(5):
        loaded = service._load_jobs()
        assert loaded is not None
        assert [job.id for job in loaded[0]] == ["cbc6a67c"]

    quarantine = list(store_path.parent.glob("jobs.json.quarantine-*.jsonl"))
    assert len(quarantine) == 1
    records = [line for line in quarantine[0].read_text().splitlines() if line.strip()]
    assert len(records) == 1


def test_two_different_bad_entries_are_both_quarantined(tmp_path: Path) -> None:
    store_path = tmp_path / "cron" / "jobs.json"
    _write_store(
        store_path,
        [
            {"id": "broken-a", "schedule": {"kind": "every", "everyMs": 1000}},
            {"id": "broken-b", "schedule": {"kind": "every", "everyMs": 2000}},
        ],
    )
    service = CronService(store_path)
    assert service._load_jobs() == ([], 1)
    records = [
        line
        for path in store_path.parent.glob("jobs.json.quarantine-*.jsonl")
        for line in path.read_text().splitlines()
        if line.strip()
    ]
    assert len(records) == 2


# --------------------------------------------------------------------------
# Disabling must stay reversible (PR review, C5)
# --------------------------------------------------------------------------


def test_disabling_a_malformed_work_task_preserves_its_routing(tmp_path: Path) -> None:
    """Restoring work_task into BINDABLE_PAYLOAD_KINDS routes it through
    _disable_malformed_legacy_job, which clears channel_meta -- where a
    work_task's work_chat_id and work_plan_task_id live. Losing them turns a
    recoverable failure into a permanent one."""
    raw = json.loads(json.dumps(OWNER_WORK_JOBS[0]))
    raw["payload"]["to"] = None  # unroutable: forces the disable path
    store_path = tmp_path / "cron" / "jobs.json"
    _write_store(store_path, [raw])

    service = CronService(store_path)
    loaded = service._load_jobs()
    assert loaded is not None
    (job,) = loaded[0]

    assert job.enabled is False
    assert job.state.last_status == "error"
    # The hints survive, so the job can be rebuilt.
    routing = work_routing(job)
    assert routing["work_chat_id"] == "bbed5fcf-25b6-44e1-ad52-ba5f489dac34"
    assert routing["work_plan_task_id"] == "work_d52a3a497f664e5fb329322cecc796d4"
    assert routing["work_deliverable"] == "markdown_digest"


def test_a_healthy_work_task_is_never_disabled(tmp_path: Path) -> None:
    store_path = tmp_path / "cron" / "jobs.json"
    _write_store(store_path, list(OWNER_WORK_JOBS))
    service = CronService(store_path)
    loaded = service._load_jobs()
    assert loaded is not None
    assert all(job.enabled for job in loaded[0])
    assert all(job.state.last_status != "error" for job in loaded[0])


# --------------------------------------------------------------------------
# SR-24: ``nanobot work-schedules export`` / ``--disable`` (MIT-1859)
# --------------------------------------------------------------------------

REMINDER_JOB: dict[str, Any] = {
    "id": "remind-1",
    "name": "stretch reminder",
    "enabled": True,
    "schedule": {"kind": "every", "everyMs": 3_600_000},
    "payload": {
        "kind": "agent_turn",
        "message": "Remind me to stretch",
        "deliver": False,
        "sessionKey": "websocket:chat-remind",
        "originChannel": "websocket",
        "originChatId": "chat-remind",
    },
    "createdAtMs": 1787598960000,
    "updatedAtMs": 1789499760000,
    "deleteAfterRun": False,
}


def _make_workspace(tmp_path: Path, jobs: list[dict[str, Any]]) -> tuple[Path, Path]:
    """A workspace whose cron store holds *jobs*, plus a config pointing at it."""
    workspace = tmp_path / "ws"
    _write_store(workspace / "cron" / "jobs.json", jobs)
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps({"agents": {"defaults": {"workspace": str(workspace)}}}),
        encoding="utf-8",
    )
    return workspace, config_path


def _invoke_export(config_path: Path, extra_args: list[str] | None = None):
    from typer.testing import CliRunner

    from nanobot.cli.work_schedules import work_schedules_app

    return CliRunner().invoke(
        work_schedules_app,
        ["export", "--config", str(config_path), *(extra_args or [])],
    )


def test_export_prints_every_work_task_job_and_nothing_else(tmp_path: Path) -> None:
    store = tmp_path / "ws" / "cron" / "jobs.json"
    workspace, config_path = _make_workspace(tmp_path, OWNER_WORK_JOBS + [REMINDER_JOB])
    before = (workspace / "cron" / "jobs.json").read_text(encoding="utf-8")

    result = _invoke_export(config_path)

    assert result.exit_code == 0, result.output
    entries = json.loads(result.stdout)
    assert len(entries) == 4
    first = next(
        e for e in entries if e["title"] == "Daily backend health & upstream updates digest"
    )
    assert first["content"] == "Create a daily backend health digest."
    assert first["schedule"] == {
        "kind": "cron",
        "expr": "16 19 * * *",
        "tz": "UTC",
        "at": None,
        "every_ms": None,
    }
    assert first["skill"] is None
    assert first["enabled"] is True
    titles = {e["title"] for e in entries}
    assert "stretch reminder" not in titles  # agent_turn jobs are not Work schedules
    assert {e["title"] for e in entries} == {j["name"] for j in OWNER_WORK_JOBS}

    # Export changes nothing.
    assert (workspace / "cron" / "jobs.json").read_text(encoding="utf-8") == before
    assert not (workspace / "cron" / "action.jsonl").exists()
    assert store.exists()


def test_export_reports_at_jobs_with_an_iso_fire_time(tmp_path: Path) -> None:
    from datetime import datetime, timezone

    raw = json.loads(json.dumps(OWNER_WORK_JOBS[0]))
    at_ms = 1_787_654_400_000
    raw["schedule"] = {"kind": "at", "atMs": at_ms}
    _workspace, config_path = _make_workspace(tmp_path, [raw])

    result = _invoke_export(config_path)

    assert result.exit_code == 0, result.output
    (entry,) = json.loads(result.stdout)
    expected = datetime.fromtimestamp(at_ms / 1000, tz=timezone.utc).isoformat()
    assert entry["schedule"] == {
        "kind": "at",
        "expr": None,
        "tz": None,
        "at": expected,
        "every_ms": None,
    }


def test_disable_disables_only_the_work_task_jobs(tmp_path: Path) -> None:
    workspace, config_path = _make_workspace(tmp_path, OWNER_WORK_JOBS + [REMINDER_JOB])

    plain = json.loads(_invoke_export(config_path).stdout)
    disabled_run = _invoke_export(config_path, ["--disable"])
    assert disabled_run.exit_code == 0, disabled_run.stdout

    # --disable prints the same JSON as a plain export.
    assert json.loads(disabled_run.stdout) == plain
    assert all(e["enabled"] is True for e in plain)

    # In the store, the work_task jobs are now disabled and the reminder is not.
    service = CronService(workspace / "cron" / "jobs.json")
    jobs = {job.id: job for job in service.list_jobs(include_disabled=True)}
    for raw in OWNER_WORK_JOBS:
        assert jobs[raw["id"]].enabled is False, raw["id"]
        assert jobs[raw["id"]].payload.kind == "work_task"
    assert jobs["remind-1"].enabled is True
    assert jobs["remind-1"].payload.kind == "agent_turn"


def test_export_of_a_runtime_without_work_jobs(tmp_path: Path) -> None:
    _workspace, config_path = _make_workspace(tmp_path, [REMINDER_JOB])

    result = _invoke_export(config_path)

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == []



def test_export_reports_interval_jobs_with_their_interval(tmp_path: Path) -> None:
    """An ``every`` work_task keeps its timing: ``every_ms`` plus a normalized
    ``@every <n>s`` expr, so the import can recreate it after ``--disable``."""
    raw = json.loads(json.dumps(OWNER_WORK_JOBS[0]))
    raw["schedule"] = {"kind": "every", "everyMs": 3_600_000}
    workspace, config_path = _make_workspace(tmp_path, [raw])

    result = _invoke_export(config_path, ["--disable"])

    assert result.exit_code == 0, result.output
    (entry,) = json.loads(result.stdout)
    assert entry["schedule"] == {
        "kind": "every",
        "expr": "@every 3600s",
        "tz": None,
        "at": None,
        "every_ms": 3_600_000,
    }
    service = CronService(workspace / "cron" / "jobs.json")
    (job,) = service.list_jobs(include_disabled=True)
    assert job.enabled is False


def test_disable_skips_a_job_whose_timing_cannot_be_reconstructed(
    tmp_path: Path,
) -> None:
    """``--disable`` never disables a job the export cannot describe."""
    broken = json.loads(json.dumps(OWNER_WORK_JOBS[0]))
    broken["schedule"] = {"kind": "every"}
    workspace, config_path = _make_workspace(tmp_path, [broken, OWNER_WORK_JOBS[1]])

    result = _invoke_export(config_path, ["--disable"])

    assert result.exit_code == 0, result.output
    assert broken["id"] in result.stderr
    service = CronService(workspace / "cron" / "jobs.json")
    jobs = {job.id: job for job in service.list_jobs(include_disabled=True)}
    assert jobs[broken["id"]].enabled is True
    assert jobs[OWNER_WORK_JOBS[1]["id"]].enabled is False


@pytest.mark.asyncio
async def test_legacy_migration_keeps_the_delivery_target(tmp_path: Path) -> None:
    """MIT-2305 review: carrying channelMeta over must not change delivery.

    A legacy job whose channelMeta names an old chat but which also has an
    originChatId and non-empty originMetadata delivers to the origin chat on
    ziggy-main. Only the plan linkage may be carried over on migration.
    """
    plan_id = "work_" + "c" * 32
    store_path = tmp_path / "cron" / "jobs.json"
    _write_store(
        store_path,
        [
            {
                "id": "legacyc1",
                "name": "Report",
                "enabled": True,
                "schedule": {"kind": "cron", "expr": "0 15 * * *", "tz": "UTC"},
                "payload": {
                    "kind": "work_task",
                    "message": "Report.",
                    "deliver": False,
                    "channel": "websocket",
                    "to": "old-chat",
                    "channelMeta": {"work_chat_id": "old-chat", "work_plan_task_id": plan_id},
                    "originChatId": "current-chat",
                    "originMetadata": {"work_title": "Report"},
                },
                "createdAtMs": 1_787_598_960_000,
                "updatedAtMs": 1_787_598_960_000,
                "deleteAfterRun": False,
            }
        ],
    )
    (job,) = CronService(store_path).list_jobs(include_disabled=True)
    assert work_routing(job).get("work_plan_task_id") == plan_id

    store = _FakeWorkStore()
    agent = _FakeAgent(store, tmp_path)

    async def _deliver(message: Any) -> None:
        return None

    await run_work_task_cron_job(job, agent=agent, deliver=_deliver)

    # ziggy-main delivers this job to its origin chat, not the legacy one.
    assert [call["chat_id"] for call in agent.calls] == ["current-chat"]
    assert [task["chat_id"] for task in store.tasks] == ["current-chat"]
