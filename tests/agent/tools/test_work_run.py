"""The work_run read tool (MIT-2301).

One chat question about one Work run must be answerable with one tool call:
``work_run`` reads a single record from the runtime's durable Work store by
exact id or by title and returns the status, the derived outcome, the newest
events and the saved result/error. The read-only declarations matter twice
over: read-only turns may call it, and it stays side-effect free.

The outcome table mirrors ziggy-work's ``model.Outcome`` (MIT-2258); the
prefix literals are owned by ``services/ziggy-work/internal/model/outcome.go``.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from nanobot.agent.tools.context import RequestContext, request_context
from nanobot.agent.tools.loader import ToolLoader
from nanobot.agent.tools.work import WorkRunTool
from nanobot.work.context import set_work_context
from nanobot.work.store import WorkStore

CHAT_ID = "99999999-8888-7777-6666-555555555555"

EXHAUSTED_RETRY_ERROR = "work execution exhausted its retry budget"
REPEATED_COMMAND_SUMMARY = (
    "This run stopped after the same shell command returned identical output "
    "six times, despite recovery prompts."
)


def _decode(value: str) -> dict[str, Any]:
    return json.loads(str(value))


def _make_store(tmp_path) -> WorkStore:
    return WorkStore(tmp_path, reconcile_on_open=False)


async def _call(store: WorkStore, **kwargs: Any) -> str | Any:
    """Run one work_read call inside the work context the runner would bind."""
    tokens = set_work_context(store=store, task_id=None, workspace=None)
    try:
        return await WorkRunTool().execute(**kwargs)
    finally:
        for variable, token in reversed(tokens):
            variable.reset(token)


def test_work_run_is_discovered_and_read_only() -> None:
    names = {tool.__name__ for tool in ToolLoader().discover()}

    assert "WorkRunTool" in names
    tool = WorkRunTool()
    assert tool.name == "work_run"
    assert tool.read_only is True


@pytest.mark.asyncio
async def test_work_run_requires_a_selector(tmp_path) -> None:
    result = await _call(_make_store(tmp_path))

    assert result.is_error
    assert "run_id" in str(result) and "title" in str(result)


@pytest.mark.asyncio
async def test_work_run_without_a_store_is_an_error() -> None:
    from nanobot.work.context import set_work_context

    tokens = set_work_context(store=None, task_id=None, workspace=None)
    try:
        result = await WorkRunTool().execute(run_id="work_" + "a" * 32)
    finally:
        for variable, token in reversed(tokens):
            variable.reset(token)

    assert result.is_error


@pytest.mark.asyncio
async def test_work_run_reads_one_run_by_id_with_status_and_result(tmp_path) -> None:
    store = _make_store(tmp_path)
    task = store.create_task(chat_id=CHAT_ID, content="compile the weekly digest")
    task_id = str(task["task_id"])
    store.start_step(task_id, "Collecting sources")
    store.update_status(
        task_id,
        "succeeded",
        result_summary="Digest written: 12 items, 3 filtered.",
    )

    reply = _decode(await _call(store, run_id=task_id))

    assert reply["task_id"] == task_id
    assert reply["title"] == "compile the weekly digest"
    assert reply["status"] == "succeeded"
    assert reply["outcome"] == "delivered"
    assert reply["result_summary"] == "Digest written: 12 items, 3 filtered."
    assert reply["error"] is None
    event_types = [event["type"] for event in reply["last_events"]]
    assert "task.created" in event_types
    assert "step.started" in event_types
    assert "status.changed" in event_types
    assert event_types[-1] == "status.changed"
    started = next(e for e in reply["last_events"] if e["type"] == "step.started")
    assert started["payload"] == {"title": "Collecting sources"}


@pytest.mark.asyncio
async def test_work_run_rejects_a_malformed_id(tmp_path) -> None:
    store = _make_store(tmp_path)

    short = await _call(store, run_id="work_abc")
    assert short.is_error and "work_<32 hex chars>" in str(short)

    missing = await _call(store, run_id="work_" + "0" * 32)
    assert missing.is_error and "no Work run found" in str(missing)


@pytest.mark.asyncio
async def test_work_run_finds_one_run_by_title_substring(tmp_path) -> None:
    store = _make_store(tmp_path)
    task = store.create_task(
        chat_id=CHAT_ID,
        content="watch the fares",
        title="Honolulu nonstop price watch",
    )
    task_id = str(task["task_id"])
    store.update_status(task_id, "succeeded", result_summary="No new lows today.")

    reply = _decode(await _call(store, title="price watch"))

    assert reply["task_id"] == task_id
    assert reply["status"] == "succeeded"
    assert reply["result_summary"] == "No new lows today."


@pytest.mark.asyncio
async def test_work_run_title_lookup_is_case_insensitive(tmp_path) -> None:
    store = _make_store(tmp_path)
    store.create_task(
        chat_id=CHAT_ID,
        content="digest",
        title="Daily Acquire.com Opportunity Digest",
    )

    reply = _decode(await _call(store, title="ACQUIRE.COM opportunity"))

    assert reply["title"] == "Daily Acquire.com Opportunity Digest"


@pytest.mark.asyncio
async def test_work_run_title_lookup_is_ambiguous_when_titles_collide(tmp_path) -> None:
    """Two runs sharing a title cannot be told apart by text alone.

    The nightly-cron world makes this the normal case (one row per schedule
    occurrence), so the tool refuses to guess: it returns the bounded
    candidate list and the model re-reads the intended run by id.
    """
    store = _make_store(tmp_path)
    first = store.create_task(chat_id=CHAT_ID, content="run A", title="Nightly digest")
    second = store.create_task(chat_id=CHAT_ID, content="run B", title="Nightly digest")

    reply = _decode(await _call(store, title="Nightly digest"))

    assert reply["error"] == "multiple runs match that title; re-read with run_id"
    matches = reply["matches"]
    assert [m["task_id"] for m in matches] == [
        str(second["task_id"]),
        str(first["task_id"]),
    ]
    # Newest first, each row bounded to the fields a re-read decision needs.
    for match in matches:
        assert set(match) == {"task_id", "title", "status", "outcome", "updated_at"}


@pytest.mark.asyncio
async def test_work_run_reports_a_missing_title(tmp_path) -> None:
    store = _make_store(tmp_path)
    store.create_task(chat_id=CHAT_ID, content="digest", title="Nightly digest")

    result = await _call(store, title="nothing like this exists")

    assert result.is_error
    assert "no recent Work run title contains" in str(result)


@pytest.mark.asyncio
async def test_work_run_rejects_a_one_character_title(tmp_path) -> None:
    result = await _call(_make_store(tmp_path), title="d")

    assert result.is_error and "at least 2 characters" in str(result)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "summary", "error", "want"),
    [
        ("queued", None, None, "in_progress"),
        ("running", None, None, "in_progress"),
        ("scheduled", "Scheduled: cron 0 9 * * *", None, "in_progress"),
        ("waiting", "Which sources should I include?", None, "needs_you"),
        ("succeeded", "NO_CHANGE: fares unchanged", None, "no_change"),
        ("succeeded", "  NO_CHANGE: fares unchanged", None, "no_change"),
        ("succeeded", "Checked fares; NO_CHANGE was not emitted", None, "delivered"),
        ("succeeded", REPEATED_COMMAND_SUMMARY, REPEATED_COMMAND_SUMMARY, "stopped_repeating"),
        ("failed", None, EXHAUSTED_RETRY_ERROR, "stopped_before_delivery"),
        ("failed", None, "Error calling LLM: stream stalled", "failed"),
        ("failed", REPEATED_COMMAND_SUMMARY, REPEATED_COMMAND_SUMMARY, "stopped_repeating"),
        ("interrupted", None, "Scheduled work was interrupted.", "interrupted"),
        ("cancelled", None, None, "cancelled"),
    ],
)
async def test_work_run_derives_the_plain_outcome_code(
    tmp_path, status, summary, error, want
) -> None:
    store = _make_store(tmp_path)
    task = store.create_task(chat_id=CHAT_ID, content="a run")
    task_id = str(task["task_id"])
    store.update_status(task_id, status, result_summary=summary, error=error)

    reply = _decode(await _call(store, run_id=task_id))

    assert reply["outcome"] == want


@pytest.mark.asyncio
async def test_work_run_carries_error_text_and_boundaries(tmp_path) -> None:
    store = _make_store(tmp_path)
    task = store.create_task(chat_id=CHAT_ID, content="explode")
    task_id = str(task["task_id"])
    store.update_status(task_id, "failed", error="Scheduled work failed: RuntimeError")

    reply = _decode(await _call(store, run_id=task_id))

    assert reply["status"] == "failed"
    assert reply["error"] == "Scheduled work failed: RuntimeError"
    assert reply["result_summary"] is None


@pytest.mark.asyncio
async def test_work_run_caps_the_result_summary(tmp_path) -> None:
    store = _make_store(tmp_path)
    task = store.create_task(chat_id=CHAT_ID, content="long run")
    task_id = str(task["task_id"])
    long_summary = "word " * 800
    store.update_status(task_id, "succeeded", result_summary=long_summary)

    reply = _decode(await _call(store, run_id=task_id))

    assert reply["result_summary"] is not None
    assert len(reply["result_summary"]) <= 2_000
    assert reply["result_summary"].endswith("…")


@pytest.mark.asyncio
async def test_work_run_is_usable_on_a_read_only_turn(tmp_path) -> None:
    """The tool is declared read_only, so a read-only Work turn may call it."""
    store = _make_store(tmp_path)
    task = store.create_task(chat_id=CHAT_ID, content="read me")
    task_id = str(task["task_id"])

    tokens = set_work_context(store=store, task_id=None, workspace=None)
    try:
        with request_context(RequestContext(
            channel="websocket",
            chat_id=CHAT_ID,
            session_key=f"work:{task_id}",
            metadata={"read_only": True},
        )):
            reply = _decode(await WorkRunTool().execute(run_id=task_id))
    finally:
        for variable, token in reversed(tokens):
            variable.reset(token)

    assert reply["task_id"] == task_id
    assert reply["status"] in {"queued", "running"}


@pytest.mark.asyncio
async def test_work_run_writes_no_rows(tmp_path) -> None:
    """Non-vacuity for the read-only claim: a read leaves the store untouched."""
    store = _make_store(tmp_path)
    task = store.create_task(chat_id=CHAT_ID, content="quiet read")
    task_id = str(task["task_id"])
    before_events = store.list_events(task_id, after_seq=0)
    before_task = store.get_task(task_id)

    await _call(store, run_id=task_id)
    await _call(store, title="quiet read")
    await _call(store, title="missing title")
    await _call(store, run_id="work_" + "0" * 32)

    assert store.list_events(task_id, after_seq=0) == before_events
    assert store.get_task(task_id) == before_task
    assert store.list_tasks() == [before_task]
