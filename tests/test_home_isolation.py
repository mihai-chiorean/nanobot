"""The suite never resolves runtime paths under the real home directory (MIT-2408)."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

from nanobot.config import paths
from nanobot.config.loader import get_config_path
from nanobot.session.manager import SessionManager
from nanobot.utils import helpers


def _under(path: Path, root: Path) -> bool:
    return Path(path).resolve(strict=False).is_relative_to(root.resolve(strict=False))


def _assert_isolated(path: Path, home_isolation) -> None:
    assert any(_under(path, root) for root in home_isolation.run_roots), (
        f"{path} is outside this run's temp roots {home_isolation.run_roots}"
    )
    for real in home_isolation.real_sessions_dirs:
        assert not _under(path, real.parent), f"{path} resolves under the real {real.parent}"


def _runtime_paths() -> dict[str, Path]:
    return {
        "home": Path.home(),
        "config": get_config_path(),
        "data": paths.get_data_dir(),
        "legacy_sessions": paths.get_legacy_sessions_dir(),
        "default_workspace": paths.get_workspace_path(),
        "cli_history": paths.get_cli_history_path(),
        "helpers_data": helpers.get_data_path(),
        "helpers_workspace": helpers.get_workspace_path(),
    }


def test_path_helpers_resolve_under_the_temp_root(home_isolation) -> None:
    for path in _runtime_paths().values():
        _assert_isolated(path, home_isolation)


def test_session_start_check_finds_no_problems(home_isolation, monkeypatch) -> None:
    # Inside a test HOME is the per-test home; check the session-level layer.
    monkeypatch.setenv("HOME", str(home_isolation.session_home))
    assert home_isolation.isolation_problems(home_isolation.session_home) == []


def test_session_start_check_reports_paths_outside_the_temp_home(home_isolation, tmp_path) -> None:
    problems = home_isolation.isolation_problems(tmp_path / "elsewhere")
    assert any(problem.startswith("Path.home(): ") for problem in problems)
    assert any(problem.startswith("legacy sessions dir: ") for problem in problems)


def test_tempfile_uses_the_run_temp_root(home_isolation) -> None:
    with tempfile.TemporaryDirectory() as directory:
        assert _under(Path(directory), home_isolation.temp_root)
    assert _under(Path(tempfile.gettempdir()), home_isolation.temp_root)


def test_monkeypatch_undo_falls_back_to_the_session_home(
    home_isolation, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``monkeypatch.undo()`` drops the per-test fixtures' patches too.

    What remains must still be the session-wide temporary home, so the
    session manager's default root and legacy fallback stay isolated.
    """
    monkeypatch.undo()
    assert Path(os.environ["HOME"]) == home_isolation.session_home
    for path in _runtime_paths().values():
        _assert_isolated(path, home_isolation)

    manager = SessionManager(tmp_path / "workspace")
    assert _under(manager.sessions_dir, home_isolation.session_home)
    assert _under(manager.legacy_sessions_dir, home_isolation.session_home)


def test_session_manager_writes_under_the_temp_root(home_isolation, tmp_path) -> None:
    manager = SessionManager(tmp_path / "workspace")
    session = manager.get_or_create("cli:direct")
    session.messages.append({"role": "user", "content": "hi"})
    manager.save(session)
    _assert_isolated(manager.sessions_dir, home_isolation)
    _assert_isolated(manager.legacy_sessions_dir, home_isolation)


def test_import_time_constants_use_the_session_home(home_isolation) -> None:
    server = pytest.importorskip("nanobot.dashboard.server")
    _assert_isolated(server._NANOBOT_DIR, home_isolation)


def test_leak_check_watches_the_real_home_not_the_temp_one(home_isolation) -> None:
    assert home_isolation.real_sessions_dirs
    for real in home_isolation.real_sessions_dirs:
        assert real.parts[-2:] == (".nanobot", "sessions")
        assert not any(_under(real, root) for root in home_isolation.run_roots)


def test_leak_check_finds_nothing_so_far(home_isolation) -> None:
    if not home_isolation.guard_active:
        pytest.skip("leak check disabled (xdist worker or explicit opt-out)")
    assert home_isolation.real_home_leaks() == []


def test_leak_check_attributes_new_entries_by_their_marker(home_isolation, tmp_path) -> None:
    sessions = tmp_path / "real" / ".nanobot" / "sessions"
    ours = tmp_path / "run"
    elsewhere = tmp_path / "other-run"
    check = home_isolation.attributable_new_entries

    assert home_isolation.list_entries(sessions) == frozenset()
    assert check(sessions, frozenset(), (ours,)) == []

    (sessions / "existing").mkdir(parents=True)
    (sessions / "existing" / ".workspace").write_text(str(ours / "old"))
    before = home_isolation.list_entries(sessions)
    assert check(sessions, before, (ours,)) == []

    (sessions / "mine").mkdir()
    (sessions / "mine" / ".workspace").write_text(str(ours / "test_x0" / "after") + "\n")
    (sessions / "theirs").mkdir()
    (sessions / "theirs" / ".workspace").write_text(str(elsewhere / "test_y0"))
    (sessions / "no-marker").mkdir()
    (sessions / "lock").write_text("")

    leaks = check(sessions, before, (ours,))
    assert leaks == [f"{sessions / 'mine'} (workspace {ours / 'test_x0' / 'after'})"]


def test_leak_check_ignores_symlinked_markers(home_isolation, tmp_path) -> None:
    sessions = tmp_path / "sessions"
    ours = tmp_path / "run"
    (sessions / "ns").mkdir(parents=True)
    target = tmp_path / "target"
    target.write_text(str(ours))
    (sessions / "ns" / ".workspace").symlink_to(target)
    assert home_isolation.attributable_new_entries(sessions, frozenset(), (ours,)) == []
