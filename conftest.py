"""Cross-suite test infrastructure."""

from __future__ import annotations

import os
import shutil
import ssl
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import certifi
import pytest
from loguru import logger

# ---------------------------------------------------------------------------
# Home directory isolation and the real-home leak check (MIT-2408)
# ---------------------------------------------------------------------------
#
# Every runtime path fallback (config, data dir, sessions, legacy sessions,
# workspace, CLI history, dashboard constants) derives from ``Path.home()``,
# which reads ``HOME`` on POSIX. The per-test ``_isolate_home_dir`` fixture
# below redirects it, but a function-scoped monkeypatch is not enough on its
# own: a test that calls ``monkeypatch.undo()`` part-way through also undoes
# the fixture's patches, and module-level constants computed at import time
# (during collection, before any fixture runs) would see the real home.
#
# Prevention: ``pytest_configure`` points ``HOME`` at a session-wide temporary
# home before any test module is imported (the per-test fixture layers a
# fresh home on top of it), and points ``tempfile`` at a run-owned temp root.
# ``pytest_sessionstart`` then checks that ``Path.home()`` and the runtime
# path helpers resolve under the temporary home, and stops the run if not.
#
# Detection: the real home is captured at conftest import, before anything is
# redirected. At session end, every new entry in the real sessions folder
# whose ``.workspace`` marker points under this run's temp roots fails the
# run. Entries created by other processes (other test runs, a live runtime)
# point elsewhere and are ignored. Only that marker file is read.

HOME_GUARD_SKIP_ENV = "NANOBOT_TEST_SKIP_HOME_GUARD"
_MARKER_MAX_BYTES = 4096


def _real_home_dirs() -> tuple[Path, ...]:
    """Return every directory ``Path.home()`` could resolve to for this user."""
    candidates: list[str] = []
    for var in ("HOME", "USERPROFILE"):
        value = os.environ.get(var)
        if value:
            candidates.append(value)
    if os.name == "posix":
        try:
            import pwd

            candidates.append(pwd.getpwuid(os.getuid()).pw_dir)
        except (ImportError, KeyError, OSError):
            pass
    seen: dict[str, Path] = {}
    for value in candidates:
        path = Path(value).expanduser()
        seen.setdefault(os.path.normcase(os.path.abspath(path)), path)
    return tuple(seen.values())


# Captured at import, before pytest_configure redirects HOME.
_REAL_SESSIONS_DIRS: tuple[Path, ...] = tuple(
    home / ".nanobot" / "sessions" for home in _real_home_dirs()
)


def list_entries(directory: Path) -> frozenset[str]:
    """Return the entry names of ``directory`` (empty when it does not exist)."""
    try:
        return frozenset(os.listdir(directory))
    except (FileNotFoundError, NotADirectoryError):
        return frozenset()


def _is_under(path: Path, roots: tuple[Path, ...]) -> bool:
    resolved = path.resolve(strict=False)
    return any(resolved.is_relative_to(root.resolve(strict=False)) for root in roots)


