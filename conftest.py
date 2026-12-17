"""Cross-suite test infrastructure."""

from __future__ import annotations

import os
import shutil
import ssl
import stat
import sys
import tempfile
from collections.abc import Callable, Iterator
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
# which reads ``HOME`` on POSIX and falls back to the passwd database when
# ``HOME`` is unset. The per-test ``_isolate_home_dir`` fixture below
# redirects ``HOME``, but a function-scoped monkeypatch is not enough on its
# own: a test that calls ``monkeypatch.undo()`` part-way through also undoes
# the fixture's patches, a test that clears the environment falls back to the
# passwd entry, and module-level constants computed at import time (during
# collection, before any fixture runs) would see the real home.
#
# Prevention: ``pytest_configure`` points ``HOME`` at a session-wide temporary
# home before any test module is imported (the per-test fixture layers a
# fresh home on top of it), makes the passwd lookup for the current user
# report that home too, and points ``tempfile`` at a run-owned temp root
# (keeping tiktoken's download cache where it was). ``pytest_sessionstart``
# then checks that ``Path.home()``, the runtime path helpers and the known
# import-time path constants of already-imported modules resolve under the
# temporary home, and stops the run if not.
#
# Detection: the real home is captured at conftest import, before anything is
# redirected. At session end, every new entry in the real sessions folder
# whose ``.workspace`` marker points under this run's temp roots fails the
# run. Entries created by other processes (other test runs, a live runtime)
# point elsewhere and are ignored. Only that marker file is read.
#
# Not covered: a subprocess started with a scrubbed environment (no ``HOME``)
# runs outside this process's passwd patch and resolves the real home.

HOME_GUARD_SKIP_ENV = "NANOBOT_TEST_SKIP_HOME_GUARD"
_MARKER_MAX_BYTES = 4096

# Module-level constants in the package that are computed from the home or
# data directory when the module is imported. Kept in sync with the package
# by ``tests/test_home_isolation.py`` (a static scan), so a new one cannot be
# added without being checked here.
IMPORT_TIME_PATH_CONSTANTS: dict[str, tuple[str, ...]] = {
    "nanobot.dashboard.server": (
        "_ARCHITECTURE_FILE",
        "_AUDIT_FILE",
        "_CONFIG_FILE",
        "_CRON_JOBS_FILE",
        "_HISTORY_FILE",
        "_MEMORY_DIR",
        "_MEMORY_FILE",
        "_NANOBOT_DIR",
        "_PENDING_MESSAGES_FILE",
        "_SESSIONS_DIR",
        "_SKILLS_DIR",
        "_WORKSPACE_DIR",
    ),
}

# Calls whose result depends on the home or the runtime data directory.
_HOME_DERIVED_CALLS = frozenset(
    {
        "home",
        "expanduser",
        "get_config_path",
        "get_data_dir",
        "get_data_path",
        "get_runtime_subdir",
        "get_media_dir",
        "get_cron_dir",
        "get_logs_dir",
        "get_webui_dir",
        "get_workspace_path",
        "get_cli_history_path",
        "get_legacy_sessions_dir",
    }
)


def scan_import_time_path_constants(package_root: Path) -> dict[str, tuple[str, ...]]:
    """Statically find module-level assignments derived from the home directory.

    A constant counts when its value calls one of ``_HOME_DERIVED_CALLS`` or
    uses an earlier such constant of the same module. Test modules are skipped.
    """
    import ast

    found: dict[str, tuple[str, ...]] = {}
    for source in sorted(package_root.rglob("*.py")):
        relative = source.relative_to(package_root.parent)
        if "tests" in relative.parts:
            continue
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
        tainted: set[str] = set()
        statements = list(tree.body)
        while statements:
            node = statements.pop(0)
            if isinstance(node, (ast.If, ast.Try)):
                nested = [*node.body, *node.orelse]
                if isinstance(node, ast.Try):
                    nested += [*node.finalbody, *(s for h in node.handlers for s in h.body)]
                statements[:0] = nested
                continue
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets, value = [node.target], node.value
            else:
                continue
            derived = False
            for sub in ast.walk(value):
                if isinstance(sub, ast.Call):
                    func = sub.func
                    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                    derived = derived or name in _HOME_DERIVED_CALLS
                elif isinstance(sub, ast.Name) and sub.id in tainted:
                    derived = True
            if derived:
                tainted.update(t.id for t in targets if isinstance(t, ast.Name))
        if tainted:
            module = ".".join(relative.with_suffix("").parts).removesuffix(".__init__")
            found[module] = tuple(sorted(tainted))
    return found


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


