"""MIT-2256: CLI backfill of WebUI titles for existing untitled chats."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from nanobot.cli.title_backfill import backfill_titles
from nanobot.config.loader import load_config
from nanobot.providers.base import LLMResponse
from nanobot.session.manager import SessionManager

TITLED_TEXT = "ATR acquisition diligence"
USER_TEXT = "can you help me work through the ATR deal diligence"


def asyncio_run(coro: Any) -> Any:
    return asyncio.run(coro)


class _FakeTitleProvider:
    """Records chat calls; returns a fixed title or raises, per configuration."""

    def __init__(self, *, content: str = TITLED_TEXT, error: Exception | None = None) -> None:
        self.content = content
        self.error = error
        self.calls: list[list[dict[str, Any]]] = []

    async def chat_stream_with_retry(
        self, messages: list[dict[str, Any]], **kwargs: Any
    ) -> LLMResponse:
        assert isinstance(messages, list) and messages
        self.calls.append(messages)
        if self.error is not None:
            raise self.error
        return LLMResponse(content=self.content, tool_calls=[], finish_reason="stop")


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
    messages: list[tuple[str, str]] | None = None,
) -> None:
    session = manager.get_or_create(key)
    if metadata:
        session.metadata.update(metadata)
    for role, text in messages or [("user", USER_TEXT), ("assistant", "answer")]:
        session.add_message(role, text)
    manager.save(session, fsync=True)


def test_backfill_titles_only_untitled_titleable_sessions(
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
    result = asyncio_run(
        backfill_titles(
            manager,
            provider,  # type: ignore[arg-type]
            "test-model",
            limit=200,
            dry_run=False,
            sleep_s=0,
        )
    )

    assert result.scanned == 8
    assert result.candidates == 3
    # Newest first (sidebar order); a/b/c were written in that order.
    assert result.candidate_keys == ["websocket:c", "websocket:b", "websocket:a"]
    assert [messages[-1]["content"] for messages in provider.calls] == [
        "Name the subject of this chat for a sidebar.\n"
        "Rules:\n"
        "- 2 to 5 words, a noun phrase, most specific term first (a company, "
        "product, place, person or acronym from the chat).\n"
        "- Name the topic, not the request: never start with Help, Question, "
        "Request, Can you, How to, Please.\n"
        "- Same language as the user. No quotes. No ending punctuation.\n"
        "- Return only the title.\n"
        f'Example: "{USER_TEXT}" -> ATR acquisition diligence\n\n'
        f"User: {USER_TEXT}\nAssistant: answer",
    ] * 3
    assert result.titled == 3
    assert result.rejected == 0
    assert result.failed == 0
    for key in ("websocket:a", "websocket:b", "websocket:c"):
        stored = manager.read_session_file(key)
        assert isinstance(stored, dict)
        assert stored["metadata"]["title"] == TITLED_TEXT
    # The skipped sessions must be untouched: no title stored anywhere else.
    for key in ("websocket:renamed", "websocket:edited", "websocket:room",
                "cli:not-webui"):
        stored = manager.read_session_file(key)
        assert isinstance(stored, dict)
        assert "title" not in stored["metadata"]
    # The pre-titled session keeps its original name.
    titled_stored = manager.read_session_file("websocket:titled")
    assert isinstance(titled_stored, dict)
    assert titled_stored["metadata"]["title"] == "Existing name"


def test_backfill_titles_dry_run_makes_no_model_call(manager: SessionManager) -> None:
    _add_session(manager, "websocket:a")
    _add_session(manager, "websocket:b")
    _add_session(manager, "websocket:c")
    _add_session(manager, "websocket:titled", metadata={"title": "Existing name"})

    provider = _FakeTitleProvider()
    result = asyncio_run(
        backfill_titles(
            manager,
            provider,  # type: ignore[arg-type]
            "test-model",
            limit=200,
            dry_run=True,
            sleep_s=0,
        )
    )

    assert provider.calls == []
    assert result.attempted == 0
    assert result.titled == 0
    assert result.candidates == 3
    assert result.candidate_keys == ["websocket:c", "websocket:b", "websocket:a"]
    # A dry run must not write anything either.
    for key in ("websocket:a", "websocket:b", "websocket:c"):
        stored = manager.read_session_file(key)
        assert isinstance(stored, dict)
        assert "title" not in stored["metadata"]


def test_backfill_titles_limit_caps_model_calls(manager: SessionManager) -> None:
    for chat in ("a", "b", "c"):
        _add_session(manager, f"websocket:{chat}")

    provider = _FakeTitleProvider()
    result = asyncio_run(
        backfill_titles(
            manager,
            provider,  # type: ignore[arg-type]
            "test-model",
            limit=2,
            dry_run=False,
            sleep_s=0,
        )
    )

    assert result.candidates == 2
    assert len(provider.calls) == 2
    assert result.titled == 2
    titled_keys = {key for key in ("websocket:a", "websocket:b", "websocket:c")
                   if "title" in (manager.read_session_file(key) or {}).get("metadata", {})}
    assert len(titled_keys) == 2


def test_backfill_titles_counts_failures_and_continues(manager: SessionManager) -> None:
    _add_session(manager, "websocket:a")
    _add_session(manager, "websocket:b")
    _add_session(manager, "websocket:c")

    provider = _FakeTitleProvider(error=RuntimeError("provider down"))
    result = asyncio_run(
        backfill_titles(
            manager,
            provider,  # type: ignore[arg-type]
            "test-model",
            limit=200,
            dry_run=False,
            sleep_s=0,
        )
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


def test_backfill_titles_counts_rejected_answers_separately(
    manager: SessionManager,
) -> None:
    _add_session(manager, "websocket:a")
    _add_session(manager, "websocket:b")

    # A real answer shaped like the request is rejected by the live guard and
    # burns an attempt; it must be counted as rejected, not failed.
    provider = _FakeTitleProvider(content="can you help me work through the ATR deal diligence")
    result = asyncio_run(
        backfill_titles(
            manager,
            provider,  # type: ignore[arg-type]
            "test-model",
            limit=200,
            dry_run=False,
            sleep_s=0,
        )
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


def test_backfill_titles_mixed_failure_then_success(manager: SessionManager) -> None:
    _add_session(manager, "websocket:a")
    _add_session(manager, "websocket:b")

    class _FlakyProvider(_FakeTitleProvider):
        async def chat_stream_with_retry(
            self, messages: list[dict[str, Any]], **kwargs: Any
        ) -> LLMResponse:
            self.calls.append(messages)
            if len(self.calls) == 1:
                raise RuntimeError("first call fails")
            return LLMResponse(content=self.content, tool_calls=[], finish_reason="stop")

    provider = _FlakyProvider()
    result = asyncio_run(
        backfill_titles(
            manager,
            provider,  # type: ignore[arg-type]
            "test-model",
            limit=200,
            dry_run=False,
            sleep_s=0,
        )
    )

    assert len(provider.calls) == 2
    assert result.failed == 1
    assert result.titled == 1
    assert "title" not in (manager.read_session_file("websocket:b") or {}).get("metadata", {})
    assert (manager.read_session_file("websocket:a") or {}).get("metadata", {}).get(
        "title"
    ) == TITLED_TEXT


def test_backfill_titles_skips_sessions_without_user_message(
    manager: SessionManager,
) -> None:
    _add_session(manager, "websocket:assistant-only",
                 messages=[("assistant", "unsolicited answer")])

    provider = _FakeTitleProvider()
    result = asyncio_run(
        backfill_titles(
            manager,
            provider,  # type: ignore[arg-type]
            "test-model",
            limit=200,
            dry_run=False,
            sleep_s=0,
        )
    )

    assert result.candidates == 0
    assert provider.calls == []


def _command_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, SessionManager, Path]:
    """Config + manager wired exactly like the command builds them.

    ``_load_runtime_config`` is replaced with a config loaded from a temp
    instance directory, and sessions are written into that instance's
    sessions root — the same namespace ``runtime_data_dir / "sessions"`` the
    command reads, mirroring how the gateway namespaces a config-file run.
    """
    from nanobot.cli import commands

    monkeypatch.setattr("nanobot.config.paths.get_data_dir", lambda: tmp_path)
    monkeypatch.setattr(
        "nanobot.webui.session_list_index.get_webui_dir", lambda: tmp_path / "webui"
    )
    workspace = tmp_path / "workspace"
    config = load_config(tmp_path / "instance" / "config.json")
    config.agents.defaults.workspace = str(workspace)
    manager = SessionManager(
        workspace, sessions_root=tmp_path / "instance" / "sessions"
    )
    monkeypatch.setattr(commands, "_load_runtime_config", lambda *_args: config)
    return config, manager, tmp_path / "instance" / "sessions"


def _commands_app() -> Any:
    from nanobot.cli import commands

    return commands.app


def test_sessions_backfill_titles_command_titles_and_prints_no_title_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, manager, _sessions_root = _command_env(tmp_path, monkeypatch)
    _add_session(manager, "websocket:cmd")
    _add_session(manager, "websocket:titled", metadata={"title": "Existing name"})

    fake = _FakeTitleProvider()
    import nanobot.providers.factory as factory

    monkeypatch.setattr(factory, "make_provider", lambda _config: fake)

    result = CliRunner().invoke(_commands_app(), ["sessions", "backfill-titles"])

    assert result.exit_code == 0, result.output
    assert "titled 1" in result.output
    # Owner data never lands in stdout: no titles, no message text.
    assert TITLED_TEXT not in result.output
    assert USER_TEXT not in result.output
    assert "websocket:cmd" in result.output
    stored = manager.read_session_file("websocket:cmd")
    assert isinstance(stored, dict)
    assert stored["metadata"]["title"] == TITLED_TEXT
    other = manager.read_session_file("websocket:titled")
    assert isinstance(other, dict)
    assert other["metadata"]["title"] == "Existing name"
    assert config.agents.defaults.workspace == str(tmp_path / "workspace")


def test_sessions_backfill_titles_command_dry_run_reports_candidates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _config, manager, _sessions_root = _command_env(tmp_path, monkeypatch)
    _add_session(manager, "websocket:dry")
    _add_session(manager, "websocket:titled", metadata={"title": "Existing name"})

    fake = _FakeTitleProvider()
    import nanobot.providers.factory as factory

    monkeypatch.setattr(factory, "make_provider", lambda _config: fake)

    result = CliRunner().invoke(
        _commands_app(), ["sessions", "backfill-titles", "--dry-run"]
    )

    assert result.exit_code == 0, result.output
    assert fake.calls == []
    assert "candidate" in result.output
    assert "websocket:dry" in result.output
    # Owner data never lands in stdout, and a dry run writes nothing.
    assert TITLED_TEXT not in result.output
    assert USER_TEXT not in result.output
    stored = manager.read_session_file("websocket:dry")
    assert isinstance(stored, dict)
    assert "title" not in stored["metadata"]


def test_sessions_backfill_titles_command_exits_1_only_when_all_failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _config, manager, _sessions_root = _command_env(tmp_path, monkeypatch)
    _add_session(manager, "websocket:one")

    failing = _FakeTitleProvider(error=RuntimeError("provider down"))
    import nanobot.providers.factory as factory

    monkeypatch.setattr(factory, "make_provider", lambda _config: failing)

    all_failed = CliRunner().invoke(_commands_app(), ["sessions", "backfill-titles"])
    assert all_failed.exit_code == 1, all_failed.output
    assert "failed 1" in all_failed.output
    assert TITLED_TEXT not in all_failed.output
    assert USER_TEXT not in all_failed.output

    # A run with nothing to attempt must not fail: candidates exhausted
    # (the first run stored no titles, but the failure path burned no
    # attempt either, so the session is still a candidate) — replace the
    # provider with one that succeeds to show the exit code follows the
    # calls, not the candidate count.
    succeeding = _FakeTitleProvider()
    monkeypatch.setattr(factory, "make_provider", lambda _config: succeeding)
    recovered = CliRunner().invoke(_commands_app(), ["sessions", "backfill-titles"])
    assert recovered.exit_code == 0, recovered.output
    assert "titled 1" in recovered.output


def test_sessions_backfill_titles_command_mixed_failure_exits_0(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _config, manager, _sessions_root = _command_env(tmp_path, monkeypatch)
    _add_session(manager, "websocket:a")
    _add_session(manager, "websocket:b")

    class _FlakyProvider(_FakeTitleProvider):
        async def chat_stream_with_retry(
            self, messages: list[dict[str, Any]], **kwargs: Any
        ) -> LLMResponse:
            self.calls.append(messages)
            if len(self.calls) == 1:
                raise RuntimeError("first call fails")
            return LLMResponse(content=self.content, tool_calls=[], finish_reason="stop")

    import nanobot.providers.factory as factory

    monkeypatch.setattr(factory, "make_provider", lambda _config: _FlakyProvider())

    result = CliRunner().invoke(_commands_app(), ["sessions", "backfill-titles"])
    assert result.exit_code == 0, result.output
    assert "failed 1" in result.output
    assert "titled 1" in result.output
    assert TITLED_TEXT not in result.output
    assert USER_TEXT not in result.output