def read_workspace_marker(entry: Path) -> Path | None:
    """Read a session namespace's ``.workspace`` marker, and nothing else."""
    marker = entry / ".workspace"
    try:
        if marker.is_symlink() or not marker.is_file():
            return None
        with marker.open("rb") as handle:
            raw = handle.read(_MARKER_MAX_BYTES)
        text = raw.decode("utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return Path(text) if text else None


def attributable_new_entries(
    sessions_dir: Path, before: frozenset[str], roots: tuple[Path, ...]
) -> list[str]:
    """Describe new namespaces in ``sessions_dir`` whose marker points under ``roots``."""
    leaks: list[str] = []
    for name in sorted(list_entries(sessions_dir) - before):
        workspace = read_workspace_marker(sessions_dir / name)
        if workspace is not None and _is_under(workspace, roots):
            leaks.append(f"{sessions_dir / name} (workspace {workspace})")
    return leaks


def isolation_problems(session_home: Path) -> list[str]:
    """Return every runtime home/data path that does not resolve under ``session_home``.

    Covers the parts of the real data dir that carry no ``.workspace`` marker
    (config, media, cron, logs, webui, CLI history, default workspace), which
    the session-end check cannot attribute.
    """
    from nanobot.config import paths
    from nanobot.config.loader import get_config_path

    candidates = {
        "Path.home()": Path.home(),
        "config path": get_config_path(),
        "data dir": get_config_path().parent,
        "legacy sessions dir": paths.get_legacy_sessions_dir(),
        "CLI history": paths.get_cli_history_path(),
        "default workspace": Path.home() / ".nanobot" / "workspace",
    }
    return [
        f"{name}: {path}"
        for name, path in candidates.items()
        if not _is_under(path, (session_home,))
    ]


_SESSION_HOME_KEY = pytest.StashKey[Path]()
_TEMP_ROOT_KEY = pytest.StashKey[Path]()
_ORIGINAL_ENV_KEY = pytest.StashKey[dict[str, str | None]]()
_ORIGINAL_TEMPDIR_KEY = pytest.StashKey[str | None]()
_GUARD_BEFORE_KEY = pytest.StashKey[dict[Path, frozenset[str]]]()


def _guard_enabled(config: pytest.Config) -> bool:
    if os.environ.get(HOME_GUARD_SKIP_ENV, "").strip() not in ("", "0"):
        return False
    # Under pytest-xdist the controller owns the check; workers only redirect.
    return not hasattr(config, "workerinput")


def _run_roots(config: pytest.Config) -> tuple[Path, ...]:
    roots = [config.stash[_SESSION_HOME_KEY], config.stash[_TEMP_ROOT_KEY]]
    factory = getattr(config, "_tmp_path_factory", None)
    if factory is not None:
        roots.append(factory.getbasetemp())
    return tuple(roots)


@pytest.hookimpl(trylast=True)
def pytest_configure(config: pytest.Config) -> None:
    """Point ``HOME`` and ``tempfile`` at run-owned temp dirs.

    Runs after pytest's own ``tmp_path_factory`` is configured, and before
    collection imports any test module (and with it any ``nanobot`` module
    that resolves paths at import time).
    """
    if _guard_enabled(config):
        config.stash[_GUARD_BEFORE_KEY] = {path: list_entries(path) for path in _REAL_SESSIONS_DIRS}

    factory = getattr(config, "_tmp_path_factory", None)
    if factory is not None:
        session_home = factory.mktemp("session-home", numbered=False)
    else:  # pragma: no cover - the tmpdir plugin is always active in this suite
        session_home = Path(tempfile.mkdtemp(prefix="nanobot-session-home-"))
    # A short root under the system temp dir, so tests that bind Unix sockets
    # under ``tempfile`` paths stay within the socket path length limit.
    temp_root = Path(tempfile.mkdtemp(prefix="nbtest-"))
    config.stash[_SESSION_HOME_KEY] = session_home
    config.stash[_TEMP_ROOT_KEY] = temp_root

    home_vars = ("HOME", "USERPROFILE") if os.name == "nt" else ("HOME",)
    changed = {var: str(session_home) for var in home_vars}
    changed["TMPDIR"] = str(temp_root)
    config.stash[_ORIGINAL_ENV_KEY] = {var: os.environ.get(var) for var in changed}
    config.stash[_ORIGINAL_TEMPDIR_KEY] = tempfile.tempdir
    os.environ.update(changed)
    tempfile.tempdir = str(temp_root)


def pytest_sessionstart(session: pytest.Session) -> None:
    problems = isolation_problems(session.config.stash[_SESSION_HOME_KEY])
    if problems:
        pytest.exit(
            "home isolation is not in effect; these paths resolve outside the "
            "temporary home:\n  " + "\n  ".join(problems),
            returncode=pytest.ExitCode.USAGE_ERROR,
        )


def pytest_unconfigure(config: pytest.Config) -> None:
    for var, value in config.stash.get(_ORIGINAL_ENV_KEY, {}).items():
        if value is None:
            os.environ.pop(var, None)
        else:
            os.environ[var] = value
    if _ORIGINAL_TEMPDIR_KEY in config.stash:
        tempfile.tempdir = config.stash[_ORIGINAL_TEMPDIR_KEY]
    temp_root = config.stash.get(_TEMP_ROOT_KEY, None)
    if temp_root is not None:
        shutil.rmtree(temp_root, ignore_errors=True)


def real_home_leaks(config: pytest.Config) -> list[str]:
    """Return new real session namespaces that this run created."""
    before = config.stash.get(_GUARD_BEFORE_KEY, None)
    if before is None:
        return []
    roots = _run_roots(config)
    leaks: list[str] = []
    for sessions_dir, names in before.items():
        leaks.extend(attributable_new_entries(sessions_dir, names, roots))
    return leaks


@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    leaks = real_home_leaks(session.config)
    if not leaks:
        return
    lines = [
        "",
        "REAL HOME GUARD: this test run created session folders under the real home:",
        *(f"  {line}" for line in leaks),
        "Tests must keep all runtime data under the temporary home.",
    ]
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    for line in lines:
        if reporter is not None:
            reporter.write_line(line, red=True, bold=True)
        else:  # pragma: no cover
            sys.stderr.write(line + "\n")
    session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.fixture
def home_isolation(request: pytest.FixtureRequest) -> SimpleNamespace:
    """Expose the isolation state and the leak check to the suite's own tests."""
    config = request.config
    return SimpleNamespace(
        session_home=config.stash[_SESSION_HOME_KEY],
        temp_root=config.stash[_TEMP_ROOT_KEY],
        run_roots=_run_roots(config),
        real_sessions_dirs=_REAL_SESSIONS_DIRS,
        guard_active=_GUARD_BEFORE_KEY in config.stash,
        isolation_problems=isolation_problems,
        attributable_new_entries=attributable_new_entries,
        list_entries=list_entries,
        real_home_leaks=lambda: real_home_leaks(config),
    )


@pytest.fixture(autouse=True)
def _isolate_nanobot_log_activation() -> Iterator[None]:
    """Keep CLI log settings from leaking into later tests in the same process."""
    logger.enable("nanobot")
    try:
        yield
    finally:
        logger.enable("nanobot")


@pytest.fixture(autouse=True)
def _isolate_home_dir(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Point HOME at a per-test temp dir so the suite never touches the real ~/.nanobot.

    MIT-1473: running the suite on a host with a live ``~/.nanobot`` wrote
    test rows into the owner's real ``audit.jsonl`` (on the ``cli``, ``api``,
    ``telegram`` and ``feishu`` channels) and left ~20 stray test namespace
    dirs under ``~/.nanobot/sessions``. Every one of those paths -- the
    default config path (``nanobot.config.loader.get_config_path``), the
    default workspace (``nanobot.config.paths.get_workspace_path`` /
    ``nanobot.utils.helpers``), the ``AuditLogger`` fallback log path
    (``nanobot.agent.tools.audit``), and the CLI history path -- falls back
    to ``Path.home() / ".nanobot"`` when nothing more specific is
    configured. ``Path.home()`` resolves via the ``HOME`` environment
    variable on POSIX, so redirecting ``HOME`` here covers every one of
    those fallbacks in one place instead of patching each call site.

    A test that needs a specific ``HOME`` (for example to assert on
    ``Path.home()`` directly) can still call
    ``monkeypatch.setenv("HOME", ...)`` itself -- that overrides this
    fixture's value for the rest of that test, and monkeypatch unwinds both
    in reverse order at teardown.

    Uses ``tmp_path_factory.mktemp`` rather than deriving a path from
    ``tmp_path`` for two reasons: it never nests under a test's own
    ``tmp_path`` (some tests assert that dir holds nothing they didn't put
    there), and its name is a fixed, generic basename plus a counter, not
    the test's nodeid -- a test named e.g. ``test_secrets_excluded`` would
    otherwise get a HOME path containing the substring "secrets", tripping
    up assertions that scan environment values for leaked secrets.

    This fixture sits on top of the session-wide temporary home set in
    ``pytest_configure``, so a test that calls ``monkeypatch.undo()`` falls
    back to that session home rather than the real one.
    """
    fake_home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(fake_home))
    yield


@pytest.fixture(autouse=True)
def _reset_active_config_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with no active config path, and restore that afterwards.

    Code under test calls ``set_config_path`` (a module global that moves the
    data dir and session root); without this, one test's value would decide
    where later tests' runtime data goes.
    """
    monkeypatch.setattr("nanobot.config.loader._current_config_path", None)


@pytest.fixture(autouse=True)
def _isolate_sessions_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Redirect session storage away from the real active config data directory.

    Session storage lives under the active runtime data root (outside the workspace,
    per ADR-0001), so without redirection tests would write into the real home.
    """
    runtime_root = tmp_path.parent / f"{tmp_path.name}-runtime-root"
    legacy_root = tmp_path.parent / f"{tmp_path.name}-legacy-sessions-root"

    def runtime_subdir(name: str) -> Path:
        path = runtime_root / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    monkeypatch.setattr(
        "nanobot.session.manager.get_runtime_subdir",
        runtime_subdir,
    )
    monkeypatch.setattr(
        "nanobot.session.manager.get_legacy_sessions_dir",
        lambda: legacy_root,
    )
    yield


@pytest.fixture(autouse=True)
def _isolate_pairing_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep channel pairing tests out of the user's active pairing store."""
    pairing_path = tmp_path / "pairing.json"
    monkeypatch.setattr(
        "nanobot.pairing.store._store_path",
        lambda: pairing_path,
    )


@pytest.fixture(scope="session", autouse=True)
def _use_windows_system_ca_for_default_http_clients() -> Iterator[None]:
    """Avoid reparsing certifi's CA bundle for every offline HTTP client.

    Loading certifi takes roughly 0.7 seconds per client on Windows. The test
    suite constructs hundreds of clients while mocking their I/O. System roots
    preserve certificate verification for accidental local requests; explicit
    ``cafile``, ``capath``, and ``cadata`` arguments still use the real loader.
    """
    if sys.platform != "win32":
        yield
        return

    original = ssl.create_default_context
    certifi_path = os.path.normcase(os.path.abspath(certifi.where()))

    def create_default_context(
        purpose: ssl.Purpose = ssl.Purpose.SERVER_AUTH,
        *,
        cafile: str | None = None,
        capath: str | None = None,
        cadata: str | bytes | None = None,
    ) -> ssl.SSLContext:
        requested_path = os.path.normcase(os.path.abspath(cafile)) if cafile else None
        if requested_path == certifi_path and capath is None and cadata is None:
            return original(purpose)
        return original(
            purpose,
            cafile=cafile,
            capath=capath,
            cadata=cadata,
        )

    ssl.create_default_context = create_default_context
    try:
        yield
    finally:
        ssl.create_default_context = original
