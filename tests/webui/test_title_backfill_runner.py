"""Unit tests for the gateway-owned title backfill runner (MIT-2256)."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from nanobot.session.manager import SessionManager
from nanobot.session.title_backfill import TitleBackfillResult
from nanobot.webui.title_backfill_runner import TitleBackfillRunner


class _Provider:
    def __init__(self) -> None:
        self.calls = 0
        self.release = asyncio.Event()

    async def chat_stream_with_retry(self, messages: Any, **kwargs: Any) -> Any:
        from nanobot.providers.base import LLMResponse

        self.calls += 1
        await self.release.wait()
        return LLMResponse(content="A title", tool_calls=[], finish_reason="stop")


class _Runtime:
    def __init__(self, provider: Any) -> None:
        self.provider = provider
        self.model = "m"


@pytest.fixture
def sessions(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> SessionManager:
    monkeypatch.setattr("nanobot.config.paths.get_data_dir", lambda: tmp_path)
    monkeypatch.setattr(
        "nanobot.webui.session_list_index.get_webui_dir", lambda: tmp_path / "webui"
    )
    return SessionManager(tmp_path / "ws")


def _add_session(sessions: SessionManager, key: str) -> None:
    session = sessions.get_or_create(key)
    session.add_message("user", "hello there")
    session.add_message("assistant", "answer")
    sessions.save(session, fsync=True)


async def _wait_idle(runner: TitleBackfillRunner, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = runner.status()
        if status["state"] == "idle":
            return status
        await asyncio.sleep(0.01)
    raise AssertionError("run did not finish")


async def test_status_is_counts_only_and_starts_idle(
    sessions: SessionManager,
) -> None:
    runner = TitleBackfillRunner(sessions, lambda _s: None)  # type: ignore[arg-type,return-value]

    assert runner.status() == {
        "state": "idle",
        "scanned": 0,
        "candidates": 0,
        "titled": 0,
        "rejected": 0,
        "failed": 0,
        "skipped": 0,
    }


async def test_second_start_while_running_is_refused(
    sessions: SessionManager,
) -> None:
    provider = _Provider()

    def resolve(_session: Any) -> Any:
        return _Runtime(provider)

    _add_session(sessions, "websocket:a")
    runner = TitleBackfillRunner(sessions, resolve, sleep_s=0)

    assert runner.start(limit=10, dry_run=False) is True
    assert runner.running is True
    assert runner.start(limit=10, dry_run=False) is False
    provider.release.set()
    await _wait_idle(runner)


async def test_stop_cancels_a_running_task(
    sessions: SessionManager,
) -> None:
    provider = _Provider()

    def resolve(_session: Any) -> Any:
        return _Runtime(provider)

    _add_session(sessions, "websocket:a")
    runner = TitleBackfillRunner(sessions, resolve, sleep_s=0)

    assert runner.start(limit=10, dry_run=False) is True
    await runner.stop()
    assert runner.running is False
    # The blocked model call never completed; no title was written.
    stored = sessions.read_session_file("websocket:a")
    assert isinstance(stored, dict)
    assert "title" not in stored["metadata"]
    provider.release.set()


async def test_a_run_failure_reports_zeroed_counts_not_a_crash(
    sessions: SessionManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(*_args: Any, **_kwargs: Any) -> TitleBackfillResult:
        raise RuntimeError("engine exploded")

    monkeypatch.setattr("nanobot.webui.title_backfill_runner.backfill_titles", boom)
    runner = TitleBackfillRunner(sessions, lambda _s: None)  # type: ignore[arg-type,return-value]

    assert runner.start(limit=10, dry_run=False) is True
    status = await _wait_idle(runner)

    assert status == {
        "state": "idle",
        "scanned": 0,
        "candidates": 0,
        "titled": 0,
        "rejected": 0,
        "failed": 0,
        "skipped": 0,
    }
