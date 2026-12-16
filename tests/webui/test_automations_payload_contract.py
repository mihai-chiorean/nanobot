"""Generated contract fixture for ``GET /api/webui/automations`` (MIT-2367).

The Ziggy app parses the automations list. Instead of a handwritten sample,
it copies ``tests/webui/fixtures/automations_payload.json``, which this test
produces by running made-up jobs through the real ``all_automations_payload``
serialiser. Every job, chat id, title and prompt below is invented.

The jobs cover each cron schedule kind (``at``, ``every``, ``cron`` with and
without ``tz``), each payload kind (``agent_turn``, ``work_task``,
``system_event``), enabled and disabled, protected, with and without an
``origin`` (WebSocket chat with and without a session file, another channel),
with and without run history (including the five-record cap), every
``last_status`` the cron executor writes (``None``, ``ok``, ``error``,
``skipped``), the pending flag, and local triggers.

All timestamps are constants and the wall clock is frozen while the payload is
built, so the output is byte-stable. The test fails when the committed fixture
differs from what the serialiser produces now (a renamed or dropped key, a
changed value). To regenerate after an intended change, run::

    NANOBOT_REGEN_AUTOMATIONS_FIXTURE=1 python -m pytest -q \
        tests/webui/test_automations_payload_contract.py

A run with the variable set writes the file and then fails on purpose, so it
can never pass; unset it, re-run to confirm, then commit the fixture and copy
it to the app.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from nanobot.cron.types import (
    CronJob,
    CronJobState,
    CronPayload,
    CronRunRecord,
    CronSchedule,
)
from nanobot.triggers.local_types import LocalTrigger, TriggerRunRecord
from nanobot.webui.session_automations import all_automations_payload

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "automations_payload.json"
REGEN_ENV = "NANOBOT_REGEN_AUTOMATIONS_FIXTURE"

# 2030-01-01T00:00:00Z: an arbitrary fixed "now" for every timestamp below.
FIXED_NOW_MS = 1_893_456_000_000
MINUTE_MS = 60_000
HOUR_MS = 60 * MINUTE_MS
DAY_MS = 24 * HOUR_MS

CHAT_WITH_FILE = "00000000-0000-4000-8000-0000000000a1"
CHAT_WITHOUT_FILE = "00000000-0000-4000-8000-0000000000b2"
TRIGGER_CHAT = "00000000-0000-4000-8000-0000000000c3"


class _FakeCronService:
    def __init__(self, jobs: list[CronJob]) -> None:
        self._jobs = jobs

    def list_jobs(self, include_disabled: bool = False) -> list[CronJob]:
        assert include_disabled is True
        return list(self._jobs)

    def list_bound_cron_jobs_for_session(
        self, session_key: str, *, include_disabled: bool = True
    ) -> list[CronJob]:
        raise AssertionError("not used by all_automations_payload")


class _FakeTriggerStore:
    def __init__(self, triggers: list[LocalTrigger]) -> None:
        self._triggers = triggers

    def list_triggers(self, *, include_disabled: bool = False) -> list[LocalTrigger]:
        assert include_disabled is True
        return list(self._triggers)

    def list_for_session(
        self, session_key: str, *, include_disabled: bool = True
    ) -> list[LocalTrigger]:
        raise AssertionError("not used by all_automations_payload")


class _FakeSessionManager:
    """Session files for the WebSocket origins; one chat has none on disk."""

    def __init__(self, files: dict[str, dict[str, Any]]) -> None:
        self._files = files

    def read_session_file(self, key: str) -> dict[str, Any] | None:
        return self._files.get(key)


def _record(
    offset_ms: int,
    status: Any,
    *,
    duration_ms: int = 1_200,
    error: str | None = None,
) -> CronRunRecord:
    return CronRunRecord(
        run_at_ms=FIXED_NOW_MS - offset_ms,
        status=status,
        duration_ms=duration_ms,
        error=error,
        run_id=f"run-{offset_ms}",
    )


def _cron_jobs() -> list[CronJob]:
    created = FIXED_NOW_MS - 30 * DAY_MS
    return [
        # One-time reminder in a WebUI chat that has a session file; never ran.
        CronJob(
            id="at000001",
            name="Water the ferns",
            enabled=True,
            schedule=CronSchedule(kind="at", at_ms=FIXED_NOW_MS + 2 * HOUR_MS),
            payload=CronPayload(
                kind="agent_turn",
                message="Remind me to water the ferns.",
                session_key=f"websocket:{CHAT_WITH_FILE}",
                origin_channel="websocket",
                origin_chat_id=CHAT_WITH_FILE,
            ),
            state=CronJobState(next_run_at_ms=FIXED_NOW_MS + 2 * HOUR_MS),
            created_at_ms=created,
            updated_at_ms=created,
            delete_after_run=True,
        ),
        # Spent one-time job that is kept (not delete_after_run): disabled.
        CronJob(
            id="at000002",
            name="Call the bakery",
            enabled=False,
            schedule=CronSchedule(kind="at", at_ms=FIXED_NOW_MS - DAY_MS),
            payload=CronPayload(
                kind="agent_turn",
                message="Remind me to call the bakery about the cake.",
                session_key=f"websocket:{CHAT_WITHOUT_FILE}",
                origin_channel="websocket",
                origin_chat_id=CHAT_WITHOUT_FILE,
            ),
            state=CronJobState(
                next_run_at_ms=None,
                last_run_at_ms=FIXED_NOW_MS - DAY_MS,
                last_status="ok",
                run_history=[_record(DAY_MS, "ok", duration_ms=900)],
            ),
            created_at_ms=created,
            updated_at_ms=FIXED_NOW_MS - DAY_MS,
            delete_after_run=False,
        ),
        # Interval job from another channel, disabled, last run errored.
        CronJob(
            id="ev000003",
            name="Stretch break",
            enabled=False,
            schedule=CronSchedule(kind="every", every_ms=2 * HOUR_MS),
            payload=CronPayload(
                kind="agent_turn",
                message="Tell me to stand up and stretch.",
                origin_channel="telegram",
                origin_chat_id="example-chat-42",
            ),
            state=CronJobState(
                next_run_at_ms=None,
                last_run_at_ms=FIXED_NOW_MS - 3 * HOUR_MS,
                last_status="error",
                last_error="delivery failed",
                run_history=[
                    _record(5 * HOUR_MS, "ok"),
                    _record(3 * HOUR_MS, "error", error="delivery failed"),
                ],
            ),
            created_at_ms=created,
            updated_at_ms=FIXED_NOW_MS - 3 * HOUR_MS,
        ),
        # Cron expression without tz, work_task payload, history over the cap.
        CronJob(
            id="cr000004",
            name="Morning digest",
            enabled=True,
            schedule=CronSchedule(kind="cron", expr="0 8 * * *"),
            payload=CronPayload(
                kind="work_task",
                message="Summarise yesterday's notes.",
                session_key=f"websocket:{CHAT_WITH_FILE}",
                origin_channel="websocket",
                origin_chat_id=CHAT_WITH_FILE,
            ),
            state=CronJobState(
                next_run_at_ms=FIXED_NOW_MS + 8 * HOUR_MS,
                last_run_at_ms=FIXED_NOW_MS - 16 * HOUR_MS,
                last_status="ok",
                run_history=[
                    _record(6 * DAY_MS - 16 * HOUR_MS, "ok"),
                    _record(5 * DAY_MS - 16 * HOUR_MS, "error", error="run failed"),
                    _record(4 * DAY_MS - 16 * HOUR_MS, "skipped", error="previous run active"),
                    _record(3 * DAY_MS - 16 * HOUR_MS, "ok"),
                    _record(2 * DAY_MS - 16 * HOUR_MS, "ok"),
                    _record(DAY_MS - 16 * HOUR_MS, "ok"),
                    _record(16 * HOUR_MS, "ok"),
                ],
            ),
            created_at_ms=created,
            updated_at_ms=FIXED_NOW_MS - 16 * HOUR_MS,
        ),
        # Cron expression with tz, no origin, last run skipped.
        CronJob(
            id="cr000005",
            name="Weekly plant check",
            enabled=True,
            schedule=CronSchedule(kind="cron", expr="30 18 * * 5", tz="Europe/Lisbon"),
            payload=CronPayload(kind="agent_turn", message="Check on the plants."),
            state=CronJobState(
                next_run_at_ms=FIXED_NOW_MS + 3 * DAY_MS,
                last_run_at_ms=FIXED_NOW_MS - 4 * DAY_MS,
                last_status="skipped",
                last_error="no linked chat",
                run_history=[_record(4 * DAY_MS, "skipped", error="no linked chat")],
            ),
            created_at_ms=created,
            updated_at_ms=FIXED_NOW_MS - 4 * DAY_MS,
        ),
        # Protected system job (system_event): listed, never editable.
        CronJob(
            id="sys-check",
            name="system check",
            enabled=True,
            schedule=CronSchedule(kind="every", every_ms=30 * MINUTE_MS),
            payload=CronPayload(kind="system_event", message="system check"),
            state=CronJobState(next_run_at_ms=FIXED_NOW_MS + 30 * MINUTE_MS),
            created_at_ms=created,
            updated_at_ms=created,
        ),
    ]


def _triggers() -> list[LocalTrigger]:
    created = FIXED_NOW_MS - 10 * DAY_MS
    return [
        LocalTrigger(
            id="trg00001",
            name="Build finished",
            enabled=True,
            channel="websocket",
            chat_id=TRIGGER_CHAT,
            session_key=f"websocket:{TRIGGER_CHAT}",
            created_at_ms=created,
            updated_at_ms=FIXED_NOW_MS - HOUR_MS,
            last_message="The example build is done.",
            last_run_at_ms=FIXED_NOW_MS - HOUR_MS,
            last_status="ok",
            run_history=[
                TriggerRunRecord(run_at_ms=FIXED_NOW_MS - 2 * HOUR_MS, status="error", error="busy"),
                TriggerRunRecord(run_at_ms=FIXED_NOW_MS - HOUR_MS, status="ok"),
            ],
        ),
        LocalTrigger(
            id="trg00002",
            name="Unlinked trigger",
            enabled=False,
            channel="",
            chat_id="",
            session_key="",
            created_at_ms=created,
            updated_at_ms=created,
        ),
    ]


def _session_files() -> dict[str, dict[str, Any]]:
    return {
        f"websocket:{CHAT_WITH_FILE}": {
            "metadata": {"title": "Garden plans", "title_user_edited": True},
            "messages": [
                {"role": "user", "content": "Help me plan the garden."},
                {"role": "assistant", "content": "Happy to help."},
            ],
        },
        f"websocket:{TRIGGER_CHAT}": {
            "metadata": {"title": "Example builds"},
            "messages": [{"role": "assistant", "content": "Watching the example build."}],
        },
    }


def _generated_payload(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(time, "time", lambda: FIXED_NOW_MS / 1000)
    payload = all_automations_payload(
        _FakeCronService(_cron_jobs()),
        local_trigger_store=_FakeTriggerStore(_triggers()),
        session_manager=_FakeSessionManager(_session_files()),
        pending_job_ids={"cr000004", "trg00001"},
    )
    return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def test_automations_payload_matches_committed_fixture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generated = _generated_payload(monkeypatch)
    if os.environ.get(REGEN_ENV) == "1":
        FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE_PATH.write_text(generated, encoding="utf-8")
        pytest.fail(
            f"fixture regenerated at {FIXTURE_PATH}; unset {REGEN_ENV} and re-run"
        )
    assert FIXTURE_PATH.is_file(), f"missing fixture; regenerate with {REGEN_ENV}=1"
    committed = FIXTURE_PATH.read_text(encoding="utf-8")
    assert generated == committed, (
        "all_automations_payload output differs from the committed fixture "
        f"{FIXTURE_PATH.name}. If the change is intended, regenerate with "
        f"{REGEN_ENV}=1 and update the app's copy."
    )


def test_fixture_covers_every_case(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guard the coverage claims in the module docstring."""
    jobs = json.loads(_generated_payload(monkeypatch))["jobs"]
    assert {job["schedule"]["kind"] for job in jobs} == {"at", "every", "cron", "local"}
    cron_tz = [job["schedule"]["tz"] for job in jobs if job["schedule"]["kind"] == "cron"]
    assert None in cron_tz and any(cron_tz)
    assert {job["payload"]["kind"] for job in jobs} == {
        "agent_turn",
        "work_task",
        "system_event",
        "local_trigger",
    }
    assert {job["enabled"] for job in jobs} == {True, False}
    assert {job["protected"] for job in jobs} == {True, False}
    assert {job["state"]["last_status"] for job in jobs} == {None, "ok", "error", "skipped"}
    assert {job["state"]["pending"] for job in jobs} == {True, False}
    origins = [job["origin"] for job in jobs]
    assert None in origins
    assert any(o and o.get("title") for o in origins)  # WebSocket chat with a file
    assert any(o and o.get("session_key") and not o.get("title") for o in origins)
    assert any(o and "session_key" not in o for o in origins)  # another channel
    histories = [len(job["state"]["run_history"]) for job in jobs]
    assert 0 in histories and 5 in histories
