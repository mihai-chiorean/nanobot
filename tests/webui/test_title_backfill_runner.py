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
        "last_outcome": None,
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


async def test_a_run_failure_reports_failed_with_partial_counts(
    sessions: SessionManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(*_args: Any, result: TitleBackfillResult, **_kwargs: Any) -> TitleBackfillResult:
        # Progress made before the failure must stay visible.
        result.scanned = 5
        result.candidates = 2
        result.titled = 1
        raise RuntimeError("engine exploded")

    monkeypatch.setattr("nanobot.webui.title_backfill_runner.backfill_titles", boom)
    runner = TitleBackfillRunner(sessions, lambda _s: None)  # type: ignore[arg-type,return-value]

    assert runner.start(limit=10, dry_run=False) is True
    status = await _wait_idle(runner)

    assert status == {
        "state": "idle",
        "last_outcome": "failed",
        "scanned": 5,
        "candidates": 2,
        "titled": 1,
        "rejected": 0,
        "failed": 0,
        "skipped": 0,
    }


async def test_status_counts_update_live_during_a_run(
    sessions: SessionManager,
) -> None:
    provider = _Provider()
    _add_session(sessions, "websocket:a")
    _add_session(sessions, "websocket:b")
    runner = TitleBackfillRunner(sessions, lambda _s: _Runtime(provider), sleep_s=0)

    assert runner.start(limit=10, dry_run=False) is True
    await _wait_for_calls(provider, 1)
    status = runner.status()

    # Blocked inside the first model call: the scan and that candidate show.
    assert status["state"] == "running"
    assert status["scanned"] == 2
    assert status["candidates"] == 1
    assert status["last_outcome"] is None
    provider.release.set()
    final = await _wait_idle(runner)
    assert final["last_outcome"] == "completed"
    assert final["titled"] == 2


async def test_completed_run_reports_completed(sessions: SessionManager) -> None:
    provider = _Provider()
    provider.release.set()
    _add_session(sessions, "websocket:a")
    runner = TitleBackfillRunner(sessions, lambda _s: _Runtime(provider), sleep_s=0)

    assert runner.start(limit=10, dry_run=False) is True
    status = await _wait_idle(runner)

    assert status["last_outcome"] == "completed"
    assert status["titled"] == 1


# -- Shutdown: cancellation during the model call, bounded wait, late answers --


class _CooperativeProvider:
    """Waits for ``release``; records a cancellation delivered during the wait."""

    def __init__(self) -> None:
        self.calls = 0
        self.cancelled = False
        self.release = asyncio.Event()

    async def chat_stream_with_retry(self, messages: Any, **kwargs: Any) -> Any:
        from nanobot.providers.base import LLMResponse

        self.calls += 1
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return LLMResponse(content="A title", tool_calls=[], finish_reason="stop")


class _StubbornProvider:
    """Swallows cancellation and keeps waiting (a stalled provider cleanup)."""

    def __init__(self) -> None:
        self.calls = 0
        self.cancellations = 0
        self.release = asyncio.Event()

    async def chat_stream_with_retry(self, messages: Any, **kwargs: Any) -> Any:
        from nanobot.providers.base import LLMResponse

        self.calls += 1
        while not self.release.is_set():
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancellations += 1
        return LLMResponse(content="A late title", tool_calls=[], finish_reason="stop")


class _AnswersDespiteCancelProvider:
    """Swallows the cancellation and answers at once (a late model answer)."""

    def __init__(self) -> None:
        self.calls = 0
        self.cancelled = False

    async def chat_stream_with_retry(self, messages: Any, **kwargs: Any) -> Any:
        from nanobot.providers.base import LLMResponse

        self.calls += 1
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
        return LLMResponse(content="A late title", tool_calls=[], finish_reason="stop")


async def _wait_for_calls(provider: Any, count: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while provider.calls < count:
        if time.monotonic() > deadline:
            raise AssertionError("provider was never called")
        await asyncio.sleep(0.005)


async def test_stop_cancels_during_the_model_call(sessions: SessionManager) -> None:
    provider = _CooperativeProvider()
    _add_session(sessions, "websocket:a")
    runner = TitleBackfillRunner(sessions, lambda _s: _Runtime(provider), sleep_s=0)

    assert runner.start(limit=10, dry_run=False) is True
    await _wait_for_calls(provider, 1)
    await asyncio.wait_for(runner.stop(), timeout=5.0)

    assert provider.cancelled is True
    assert runner.running is False
    stored = sessions.read_session_file("websocket:a")
    assert isinstance(stored, dict)
    assert "title" not in stored["metadata"]
    status = runner.status()
    # Partial counts survive the cancel, next to an explicit outcome.
    assert status["scanned"] == 1
    assert status["candidates"] == 1
    assert status["last_outcome"] == "cancelled"


async def test_stop_is_bounded_when_the_provider_ignores_cancellation(
    sessions: SessionManager,
) -> None:
    provider = _StubbornProvider()
    _add_session(sessions, "websocket:a")
    runner = TitleBackfillRunner(sessions, lambda _s: _Runtime(provider), sleep_s=0)

    assert runner.start(limit=10, dry_run=False) is True
    await _wait_for_calls(provider, 1)
    started = time.monotonic()
    await asyncio.wait_for(runner.stop(timeout=0.05), timeout=5.0)
    elapsed = time.monotonic() - started

    assert elapsed < 1.0
    assert provider.cancellations >= 1
    # The model answers after the stop: nothing is committed.
    provider.release.set()
    for _ in range(200):
        if not runner.running:
            break
        await asyncio.sleep(0.005)
    assert runner.running is False
    stored = sessions.read_session_file("websocket:a")
    assert isinstance(stored, dict)
    assert "title" not in stored["metadata"]
    assert runner.status()["last_outcome"] == "cancelled"


async def test_answer_arriving_after_stop_writes_no_title(
    sessions: SessionManager,
) -> None:
    provider = _AnswersDespiteCancelProvider()
    _add_session(sessions, "websocket:a")
    _add_session(sessions, "websocket:b")
    runner = TitleBackfillRunner(sessions, lambda _s: _Runtime(provider), sleep_s=0)

    assert runner.start(limit=10, dry_run=False) is True
    await _wait_for_calls(provider, 1)
    await asyncio.wait_for(runner.stop(), timeout=5.0)

    assert provider.cancelled is True
    for key in ("websocket:a", "websocket:b"):
        stored = sessions.read_session_file(key)
        assert isinstance(stored, dict)
        assert "title" not in stored["metadata"], key
    # No further chat was started after the stop.
    assert provider.calls == 1
