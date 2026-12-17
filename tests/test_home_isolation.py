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


def test_leak_check_does_not_attribute_a_run_whose_name_only_shares_a_prefix(
    home_isolation, tmp_path
) -> None:
    # Two runs side by side, ``run`` and ``run2``: containment is by path
    # component, so the neighbour's folder is not ours.
    sessions = tmp_path / "real" / ".nanobot" / "sessions"
    ours = tmp_path / "run"
    neighbour = tmp_path / "run2"
    (sessions / "theirs").mkdir(parents=True)
    (sessions / "theirs" / ".workspace").write_text(str(neighbour / "test_y0"))

    assert home_isolation.attributable_new_entries(sessions, frozenset(), (ours,)) == []


def test_leak_check_ignores_symlinked_markers(home_isolation, tmp_path) -> None:
    sessions = tmp_path / "sessions"
    ours = tmp_path / "run"
    (sessions / "ns").mkdir(parents=True)
    target = tmp_path / "target"
    target.write_text(str(ours))
    (sessions / "ns" / ".workspace").symlink_to(target)
    assert home_isolation.attributable_new_entries(sessions, frozenset(), (ours,)) == []


# --- review follow-ups -------------------------------------------------------


def _tiktoken_cache_dir() -> str:
    """Where ``tiktoken.load.read_file_cached`` would cache right now."""
    if "TIKTOKEN_CACHE_DIR" in os.environ:
        return os.environ["TIKTOKEN_CACHE_DIR"]
    if "DATA_GYM_CACHE_DIR" in os.environ:
        return os.environ["DATA_GYM_CACHE_DIR"]
    return os.path.join(tempfile.gettempdir(), "data-gym-cache")


def test_tiktoken_cache_stays_where_it_was_before_the_redirect(home_isolation) -> None:
    cache_dir = _tiktoken_cache_dir()
    assert cache_dir == home_isolation.tiktoken_cache_dir
    assert cache_dir == "" or not _under(Path(cache_dir), home_isolation.temp_root)


def test_import_time_constant_list_matches_a_static_scan(home_isolation) -> None:
    package_root = Path(__file__).resolve().parents[1] / "nanobot"
    found = home_isolation.scan_import_time_path_constants(package_root)
    assert found == home_isolation.import_time_path_constants


def test_import_time_constants_are_checked(home_isolation, monkeypatch) -> None:
    server = pytest.importorskip("nanobot.dashboard.server")
    assert home_isolation.import_time_problems(home_isolation.run_roots) == []
    real = home_isolation.real_sessions_dirs[0].parent
    monkeypatch.setattr(server, "_NANOBOT_DIR", real)
    problems = home_isolation.import_time_problems(home_isolation.run_roots)
    assert problems == [f"nanobot.dashboard.server._NANOBOT_DIR: {real}"]


@pytest.mark.parametrize("how", ["delenv", "clear"])
def test_home_without_home_env_stays_in_the_temp_home(home_isolation, monkeypatch, how) -> None:
    if os.name != "posix":
        pytest.skip("the passwd fallback is POSIX only")
    if how == "delenv":
        monkeypatch.delenv("HOME")
        resolved = _runtime_paths()
    else:
        from unittest.mock import patch

        with patch.dict(os.environ, {}, clear=True):
            resolved = _runtime_paths()
            resolved["expanduser"] = Path(os.path.expanduser("~"))
            resolved["media"] = paths.get_media_dir()
    for path in resolved.values():
        assert _under(path, home_isolation.session_home), path


def test_passwd_lookup_is_patched_only_for_the_current_user(home_isolation) -> None:
    if os.name != "posix":
        pytest.skip("POSIX only")
    import pwd

    me = pwd.getpwuid(os.getuid())
    assert me.pw_dir == str(home_isolation.session_home)
    assert pwd.getpwnam(me.pw_name).pw_dir == str(home_isolation.session_home)
    if os.getuid() != 0:
        assert pwd.getpwuid(0).pw_dir != str(home_isolation.session_home)


def test_unlistable_sessions_dir_is_reported_not_raised(home_isolation, tmp_path) -> None:
    if os.name != "posix" or os.getuid() == 0:
        pytest.skip("needs a non-root POSIX user")
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    sessions.chmod(0)
    try:
        assert home_isolation.list_entries(sessions) is None
        assert home_isolation.attributable_new_entries(sessions, None, (tmp_path,)) == []
    finally:
        sessions.chmod(0o700)


def test_leak_check_skips_symlinked_namespaces(home_isolation, tmp_path) -> None:
    sessions = tmp_path / "sessions"
    ours = tmp_path / "run"
    real_ns = tmp_path / "elsewhere-ns"
    real_ns.mkdir()
    (real_ns / ".workspace").write_text(str(ours / "ws"))
    sessions.mkdir()
    (sessions / "ns").symlink_to(real_ns, target_is_directory=True)
    assert home_isolation.attributable_new_entries(sessions, frozenset(), (ours,)) == []


def test_leak_keeps_an_interrupted_or_internal_error_status(home_isolation) -> None:
    status = home_isolation.status_after_leak
    assert status(pytest.ExitCode.OK) == pytest.ExitCode.TESTS_FAILED
    assert status(pytest.ExitCode.TESTS_FAILED) == pytest.ExitCode.TESTS_FAILED
    assert status(pytest.ExitCode.INTERRUPTED) == pytest.ExitCode.INTERRUPTED
    assert status(pytest.ExitCode.INTERNAL_ERROR) == pytest.ExitCode.INTERNAL_ERROR
