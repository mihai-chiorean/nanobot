"""MIT-2256: gateway-process backfill of WebUI titles for existing untitled chats.

The backfill runs inside the gateway, on the gateway's own ``SessionManager``
(review): a second process rewriting session files loses live turns' messages,
renames and deletions, and the manager's same-object save guard is per
process. Each chat is titled through its own resolved runtime (the session's
preset), every generation is marked background scheduling, and skipped chats
(archived, UI-named, exhausted, no titleable input) never consume a limit
slot. A dry run writes nothing.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from nanobot.providers.base import LLMResponse
from nanobot.providers.request_context import (
    current_scheduling_class,
    reset_scheduling_class,
    set_scheduling_class,
)
from nanobot.session.manager import SessionManager
from nanobot.session.title_backfill import backfill_titles

TITLED_TEXT = "ATR acquisition diligence"
USER_TEXT = "can you help me work through the ATR deal diligence"


class _FakeTitleProvider:
    """Records chat calls; returns a fixed title or raises, per configuration."""

    def __init__(self, *, content: str = TITLED_TEXT, error: Exception | None = None) -> None:
        self.content = content
        self.error = error
        self.calls: list[list[dict[str, Any]]] = []
        self.scheduling_classes: list[str] = []

    async def chat_stream_with_retry(
        self, messages: list[dict[str, Any]], **kwargs: Any
    ) -> LLMResponse:
        assert isinstance(messages, list) and messages
        self.calls.append(messages)
        self.scheduling_classes.append(current_scheduling_class())
        if self.error is not None:
            raise self.error
        return LLMResponse(content=self.content, tool_calls=[], finish_reason="stop")


class _Runtime:
    """Minimal ``LLMRuntime`` stand-in: one provider and model pair."""

    def __init__(self, provider: Any, model: str) -> None:
        self.provider = provider
        self.model = model
        self.calls = 0


def _default_runtime(providers: dict[str, Any]) -> Any:
    """A ``resolve_runtime`` that mimics ``AgentLoop.runtime_for_session``:

    a session's ``_nanobot_model_preset`` metadata selects its own provider;
    anything else runs on the default one.
    """

    def resolve(session: Any) -> Any:
        name = session.metadata.get("_nanobot_model_preset")
        runtime = providers.get(name) if name else None
        return runtime or providers[None]

    return resolve


@pytest.fixture
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SessionManager:
    monkeypatch.setattr("nanobot.config.paths.get_data_dir", lambda: tmp_path)
    monkeypatch.setattr(
        "nanobot.webui.session_list_index.get_webui_dir", lambda: tmp_path / "webui"
    )
    return SessionManager(tmp_path / "workspace")


def _add_session(
    manager: SessionManager,
    key: str,
    *,
    metadata: dict[str, Any] | None = None,
    messages: list[tuple[str, str]] | list[tuple[str, str, dict[str, Any]]] | None = None,
) -> None:
    session = manager.get_or_create(key)
    if metadata:
        session.metadata.update(metadata)
    for item in messages or [("user", USER_TEXT), ("assistant", "answer")]:
        role, text = item[0], item[1]
        extra = item[2] if len(item) > 2 else {}
        session.add_message(role, text, **extra)
    manager.save(session, fsync=True)


def _write_sidebar_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: dict[str, Any]) -> None:
    from nanobot.webui.sidebar_state import write_webui_sidebar_state

    monkeypatch.setattr("nanobot.config.paths.get_data_dir", lambda: tmp_path)
    write_webui_sidebar_state(state)


# -- Core selection -----------------------------------------------------------


async def test_backfill_titles_only_untitled_titleable_sessions(
    manager: SessionManager,
) -> None:
    _add_session(manager, "websocket:a")
    _add_session(manager, "websocket:b")
    _add_session(manager, "websocket:c")
    # Not candidates: already titled, user-renamed, shared room, other channel.
    _add_session(manager, "websocket:titled", metadata={"title": "Existing name"})
    _add_session(manager, "websocket:renamed", metadata={"title_user_defined": True})
    _add_session(manager, "websocket:edited", metadata={"title_user_edited": True})
    _add_session(manager, "websocket:room", metadata={"shared_room": True})
    _add_session(manager, "cli:not-webui")

    provider = _FakeTitleProvider()
    runtime = _Runtime(provider, "test-model")
    result = await backfill_titles(
        manager,
        _default_runtime({None: runtime}),
        limit=200,
        dry_run=False,
        sleep_s=0,
    )

    assert result.scanned == 8
    assert result.candidates == 3
    assert result.titled == 3
    assert result.rejected == 0
    assert result.failed == 0
    assert result.skipped == 0
    assert len(provider.calls) == 3
    for key in ("websocket:a", "websocket:b", "websocket:c"):
        stored = manager.read_session_file(key)
        assert isinstance(stored, dict)
        assert stored["metadata"]["title"] == TITLED_TEXT
    # The skipped sessions must be untouched: no title stored anywhere else.
    for key in (
        "websocket:renamed",
        "websocket:edited",
        "websocket:room",
        "cli:not-webui",
    ):
        stored = manager.read_session_file(key)
        assert isinstance(stored, dict)
        assert "title" not in stored["metadata"]
    # The pre-titled session keeps its original name.
    titled_stored = manager.read_session_file("websocket:titled")
    assert isinstance(titled_stored, dict)
    assert titled_stored["metadata"]["title"] == "Existing name"


async def test_backfill_titles_limit_caps_model_calls(manager: SessionManager) -> None:
    for chat in ("a", "b", "c"):
        _add_session(manager, f"websocket:{chat}")

    provider = _FakeTitleProvider()
    runtime = _Runtime(provider, "test-model")
    result = await backfill_titles(
        manager,
        _default_runtime({None: runtime}),
        limit=2,
        dry_run=False,
        sleep_s=0,
    )

    assert result.candidates == 2
    assert len(provider.calls) == 2
    assert result.titled == 2
    titled_keys = {
        key
        for key in ("websocket:a", "websocket:b", "websocket:c")
        if "title" in (manager.read_session_file(key) or {}).get("metadata", {})
    }
    assert len(titled_keys) == 2


async def test_backfill_titles_counts_failures_and_continues(
    manager: SessionManager,
) -> None:
    _add_session(manager, "websocket:a")
    _add_session(manager, "websocket:b")
    _add_session(manager, "websocket:c")

    provider = _FakeTitleProvider(error=RuntimeError("provider down"))
    runtime = _Runtime(provider, "test-model")
    result = await backfill_titles(
        manager,
        _default_runtime({None: runtime}),
        limit=200,
        dry_run=False,
        sleep_s=0,
    )

    assert len(provider.calls) == 3
    assert result.failed == 3
    assert result.rejected == 0
    assert result.titled == 0
    for chat in ("a", "b", "c"):
        stored = manager.read_session_file(f"websocket:{chat}")
        assert isinstance(stored, dict)
        assert "title" not in stored["metadata"]
        # A failed call is not the model's answer: no attempt was burned.
        assert stored["metadata"].get("title_generation_attempts", 0) == 0


async def test_backfill_titles_counts_rejected_answers_separately(
    manager: SessionManager,
) -> None:
    _add_session(manager, "websocket:a")
    _add_session(manager, "websocket:b")

    # A real answer shaped like the request is rejected by the live guard and
    # burns an attempt; it must be counted as rejected, not failed.
    provider = _FakeTitleProvider(
        content="can you help me work through the ATR deal diligence"
    )
    runtime = _Runtime(provider, "test-model")
    result = await backfill_titles(
        manager,
        _default_runtime({None: runtime}),
        limit=200,
        dry_run=False,
        sleep_s=0,
    )

    assert len(provider.calls) == 2
    assert result.rejected == 2
    assert result.failed == 0
    assert result.titled == 0
    for chat in ("a", "b"):
        stored = manager.read_session_file(f"websocket:{chat}")
        assert isinstance(stored, dict)
        assert "title" not in stored["metadata"]
        assert stored["metadata"].get("title_generation_attempts") == 1


# -- Review point 2: each chat reaches its own preset's provider ---------------


async def test_each_session_titles_through_its_own_preset_provider(
    manager: SessionManager,
) -> None:
    default_provider = _FakeTitleProvider(content="Default chat subject")
    fast_provider = _FakeTitleProvider(content="Fast chat subject")
    default_runtime = _Runtime(default_provider, "default-model")
    fast_runtime = _Runtime(fast_provider, "fast-model")

    _add_session(manager, "websocket:plain")
    _add_session(
        manager,
        "websocket:pinned",
        metadata={"_nanobot_model_preset": "fast"},
    )

    result = await backfill_titles(
        manager,
        _default_runtime({None: default_runtime, "fast": fast_runtime}),
        limit=200,
        dry_run=False,
        sleep_s=0,
    )

    assert result.titled == 2
    # The pinned chat's text reached the fast provider, not the default one;
    # each provider was called exactly once (its own chat only).
    assert len(default_provider.calls) == 1
    assert len(fast_provider.calls) == 1
    plain_stored = manager.read_session_file("websocket:plain")
    assert isinstance(plain_stored, dict)
    assert plain_stored["metadata"]["title"] == "Default chat subject"
    pinned_stored = manager.read_session_file("websocket:pinned")
    assert isinstance(pinned_stored, dict)
    assert pinned_stored["metadata"]["title"] == "Fast chat subject"


# -- Review point 3: background scheduling class -------------------------------


async def test_generation_runs_with_background_scheduling_and_restores(
    manager: SessionManager,
) -> None:
    _add_session(manager, "websocket:a")

    provider = _FakeTitleProvider()
    runtime = _Runtime(provider, "test-model")
    token = set_scheduling_class("foreground")
    try:
        result = await backfill_titles(
            manager,
            _default_runtime({None: runtime}),
            limit=200,
            dry_run=False,
            sleep_s=0,
        )
    finally:
        reset_scheduling_class(token)

    assert result.titled == 1
    # The provider saw the bulk run queue behind live chat...
    assert provider.scheduling_classes == ["background"]
    # ...and the caller's own binding was restored afterwards.
    assert current_scheduling_class() == "foreground"


async def test_scheduling_class_is_reset_when_the_provider_raises(
    manager: SessionManager,
) -> None:
    _add_session(manager, "websocket:a")

    provider = _FakeTitleProvider(error=RuntimeError("down"))
    runtime = _Runtime(provider, "test-model")
    token = set_scheduling_class("foreground")
    try:
        await backfill_titles(
            manager,
            _default_runtime({None: runtime}),
            limit=200,
            dry_run=False,
            sleep_s=0,
        )
    finally:
        reset_scheduling_class(token)

    assert provider.scheduling_classes == ["background"]
    assert current_scheduling_class() == "foreground"


# -- Review point 4: exhausted chats and empty inputs skip before the limit ----


async def test_exhausted_chat_is_skipped_before_the_limit(
    manager: SessionManager,
) -> None:
    # "newest" is written second (newer updated_at), so the sidebar lists it
    # first. Limit 1 must reach the older eligible chat, not stall forever.
    _add_session(manager, "websocket:older")
    _add_session(
        manager,
        "websocket:newest",
        metadata={"title_generation_attempts": 3},
    )

    provider = _FakeTitleProvider()
    runtime = _Runtime(provider, "test-model")
    result = await backfill_titles(
        manager,
        _default_runtime({None: runtime}),
        limit=1,
        dry_run=False,
        sleep_s=0,
    )

    assert result.skipped == 1
    assert result.failed == 0
    assert result.candidates == 1
    assert len(provider.calls) == 1
    stored = manager.read_session_file("websocket:older")
    assert isinstance(stored, dict)
    assert stored["metadata"]["title"] == TITLED_TEXT
    exhausted = manager.read_session_file("websocket:newest")
    assert isinstance(exhausted, dict)
    assert "title" not in exhausted["metadata"]

async def test_command_only_chat_is_skipped(manager: SessionManager) -> None:
    _add_session(
        manager,
        "websocket:command-only",
        messages=[("user", "ignored command text", {"_command": True})],
    )

    provider = _FakeTitleProvider()
    runtime = _Runtime(provider, "test-model")
    result = await backfill_titles(
        manager,
        _default_runtime({None: runtime}),
        limit=200,
        dry_run=False,
        sleep_s=0,
    )

    assert result.candidates == 0
    assert result.skipped == 1
    assert provider.calls == []


async def test_chat_without_titleable_input_is_skipped_before_the_limit(
    manager: SessionManager,
) -> None:
    # The sidebar lists newest first, so the skipped chat must sit FIRST to
    # prove it does not consume the limit slot: with limit=1 the eligible
    # chat (second) must still be titled. Write "hidden-input" last so it is
    # newest.
    _add_session(manager, "websocket:eligible")
    _add_session(
        manager,
        "websocket:hidden-input",
        messages=[("assistant", "a reply"), ("user", "ignored command text", {"_command": True})],
    )

    provider = _FakeTitleProvider()
    runtime = _Runtime(provider, "test-model")
    result = await backfill_titles(
        manager,
        _default_runtime({None: runtime}),
        limit=1,
        dry_run=False,
        sleep_s=0,
    )

    assert result.skipped == 1
    assert result.failed == 0
    assert len(provider.calls) == 1
    stored = manager.read_session_file("websocket:eligible")
    assert isinstance(stored, dict)
    assert stored["metadata"]["title"] == TITLED_TEXT


async def test_assistant_only_chat_is_skipped(manager: SessionManager) -> None:
    _add_session(
        manager,
        "websocket:assistant-only",
        messages=[("assistant", "unsolicited answer")],
    )

    provider = _FakeTitleProvider()
    runtime = _Runtime(provider, "test-model")
    result = await backfill_titles(
        manager,
        _default_runtime({None: runtime}),
        limit=200,
        dry_run=False,
        sleep_s=0,
    )

    assert result.candidates == 0
    assert result.skipped == 1
    assert provider.calls == []


# -- Review point 5: sidebar state exclusions ----------------------------------


async def test_archived_and_ui_named_chats_are_skipped(
    manager: SessionManager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_session(manager, "websocket:archived")
    _add_session(manager, "websocket:overridden")
    _add_session(manager, "websocket:visible")

    _write_sidebar_state(
        tmp_path,
        monkeypatch,
        {
            "archived_keys": ["websocket:archived"],
            "title_overrides": {"websocket:overridden": "UI's own name"},
        },
    )

    provider = _FakeTitleProvider()
    runtime = _Runtime(provider, "test-model")
    result = await backfill_titles(
        manager,
        _default_runtime({None: runtime}),
        limit=200,
        dry_run=False,
        sleep_s=0,
    )

    assert result.skipped == 2
    assert result.candidates == 1
    assert len(provider.calls) == 1
    for key in ("websocket:archived", "websocket:overridden"):
        stored = manager.read_session_file(key)
        assert isinstance(stored, dict)
        assert "title" not in stored["metadata"]


# -- Review point 6: a dry run writes nothing at all ---------------------------


async def test_dry_run_makes_no_model_call_and_changes_no_file(
    manager: SessionManager,
) -> None:
    _add_session(manager, "websocket:a")
    _add_session(manager, "websocket:b")
    _add_session(manager, "websocket:c")
    _add_session(manager, "websocket:titled", metadata={"title": "Existing name"})

    sessions_dir = manager.sessions_dir

    def snapshot() -> dict[Path, tuple[str, int, float]]:
        state: dict[Path, tuple[str, int, float]] = {}
        for path in sorted(sessions_dir.rglob("*")):
            if path.is_file():
                stat = path.stat()
                state[path] = (path.name, stat.st_size, stat.st_mtime_ns)
        return state

    before = snapshot()
    provider = _FakeTitleProvider()
    runtime = _Runtime(provider, "test-model")
    result = await backfill_titles(
        manager,
        _default_runtime({None: runtime}),
        limit=200,
        dry_run=True,
        sleep_s=0,
    )
    after = snapshot()

    assert provider.calls == []
    assert result.attempted == 0
    assert result.titled == 0
    assert result.candidates == 3
    # Not just "no title": no session file changed at all — names, sizes and
    # mtimes. (The list index and the shared lock file are not session data;
    # the index is a rebuildable cache the enumeration itself maintains and
    # the lock file's mtime moves whenever any reader takes it.)
    assert {k: v for k, v in after.items() if k.suffix == ".jsonl"} == {
        k: v for k, v in before.items() if k.suffix == ".jsonl"
    }
    # And no session file was added or removed.
    assert {p.name for p in after if p.suffix == ".jsonl"} == {
        p.name for p in before if p.suffix == ".jsonl"
    }


# -- Review point 1: one writer; live mutations survive the run ----------------


class _BlockingProvider(_FakeTitleProvider):
    """Blocks the first call until ``release`` is set (simulates the model wait)."""

    def __init__(self, release: asyncio.Event, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._release = release

    async def chat_stream_with_retry(
        self, messages: list[dict[str, Any]], **kwargs: Any
    ) -> LLMResponse:
        self.calls.append(messages)
        await self._release.wait()
        return await super().chat_stream_with_retry(messages, **kwargs)


async def _run_blocked_backfill(
    manager: SessionManager,
    provider: _BlockingProvider,
) -> asyncio.Task[Any]:
    runtime = _Runtime(provider, "test-model")
    return asyncio.create_task(
        backfill_titles(
            manager,
            _default_runtime({None: runtime}),
            limit=200,
            dry_run=False,
            sleep_s=0,
        )
    )


async def test_message_appended_during_generation_survives(
    manager: SessionManager,
) -> None:
    release = asyncio.Event()
    provider = _BlockingProvider(release)
    _add_session(manager, "websocket:a")

    task = await _run_blocked_backfill(manager, provider)
    while not provider.calls:
        await asyncio.sleep(0)
    # The "live gateway" appends a message through the same manager while the
    # backfill awaits the model.
    live = manager.get_or_create("websocket:a")
    live.add_message("user", "second live message")
    manager.save(live, fsync=True)
    release.set()
    await task

    stored = manager.read_session_file("websocket:a")
    assert isinstance(stored, dict)
    contents = [m.get("content") for m in stored.get("messages", [])]
    assert "second live message" in contents
    assert stored["metadata"]["title"] == TITLED_TEXT


async def test_rename_during_generation_is_kept(manager: SessionManager) -> None:
    release = asyncio.Event()
    provider = _BlockingProvider(release)
    _add_session(manager, "websocket:a")

    task = await _run_blocked_backfill(manager, provider)
    while not provider.calls:
        await asyncio.sleep(0)
    # The owner renames the chat through the manager while the model waits.
    assert manager.set_session_title("websocket:a", "Owner's name") == "updated"
    release.set()
    await task

    stored = manager.read_session_file("websocket:a")
    assert isinstance(stored, dict)
    assert stored["metadata"]["title"] == "Owner's name"
    assert stored["metadata"].get("title_user_defined") is True


async def test_delete_during_generation_is_not_recreated(
    manager: SessionManager,
) -> None:
    release = asyncio.Event()
    provider = _BlockingProvider(release)
    _add_session(manager, "websocket:a")

    task = await _run_blocked_backfill(manager, provider)
    while not provider.calls:
        await asyncio.sleep(0)
    # The owner deletes the chat while the model waits.
    assert manager.delete_session("websocket:a") is True
    release.set()
    await task

    path = manager._get_session_path("websocket:a")
    assert not path.exists()


# -- Review 2, P1: a stale session object commits only title keys -------------
#
# Idle compaction can invalidate the object the title call holds (A) and load
# a new one (B) while the model runs. A must never be saved afterwards: the
# commit goes through the stored metadata only.


def _reload(manager: SessionManager, key: str) -> Any:
    """What compaction does: drop the cached object and load a fresh one."""
    manager.invalidate(key)
    return manager.get_or_create(key)


async def _wait_for_call(provider: _BlockingProvider) -> None:
    while not provider.calls:
        await asyncio.sleep(0)


async def test_reload_then_delete_during_generation_is_not_recreated(
    manager: SessionManager,
) -> None:
    release = asyncio.Event()
    provider = _BlockingProvider(release)
    _add_session(manager, "websocket:a")

    task = await _run_blocked_backfill(manager, provider)
    await _wait_for_call(provider)
    _reload(manager, "websocket:a")
    # Deletion retires the reloaded object; the backfill's object is not it.
    assert manager.delete_session("websocket:a") is True
    release.set()
    result = await task

    assert not manager._get_session_path("websocket:a").exists()
    assert manager.read_session_metadata("websocket:a") is None
    assert manager.get_cached("websocket:a") is None
    assert result.titled == 0


async def test_reload_append_and_evict_during_generation_keeps_messages(
    manager: SessionManager,
) -> None:
    release = asyncio.Event()
    provider = _BlockingProvider(release)
    _add_session(manager, "websocket:a")

    task = await _run_blocked_backfill(manager, provider)
    await _wait_for_call(provider)
    reloaded = _reload(manager, "websocket:a")
    reloaded.add_message("user", "message added after the reload")
    reloaded.add_message("assistant", "answer added after the reload")
    manager.save(reloaded, fsync=True)
    manager.invalidate("websocket:a")
    release.set()
    result = await task

    stored = manager.read_session_file("websocket:a")
    assert isinstance(stored, dict)
    contents = [m.get("content") for m in stored.get("messages", [])]
    assert "message added after the reload" in contents
    assert "answer added after the reload" in contents
    assert stored["metadata"]["title"] == TITLED_TEXT
    assert result.titled == 1


async def test_rename_through_a_reloaded_object_wins(manager: SessionManager) -> None:
    release = asyncio.Event()
    provider = _BlockingProvider(release)
    _add_session(manager, "websocket:a")

    task = await _run_blocked_backfill(manager, provider)
    await _wait_for_call(provider)
    _reload(manager, "websocket:a")
    assert manager.set_session_title("websocket:a", "Owner's name") == "updated"
    manager.invalidate("websocket:a")
    release.set()
    result = await task

    stored = manager.read_session_file("websocket:a")
    assert isinstance(stored, dict)
    assert stored["metadata"]["title"] == "Owner's name"
    assert stored["metadata"].get("title_user_defined") is True
    assert result.titled == 0


async def test_rejected_answer_after_reload_counts_the_attempt_on_disk(
    manager: SessionManager,
) -> None:
    release = asyncio.Event()
    provider = _BlockingProvider(release, content="Can you help me with ATR")
    _add_session(manager, "websocket:a", metadata={"title_generation_attempts": 1})

    task = await _run_blocked_backfill(manager, provider)
    await _wait_for_call(provider)
    reloaded = _reload(manager, "websocket:a")
    reloaded.add_message("user", "message added after the reload")
    manager.save(reloaded, fsync=True)
    release.set()
    result = await task

    stored = manager.read_session_file("websocket:a")
    assert isinstance(stored, dict)
    assert stored["metadata"]["title_generation_attempts"] == 2
    assert "title" not in stored["metadata"]
    contents = [m.get("content") for m in stored.get("messages", [])]
    assert "message added after the reload" in contents
    # The live (reloaded) object carries the same counter, so its next save
    # cannot write the old value back.
    assert reloaded.metadata["title_generation_attempts"] == 2
    assert result.rejected == 1


# -- Review 2, P2: the scan never blocks the gateway's event loop --------------


def _add_many(manager: SessionManager, count: int, *, titled: bool) -> list[str]:
    keys: list[str] = []
    for index in range(count):
        key = f"websocket:{'titled' if titled else 'open'}-{index:04d}"
        session = manager.get_or_create(key)
        if titled:
            session.metadata["title"] = f"Existing name {index}"
        session.add_message("user", USER_TEXT)
        session.add_message("assistant", "answer")
        manager.save(session)
        keys.append(key)
    # The backfill must find these on disk, not in the cache.
    for key in keys:
        manager.invalidate(key)
    return keys


async def _run_with_ticker(coro: Any) -> tuple[Any, int]:
    """Run *coro* next to a ticker; return its result and the ticks it saw."""
    ticks = 0
    done = False

    async def ticker() -> None:
        nonlocal ticks
        while not done:
            ticks += 1
            await asyncio.sleep(0)

    ticker_task = asyncio.create_task(ticker())
    await asyncio.sleep(0)
    before = ticks
    try:
        result = await coro
    finally:
        done = True
    during = ticks - before
    await ticker_task
    return result, during


@pytest.mark.parametrize("dry_run", [True, False])
async def test_scan_yields_to_the_loop_and_skips_titled_transcripts(
    manager: SessionManager,
    monkeypatch: pytest.MonkeyPatch,
    dry_run: bool,
) -> None:
    titled_keys = set(_add_many(manager, 300, titled=True))
    _add_many(manager, 2, titled=False)

    transcript_reads: list[str] = []
    for name in ("read_session_file", "get_or_create", "read_session_snapshot"):
        original = getattr(manager, name)

        def spy(key: str, *args: Any, _original: Any = original, **kwargs: Any) -> Any:
            transcript_reads.append(key)
            return _original(key, *args, **kwargs)

        monkeypatch.setattr(manager, name, spy)

    provider = _FakeTitleProvider()
    result, ticks = await _run_with_ticker(
        backfill_titles(
            manager,
            _default_runtime({None: _Runtime(provider, "test-model")}),
            limit=200,
            dry_run=dry_run,
            sleep_s=0,
        )
    )

    assert result.scanned == 302
    assert result.candidates == 2
    assert result.titled == (0 if dry_run else 2)
    # The loop got a turn on every row, not once at the end of the scan.
    assert ticks >= 302
    # An already-titled chat is decided from its metadata alone.
    assert titled_keys.isdisjoint(transcript_reads)