def list_entries(directory: Path) -> frozenset[str] | None:
    """Return the entry names of ``directory``.

    Empty when it does not exist; ``None`` when it exists but cannot be
    listed (for example a home inherited from another user).
    """
    try:
        return frozenset(os.listdir(directory))
    except (FileNotFoundError, NotADirectoryError):
        return frozenset()
    except OSError:
        return None


def _is_under(path: Path, roots: tuple[Path, ...]) -> bool:
    resolved = path.resolve(strict=False)
    return any(resolved.is_relative_to(root.resolve(strict=False)) for root in roots)


def read_workspace_marker(entry: Path) -> Path | None:
    """Read a session namespace's ``.workspace`` marker, and nothing else.

    Symlinked namespaces and markers are skipped, never followed.
    """
    try:
        if not stat.S_ISDIR(entry.lstat().st_mode):
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(entry / ".workspace", flags)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            raw = os.read(fd, _MARKER_MAX_BYTES)
        finally:
            os.close(fd)
        text = raw.decode("utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return Path(text) if text else None


def attributable_new_entries(
    sessions_dir: Path, before: frozenset[str] | None, roots: tuple[Path, ...]
) -> list[str]:
    """Describe new namespaces in ``sessions_dir`` whose marker points under ``roots``."""
    after = list_entries(sessions_dir)
    if before is None or after is None:
        return []
    leaks: list[str] = []
    for name in sorted(after - before):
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


def import_time_problems(roots: tuple[Path, ...]) -> list[str]:
    """Return import-time path constants of loaded modules that resolve outside ``roots``."""
    problems: list[str] = []
    for module_name, names in IMPORT_TIME_PATH_CONSTANTS.items():
        module = sys.modules.get(module_name)
        if module is None:
            continue
        for name in names:
            value = getattr(module, name, None)
            if isinstance(value, (str, os.PathLike)) and not _is_under(Path(value), roots):
                problems.append(f"{module_name}.{name}: {value}")
    return problems


def _tiktoken_cache_dir() -> str:
    """Where tiktoken caches downloads, resolved as ``tiktoken.load`` does."""
    for var in ("TIKTOKEN_CACHE_DIR", "DATA_GYM_CACHE_DIR"):
        if var in os.environ:
            return os.environ[var]
    return os.path.join(tempfile.gettempdir(), "data-gym-cache")


def _install_passwd_home(home: Path) -> Callable[[], None]:
    """Make the passwd lookup for the current user report ``home``.

    ``os.path.expanduser`` (and so ``Path.home()``) falls back to the passwd
    entry when ``HOME`` is unset. Other users' entries are left untouched.
    Returns a function that restores the original lookups.
    """
    if os.name != "posix":
        return lambda: None
    import pwd

    uid = os.getuid()
    original_getpwuid, original_getpwnam = pwd.getpwuid, pwd.getpwnam

    def _redirect(entry: pwd.struct_passwd) -> pwd.struct_passwd:
        if entry.pw_uid != uid:
            return entry
        fields = list(entry)
        fields[5] = str(home)
        return pwd.struct_passwd(fields)

    def getpwuid(user_id: int) -> pwd.struct_passwd:
        return _redirect(original_getpwuid(user_id))

    def getpwnam(name: str) -> pwd.struct_passwd:
        return _redirect(original_getpwnam(name))

    pwd.getpwuid, pwd.getpwnam = getpwuid, getpwnam

    def restore() -> None:
        pwd.getpwuid, pwd.getpwnam = original_getpwuid, original_getpwnam

    return restore


def status_after_leak(current: int) -> int:
    """Fail a run that leaked, without hiding an interruption or internal error."""
    return pytest.ExitCode.TESTS_FAILED if int(current) == pytest.ExitCode.OK else current


_SESSION_HOME_KEY = pytest.StashKey[Path]()
_TEMP_ROOT_KEY = pytest.StashKey[Path]()
_TIKTOKEN_CACHE_KEY = pytest.StashKey[str]()
_ORIGINAL_ENV_KEY = pytest.StashKey[dict[str, str | None]]()
_ORIGINAL_TEMPDIR_KEY = pytest.StashKey[str | None]()
_RESTORE_PASSWD_KEY = pytest.StashKey[Callable[[], None]]()
_GUARD_BEFORE_KEY = pytest.StashKey[dict[Path, frozenset[str] | None]]()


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
    """Point ``HOME``, the passwd home and ``tempfile`` at run-owned temp dirs.

    Runs after pytest's own ``tmp_path_factory`` is configured, and before
    collection imports any test module (and with it any ``nanobot`` module
    that resolves paths at import time).
    """
    if _guard_enabled(config):
        config.stash[_GUARD_BEFORE_KEY] = {path: list_entries(path) for path in _REAL_SESSIONS_DIRS}

    config.stash[_ORIGINAL_TEMPDIR_KEY] = tempfile.tempdir
    # Resolve before tempfile moves: tiktoken's default cache lives under the
    # system temp dir, and runs should keep reusing it (offline runs need it).
    tiktoken_cache = _tiktoken_cache_dir()
    config.stash[_TIKTOKEN_CACHE_KEY] = tiktoken_cache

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
    changed["TIKTOKEN_CACHE_DIR"] = tiktoken_cache
    config.stash[_ORIGINAL_ENV_KEY] = {var: os.environ.get(var) for var in changed}
    os.environ.update(changed)
    tempfile.tempdir = str(temp_root)
    config.stash[_RESTORE_PASSWD_KEY] = _install_passwd_home(session_home)


def pytest_sessionstart(session: pytest.Session) -> None:
    session_home = session.config.stash[_SESSION_HOME_KEY]
    problems = isolation_problems(session_home) + import_time_problems((session_home,))
    if problems:
        pytest.exit(
            "home isolation is not in effect; these paths resolve outside the "
            "temporary home:\n  " + "\n  ".join(problems),
            returncode=pytest.ExitCode.USAGE_ERROR,
        )


def pytest_unconfigure(config: pytest.Config) -> None:
    restore_passwd = config.stash.get(_RESTORE_PASSWD_KEY, None)
    if restore_passwd is not None:
        restore_passwd()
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


def _unwatched_sessions_dirs(config: pytest.Config) -> list[Path]:
    before = config.stash.get(_GUARD_BEFORE_KEY, {})
    return [path for path, names in before.items() if names is None or list_entries(path) is None]


@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")

    def emit(line: str, **markup: bool) -> None:
        if reporter is not None:
            reporter.write_line(line, **markup)
        else:  # pragma: no cover
            sys.stderr.write(line + "\n")

    for path in _unwatched_sessions_dirs(session.config):
        emit(f"REAL HOME GUARD: could not list {path}; it was not watched for leaks.", yellow=True)

    leaks = real_home_leaks(session.config)
    if not leaks:
        return
    emit("")
    emit(
        "REAL HOME GUARD: this test run created session folders under the real home:",
        red=True,
        bold=True,
    )
    for line in leaks:
        emit(f"  {line}", red=True, bold=True)
    emit("Tests must keep all runtime data under the temporary home.", red=True, bold=True)
    session.exitstatus = status_after_leak(session.exitstatus)


@pytest.fixture
def home_isolation(request: pytest.FixtureRequest) -> SimpleNamespace:
    """Expose the isolation state and the leak check to the suite's own tests."""
    config = request.config
    return SimpleNamespace(
        session_home=config.stash[_SESSION_HOME_KEY],
        temp_root=config.stash[_TEMP_ROOT_KEY],
        tiktoken_cache_dir=config.stash[_TIKTOKEN_CACHE_KEY],
        run_roots=_run_roots(config),
        real_sessions_dirs=_REAL_SESSIONS_DIRS,
        guard_active=_GUARD_BEFORE_KEY in config.stash,
        isolation_problems=isolation_problems,
        import_time_problems=import_time_problems,
        import_time_path_constants=IMPORT_TIME_PATH_CONSTANTS,
        scan_import_time_path_constants=scan_import_time_path_constants,
        attributable_new_entries=attributable_new_entries,
        list_entries=list_entries,
        status_after_leak=status_after_leak,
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
