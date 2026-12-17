"""Session management for conversation history."""

import base64
import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
from collections import OrderedDict
from contextlib import contextmanager, suppress
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import (
    Any,
    Callable,
    Collection,
    Generator,
    Iterable,
    NotRequired,
    Protocol,
    TypedDict,
    cast,
)
from urllib.parse import quote
from weakref import WeakValueDictionary

from filelock import FileLock
from loguru import logger

from nanobot.config.paths import (
    get_legacy_sessions_dir,
    get_runtime_subdir,
    is_default_workspace,
)
from nanobot.providers.base import ProviderConversationState
from nanobot.runtime_context import (
    RUNTIME_CONTEXT_HISTORY_META,
    public_history_message,
)
from nanobot.session.ask_ledger import (
    ASK_LEDGER_RECORD_FIELD,
    ask_ledger_rev,
    refresh_ask_ledger,
    stored_ask_ledger,
)
from nanobot.session.history_visibility import HIDDEN_HISTORY_META, is_hidden_history_message
from nanobot.session.model_selection import SESSION_MODEL_PRESET_METADATA_KEY
from nanobot.session.summary import SUMMARY_CONTINUATION_TEXT, is_summary_checkpoint
from nanobot.utils.helpers import (
    content_with_media_breadcrumbs,
    ensure_dir,
    estimate_message_tokens,
    find_legal_message_start,
    recent_message_start_index,
    safe_filename,
    strip_think,
)
from nanobot.utils.subagent_channel_display import scrub_subagent_announce_body

SESSION_CACHE_MAX_SIZE = 128
_MESSAGE_TIME_PREFIX_RE = re.compile(r"^\[Message Time: [^\]]+\]\n?")
_LOCAL_IMAGE_BREADCRUMB_RE = re.compile(r"^\[image: (?:/|~)[^\]]+\]\s*$")
_TOOL_CALL_ECHO_RE = re.compile(r'^\s*(?:generate_image|message)\([^)]*\)\s*$')
_SESSION_PREVIEW_MAX_CHARS = 120
_SESSION_LIST_PREVIEW_MAX_RECORDS = 200
_SESSION_LIST_PREVIEW_MAX_CHARS = 1_000_000
_SESSION_DATA_ERRORS = (ValueError, TypeError, AttributeError, KeyError)
_RUNTIME_CHECKPOINT_DATA_ERRORS = (OSError, *_SESSION_DATA_ERRORS)
_PROVIDER_STATE_RECORD_TYPE = "provider_state"
_PROVIDER_STATE_RECORD_PREFIX_RE = re.compile(
    r'^\s*\{\s*"_type"\s*:\s*"provider_state"\s*(?:,|\})'
)
_RUNTIME_CHECKPOINT_KEY = "runtime_checkpoint"
_RUNTIME_CHECKPOINT_VERSION = 1
_RUNTIME_CHECKPOINT_SUFFIX = ".checkpoint.json"
_FORK_VOLATILE_METADATA_KEYS = {
    "goal_state",
    "pending_user_turn",
    "pending_user_turn_sources",
    "pending_user_followups",
    "runtime_checkpoint",
    "session_handle",
    "webui_recovery",
    "thread_goal",
    "title",
    "title_user_edited",
    "title_generation_attempts",
    "title_user_defined",
}
_WORKSPACE_STATE_DIR = ".nanobot"
_WORKSPACE_ID_FILE = "workspace-id"
_WORKSPACE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SESSION_MIGRATION_LOCK_TIMEOUT_SECONDS = 30
_SESSION_FILES_LOCK_FILENAME = ".session-files.lock"
_COPY_CHUNK_SIZE = 1024 * 1024
_PUBLISHED_FILE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_PUBLISHED_GRANTS_KEY = "published_file_grants"
_PUBLISHED_PROVENANCE_KEY = "published_file_provenance"
_PUBLISHED_MESSAGE_ID_KEY = "_published_message_id"
_MAX_PUBLISHED_FILE_BYTES = 2 * 1024 * 1024
# MIT-1827: the session's stored turn authority. Spelled out because
# ``nanobot.agent.turn_authority`` imports the agent package, which imports
# this module.
_TURN_AUTHORITY_METADATA_KEY = "turn_authority"
#: Loaded as the turn authority of a session whose stored outer metadata is
#: not an object. It is not a valid stored authority, so admission refuses
#: the session: the damaged record may have held a restriction, and reading
#: it as empty would drop it. Every later write keeps it.
DAMAGED_METADATA_AUTHORITY = "damaged-session-metadata"


def _stored_metadata(value: object) -> dict[str, Any]:
    """A metadata record's ``metadata`` object, failing closed when damaged."""
    if isinstance(value, dict):
        return cast(dict[str, Any], value)
    return {_TURN_AUTHORITY_METADATA_KEY: DAMAGED_METADATA_AUTHORITY}


class _RemoveMetadataKey:
    """Marker value for metadata updates: remove the key instead of writing it."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "REMOVE_METADATA_KEY"

    def __copy__(self) -> "_RemoveMetadataKey":
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> "_RemoveMetadataKey":
        return self


REMOVE_METADATA_KEY = _RemoveMetadataKey()


def apply_metadata_updates(metadata: dict[str, Any], updates: dict[str, Any]) -> None:
    """Apply *updates* to *metadata*; a ``REMOVE_METADATA_KEY`` value removes the key."""
    for key, value in updates.items():
        if value is REMOVE_METADATA_KEY:
            metadata.pop(key, None)
        else:
            metadata[key] = deepcopy(value)


def _json_object(value: object) -> dict[str, Any]:
    """Narrow a decoded JSON object while preserving its original values."""
    if not isinstance(value, dict):
        raise ValueError("session records must be JSON objects")
    return cast(dict[str, Any], value)


def _archive_offset(data: dict[str, Any]) -> int:
    """Read the Memory archive watermark across the field-name migration."""
    for key in ("last_archived", "last_consolidated"):
        offset = cast(object, data.get(key))
        if isinstance(offset, int) and not isinstance(offset, bool):
            return offset
    return 0


def _is_provider_state_record_line(line: str) -> bool:
    """Recognize the canonical private record without decoding its opaque payload."""
    return _PROVIDER_STATE_RECORD_PREFIX_RE.match(line) is not None


def _sanitize_assistant_replay_text(content: str) -> str:
    """Remove internal replay artifacts that the model may have copied before.

    These strings are useful as runtime/session metadata, but when they appear
    in assistant examples they become demonstrations for the model to repeat.
    """
    content = _MESSAGE_TIME_PREFIX_RE.sub("", content, count=1)
    lines = [
        line
        for line in content.splitlines()
        if not _LOCAL_IMAGE_BREADCRUMB_RE.match(line)
        and not _TOOL_CALL_ECHO_RE.match(line)
    ]
    return "\n".join(lines).strip()


def _text_preview(content: object) -> str:
    """Return compact display text for session lists."""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts: list[str] = []
        for block in cast(list[object], content):
            if isinstance(block, dict):
                block_data = cast(dict[object, object], block)
                if block_data.get("type") != "text":
                    continue
                value = block_data.get("text")
                if isinstance(value, str):
                    parts.append(value)
        text = " ".join(parts)
    else:
        return ""
    text = _sanitize_assistant_replay_text(text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > _SESSION_PREVIEW_MAX_CHARS:
        text = text[: _SESSION_PREVIEW_MAX_CHARS - 1].rstrip() + "…"
    return text


def _message_preview_text(message: dict[str, Any]) -> str:
    """Session list preview text; subagent inject blobs are shortened for display."""
    message = public_history_message(message)
    content = cast(object, message.get("content"))
    if message.get("injected_event") == "subagent_result" and isinstance(content, str):
        content = scrub_subagent_announce_body(content)
    return _text_preview(content)


def _metadata_title(metadata: object) -> str:
    if not isinstance(metadata, dict):
        return ""
    metadata_data = cast(dict[object, object], metadata)
    title = metadata_data.get("title")
    if not isinstance(title, str):
        return ""
    if metadata_data.get("title_user_edited") is True:
        return title
    return strip_think(title)


@dataclass(frozen=True)
class SessionPolicy:
    """Runtime rules that do not belong in durable session data."""

    persist: bool = True
    log_content: bool = True
    disabled_tools: frozenset[str] = frozenset()


@dataclass
class Session:
    """A conversation session."""

    key: str  # channel:chat_id
    messages: list[dict[str, Any]] = field(default_factory=list)
    created_at: datetime = field(default_factory=datetime.now)
    updated_at: datetime = field(default_factory=datetime.now)
    metadata: dict[str, Any] = field(default_factory=dict)
    # Keep the legacy storage name while persisted sessions and SDK callers migrate.
    last_consolidated: int = 0
    provider_state: ProviderConversationState | None = field(default=None, repr=False)
    # MIT-2368: derived ask_user ledger (``nanobot.session.ask_ledger``). Kept
    # beside ``metadata`` on the record's first line, recomputed from the
    # messages on every full write; ``None`` until first computed.
    ask_ledger: dict[str, Any] | None = field(default=None, repr=False, compare=False)
    policy: SessionPolicy = field(default_factory=SessionPolicy, repr=False, compare=False)
    # A background caller may retain this object beyond cache eviction/delete.
    # Never let that old object recreate a deleted conversation on its next save.
    deleted: bool = field(default=False, init=False, repr=False, compare=False)
    # MIT-1827: the session file as this object last wrote or read its turn
    # authority (inode, mtime, size). A different file means another writer:
    # the stored authority is merged from disk before it is used or saved.
    authority_file_signature: tuple[int, int, int] | None = field(
        default=None, init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        if not isinstance(cast(object, self.metadata), dict):
            self.metadata = _stored_metadata(self.metadata)
        if not isinstance(cast(object, self.provider_state), ProviderConversationState):
            self.provider_state = None
        # An out-of-range offset (corrupt metadata) would hide all history; reset it.
        last_consolidated = cast(object, self.last_consolidated)
        if (
            isinstance(last_consolidated, bool)
            or not isinstance(last_consolidated, int)
            or not 0 <= last_consolidated <= len(self.messages)
        ):
            self.last_consolidated = 0

    @property
    def last_archived(self) -> int:
        """End of the latest committed Memory checkpoint."""
        return self.last_consolidated

    @last_archived.setter
    def last_archived(self, value: int) -> None:
        self.last_consolidated = value

    def add_message(self, role: str, content: str, **kwargs: Any) -> None:
        """Add a message to the session."""
        msg = {
            "role": role,
            "content": content,
            "timestamp": datetime.now().isoformat(),
            **kwargs
        }
        self.messages.append(msg)
        self.updated_at = datetime.now()

    def commit_summary_checkpoint(
        self,
        summary: str,
        *,
        insert_at: int | None = None,
        last_active: datetime | None = None,
    ) -> None:
        """Replace replay before a hidden boundary while preserving the transcript."""
        boundary = len(self.messages) if insert_at is None else insert_at
        self.messages.insert(boundary, {
            "role": "user",
            "content": SUMMARY_CONTINUATION_TEXT,
            HIDDEN_HISTORY_META: True,
            "timestamp": datetime.now().isoformat(),
        })
        self.metadata["_last_summary"] = {
            "text": summary,
            "last_active": (last_active or self.updated_at).isoformat(),
        }
        self.last_archived = boundary

    def get_history(
        self,
        max_messages: int = 0,
        *,
        max_tokens: int = 0,
        extend_to_user: bool = False,
        include_runtime_context: bool = True,
    ) -> list[dict[str, Any]]:
        """Return recent replayable messages for LLM input.

        A committed summary checkpoint replaces its old prefix with the stored
        summary and resumes replay after its hidden boundary marker. The marker
        is not a user request and must not resume an old task on the next turn.
        A positive ``max_messages`` applies an additional caller-owned count limit.
        """
        replayable = self.messages[self.last_archived:]
        if max_messages <= 0:
            start_idx = 0
        else:
            start_idx = recent_message_start_index(
                replayable,
                max_messages,
                extend_to_user=extend_to_user,
            )
        sliced = replayable[start_idx:]

        # Avoid starting mid-turn when possible, except for proactive
        # assistant deliveries that the user may be replying to.
        for i, message in enumerate(sliced):
            if message.get("role") == "user":
                start = i
                if i > 0 and sliced[i - 1].get("_channel_delivery"):
                    start = i - 1
                sliced = sliced[start:]
                break

        # Drop orphan tool results at the front.
        start = find_legal_message_start(sliced)
        if start:
            sliced = sliced[start:]

        out: list[dict[str, Any]] = []
        for message in sliced:
            if message.get("_command") or is_summary_checkpoint(message):
                continue
            has_persisted_runtime_context = isinstance(
                message.get(RUNTIME_CONTEXT_HISTORY_META),
                dict,
            )
            if not include_runtime_context:
                message = public_history_message(message)
            content = message.get("content", "")
            role = message.get("role")
            if role == "assistant" and isinstance(content, str):
                content = _sanitize_assistant_replay_text(content)
            # Synthesize an ``[image: path]`` breadcrumb from the persisted
            # ``media`` kwarg so LLM replay still sees *something* where the
            # image used to be. Without this, an image-only user turn
            # replays as an empty user message — the assistant's reply then
            # looks like it's responding to nothing.
            content = content_with_media_breadcrumbs(
                role,
                content,
                message.get("media"),
            )
            cli_apps = cast(object, message.get("cli_apps"))
            if (
                include_runtime_context
                and not has_persisted_runtime_context
                and role == "user"
                and isinstance(cli_apps, list)
                and cli_apps
                and isinstance(content, str)
            ):
                cli_lines: list[str] = []
                for item in cast(list[object], cli_apps[:8]):
                    if not isinstance(item, dict):
                        continue
                    item_data = cast(dict[object, object], item)
                    name = str(item_data.get("name") or "").strip().lower()
                    if not name:
                        continue
                    entry_point = (
                        str(item_data.get("entry_point") or "unknown").strip() or "unknown"
                    )
                    cli_lines.append(
                        f"[CLI App Attachment: @{name}; tool=run_cli_app; entry_point={entry_point}; "
                        f"skill=skills/cli-app-{name}/SKILL.md]"
                    )
                if cli_lines:
                    breadcrumbs = "\n".join(cli_lines)
                    content = f"{content}\n{breadcrumbs}" if content else breadcrumbs
            if role == "assistant" and isinstance(content, str) and not content.strip():
                if not any(key in message for key in ("tool_calls", "reasoning_content", "thinking_blocks")):
                    continue
            entry: dict[str, Any] = {"role": message["role"], "content": content}
            for key in ("tool_calls", "tool_call_id", "name", "reasoning_content", "thinking_blocks"):
                if key in message:
                    entry[key] = message[key]
            out.append(entry)

        if max_tokens > 0 and out:
            kept: list[dict[str, Any]] = []
            used = 0
            for message in reversed(out):
                tokens = estimate_message_tokens(message)
                if kept and used + tokens > max_tokens:
                    break
                kept.append(message)
                used += tokens
            kept.reverse()

            # Keep history aligned to the first visible user turn.
            first_user = next((i for i, m in enumerate(kept) if m.get("role") == "user"), None)
            if first_user is not None:
                kept = kept[first_user:]
            else:
                # Tight token budgets can otherwise leave assistant-only tails.
                # If a user turn exists in the unsliced output, recover the
                # nearest one even if it slightly exceeds the token budget.
                recovered_user = next(
                    (i for i in range(len(out) - 1, -1, -1) if out[i].get("role") == "user"),
                    None,
                )
                if recovered_user is not None:
                    kept = out[recovered_user:]

            # And keep a legal tool-call boundary at the front.
            start = find_legal_message_start(kept)
            if start:
                kept = kept[start:]
            out = kept
        return out

    def clear(self) -> None:
        """Clear all messages and reset session to initial state."""
        self.messages = []
        self.last_archived = 0
        self.provider_state = None
        self.updated_at = datetime.now()
        self.metadata.pop("_last_summary", None)

class SessionPayload(TypedDict):
    key: str
    created_at: str | None
    updated_at: str | None
    metadata: dict[str, Any]
    messages: list[dict[str, Any]]


class SessionMetadataPayload(TypedDict):
    key: str
    created_at: str | None
    updated_at: str | None
    metadata: dict[str, Any]
    # MIT-2368: the record's stored ask ledger; absent when it has none
    # (a record written by a runtime without the ledger).
    ask_ledger: NotRequired[dict[str, Any]]


class SessionInfo(TypedDict):
    key: str
    created_at: str
    updated_at: str
    title: str
    preview: str
    path: str


@dataclass(frozen=True)
class _SessionFileSnapshot:
    digest: str
    size: int
    mtime_ns: int
    updated_at: float
    device: int
    inode: int


@dataclass(frozen=True)
class SessionRestoreResult:
    restored: int
    unchanged: int
    conflicts: tuple[Path, ...]


class SessionIndexer(Protocol):
    """Derived index fed by the durable session write path (Ziggy-local)."""

    def on_session_saved(self, session: "Session") -> None: ...

    def on_session_deleted(self, key: str) -> None: ...


class SessionStore(Protocol):
    def load(self, key: str) -> Session | None: ...

    def save(self, session: Session, *, fsync: bool = False) -> None: ...

    def delete(self, key: str) -> bool: ...

    def read(self, key: str) -> SessionPayload | None: ...

    def read_metadata(self, key: str) -> SessionMetadataPayload | None: ...

    def update_metadata(
        self,
        key: str,
        updates: dict[str, Any],
        *,
        fsync: bool = False,
        touch_updated_at: bool = False,
        updated_at: datetime | None = None,
    ) -> bool: ...

    def list_sessions(self) -> list[SessionInfo]: ...


class JsonlSessionStore:
    """JSONL implementation of session persistence."""

    def __init__(self, workspace: Path, *, sessions_root: Path | None = None):
        canonical_workspace = Path(workspace).expanduser().resolve(strict=False)
        ensure_dir(canonical_workspace)
        root = (
            Path(sessions_root).expanduser().resolve(strict=False)
            if sessions_root is not None
            else get_runtime_subdir("sessions").resolve(strict=False)
        )
        if root == canonical_workspace or root.is_relative_to(canonical_workspace):
            raise RuntimeError(
                "session storage must be outside the agent workspace; "
                "move --config outside --workspace or choose a nested workspace directory"
            )
        ensure_dir(root)
        with suppress(OSError):
            os.chmod(root, 0o700)
        self.workspace = canonical_workspace
        self._migration_lock = FileLock(
            str(root / ".workspace-migration.lock"),
            timeout=_SESSION_MIGRATION_LOCK_TIMEOUT_SECONDS,
        )
        with self._migration_lock:
            workspace_id = self._load_or_create_workspace_id(canonical_workspace, root)
            workspace_id = self._claim_workspace_namespace(
                root,
                canonical_workspace,
                workspace_id,
            )
            self.workspace_id = workspace_id
            self.sessions_dir = ensure_dir(root / workspace_id)
            self.legacy_sessions_dir = get_legacy_sessions_dir()
            self._session_files_lock = FileLock(
                str(self.sessions_dir / _SESSION_FILES_LOCK_FILENAME)
            )
            with self._session_files_lock:
                self._migrate_from_workspace(canonical_workspace)

    @contextmanager
    def locked_session_files(self) -> Generator[Path, None, None]:
        """Guard direct access to canonical session files in this directory."""
        with self._session_files_lock:
            yield self.sessions_dir

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        with suppress(PermissionError, NotImplementedError):
            fd = os.open(path, os.O_RDONLY)
            try:
                os.fsync(fd)
            except OSError as exc:
                if exc.errno != errno.EINVAL:
                    raise
            finally:
                os.close(fd)

    @classmethod
    def _write_text_atomic(cls, path: Path, content: str, *, mode: int = 0o600) -> None:
        tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
        try:
            with open(tmp, "x", encoding="utf-8") as handle:
                os.chmod(tmp, mode)
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
            cls._fsync_directory(path.parent)
        finally:
            tmp.unlink(missing_ok=True)

    @classmethod
    def _read_workspace_id(cls, marker: Path) -> str:
        if marker.is_symlink():
            raise RuntimeError(f"workspace identity marker must not be a symlink: {marker}")
        value = marker.read_text(encoding="utf-8").strip()
        if not _WORKSPACE_ID_RE.fullmatch(value):
            raise RuntimeError(
                f"workspace identity marker is invalid: {marker}; "
                "restore its original 32-character identifier before starting nanobot"
            )
        return value

    @staticmethod
    def _workspace_id_path(workspace: Path) -> Path:
        state_dir = workspace / _WORKSPACE_STATE_DIR
        if state_dir.is_symlink():
            raise RuntimeError(f"workspace state directory must not be a symlink: {state_dir}")
        ensure_dir(state_dir)
        return state_dir / _WORKSPACE_ID_FILE

    @classmethod
    def _find_workspace_namespace(cls, workspace: Path, root: Path) -> str | None:
        """Recover an identity marker removed by cleanup at the same workspace path."""
        matches: list[str] = []
        for sessions_dir in root.iterdir():
            if (
                not _WORKSPACE_ID_RE.fullmatch(sessions_dir.name)
                or sessions_dir.is_symlink()
                or not sessions_dir.is_dir()
            ):
                continue
            marker = sessions_dir / ".workspace"
            if marker.is_symlink() or not marker.is_file():
                continue
            try:
                recorded = Path(marker.read_text(encoding="utf-8").strip()).expanduser()
                recorded = recorded.resolve(strict=False)
                same_workspace = recorded == workspace or (
                    recorded.exists() and recorded.samefile(workspace)
                )
            except (OSError, UnicodeError, ValueError):
                continue
            if same_workspace:
                matches.append(sessions_dir.name)
        if len(matches) > 1:
            raise RuntimeError(
                f"multiple session namespaces claim workspace {workspace}; "
                "remove the stale namespace marker before starting nanobot"
            )
        return matches[0] if matches else None

    @classmethod
    def _load_or_create_workspace_id(cls, workspace: Path, root: Path) -> str:
        marker = cls._workspace_id_path(workspace)
        if marker.exists() or marker.is_symlink():
            return cls._read_workspace_id(marker)

        recovered = cls._find_workspace_namespace(workspace, root)
        if recovered is not None:
            cls._write_text_atomic(marker, f"{recovered}\n")
            return recovered

        workspace_id = secrets.token_hex(16)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(marker, flags, 0o600)
        except FileExistsError:
            return cls._read_workspace_id(marker)
        try:
            payload = f"{workspace_id}\n".encode("ascii")
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
        except BaseException:
            with suppress(OSError):
                marker.unlink()
            raise
        finally:
            os.close(fd)
        cls._fsync_directory(marker.parent)
        return workspace_id

    @classmethod
    def _replace_workspace_id(cls, workspace: Path, workspace_id: str) -> None:
        cls._write_text_atomic(cls._workspace_id_path(workspace), f"{workspace_id}\n")

    @classmethod
    def _write_workspace_marker(cls, sessions_dir: Path, workspace: Path) -> None:
        cls._write_text_atomic(sessions_dir / ".workspace", f"{workspace}\n")

    @classmethod
    def _claim_workspace_namespace(
        cls,
        root: Path,
        workspace: Path,
        workspace_id: str,
    ) -> str:
        """Bind a stable workspace ID, rotating copied live workspaces apart."""
        for _attempt in range(3):
            sessions_dir = root / workspace_id
            marker = sessions_dir / ".workspace"
            if sessions_dir.is_symlink():
                raise RuntimeError(f"session namespace must not be a symlink: {sessions_dir}")
            if not sessions_dir.exists():
                ensure_dir(sessions_dir)
                cls._write_workspace_marker(sessions_dir, workspace)
                return workspace_id
            if marker.is_symlink():
                raise RuntimeError(f"session workspace marker must not be a symlink: {marker}")
            if not marker.exists():
                if any(sessions_dir.iterdir()):
                    raise RuntimeError(
                        f"session namespace has data but no workspace marker: {sessions_dir}"
                    )
                cls._write_workspace_marker(sessions_dir, workspace)
                return workspace_id

            recorded_text = marker.read_text(encoding="utf-8").strip()
            if not recorded_text:
                raise RuntimeError(f"session workspace marker is empty: {marker}")
            recorded = Path(recorded_text).expanduser().resolve(strict=False)
            if recorded == workspace:
                return workspace_id
            try:
                same_workspace = recorded.exists() and recorded.samefile(workspace)
            except OSError:
                same_workspace = False
            if same_workspace:
                cls._write_workspace_marker(sessions_dir, workspace)
                return workspace_id
            if not recorded.exists():
                # The identity marker travelled with a renamed or moved workspace.
                cls._write_workspace_marker(sessions_dir, workspace)
                return workspace_id

            # Both paths exist and are different: this is a copy, not a move.
            workspace_id = secrets.token_hex(16)
            cls._replace_workspace_id(workspace, workspace_id)

        raise RuntimeError(f"could not allocate an isolated session namespace for {workspace}")

    @staticmethod
    def _session_file_snapshot(path: Path) -> _SessionFileSnapshot | None:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags)
        except OSError:
            return None
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode):
                return None
            digest = hashlib.sha256()
            saw_record = False
            updated_at: float | None = None
            with os.fdopen(fd, "rb", closefd=False) as handle:
                for raw_line in handle:
                    digest.update(raw_line)
                    if not raw_line.strip():
                        continue
                    value: object = json.loads(raw_line.decode("utf-8"))
                    data = _json_object(value)
                    saw_record = True
                    if data.get("_type") == "metadata":
                        raw_updated_at = cast(object, data.get("updated_at"))
                        if isinstance(raw_updated_at, str) and raw_updated_at:
                            updated_at = datetime.fromisoformat(raw_updated_at).timestamp()
            after = os.fstat(fd)
            if (
                not saw_record
                or before.st_dev != after.st_dev
                or before.st_ino != after.st_ino
                or before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns
            ):
                return None
            return _SessionFileSnapshot(
                digest=digest.hexdigest(),
                size=after.st_size,
                mtime_ns=after.st_mtime_ns,
                updated_at=(updated_at if updated_at is not None else after.st_mtime_ns / 1e9),
                device=after.st_dev,
                inode=after.st_ino,
            )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
            return None
        finally:
            os.close(fd)

    @classmethod
    def _prepare_copy(
        cls,
        src: Path,
        dst_dir: Path,
        snapshot: _SessionFileSnapshot,
    ) -> Path:
        tmp = dst_dir / f".{src.name}.{secrets.token_hex(8)}.tmp"
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        src_fd = os.open(src, flags)
        try:
            before = os.fstat(src_fd)
            if (
                before.st_dev != snapshot.device
                or before.st_ino != snapshot.inode
                or before.st_size != snapshot.size
                or before.st_mtime_ns != snapshot.mtime_ns
            ):
                raise OSError("session source changed before migration")
            digest = hashlib.sha256()
            size = 0
            with os.fdopen(src_fd, "rb", closefd=False) as source, open(tmp, "xb") as target:
                os.chmod(tmp, 0o600)
                while chunk := source.read(_COPY_CHUNK_SIZE):
                    digest.update(chunk)
                    size += len(chunk)
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
            after = os.fstat(src_fd)
            if (
                digest.hexdigest() != snapshot.digest
                or size != snapshot.size
                or after.st_dev != snapshot.device
                or after.st_ino != snapshot.inode
                or after.st_size != snapshot.size
                or after.st_mtime_ns != snapshot.mtime_ns
            ):
                raise OSError("session source changed during migration")
            return tmp
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        finally:
            os.close(src_fd)

    @classmethod
    def _install_snapshot(
        cls,
        src: Path,
        dst: Path,
        snapshot: _SessionFileSnapshot,
    ) -> None:
        tmp = cls._prepare_copy(src, dst.parent, snapshot)
        try:
            os.replace(tmp, dst)
            cls._fsync_directory(dst.parent)
            installed = cls._session_file_snapshot(dst)
            if installed is None or installed.digest != snapshot.digest:
                raise OSError(f"session migration verification failed: {dst}")
        finally:
            tmp.unlink(missing_ok=True)

    def _archive_conflict(
        self,
        src: Path,
        snapshot: _SessionFileSnapshot,
        label: str,
    ) -> Path:
        conflict_dir = ensure_dir(self.sessions_dir / ".migration-conflicts")
        conflict = conflict_dir / (
            f"{src.stem}.{label}.{snapshot.digest[:12]}.{secrets.token_hex(4)}.jsonl"
        )
        self._install_snapshot(src, conflict, snapshot)
        return conflict

    @classmethod
    def _remove_migrated_source(
        cls,
        src: Path,
        snapshot: _SessionFileSnapshot,
    ) -> bool:
        try:
            current = src.stat(follow_symlinks=False)
            if (
                current.st_dev != snapshot.device
                or current.st_ino != snapshot.inode
                or current.st_size != snapshot.size
                or current.st_mtime_ns != snapshot.mtime_ns
            ):
                return False
            src.unlink()
            cls._fsync_directory(src.parent)
            return True
        except OSError:
            return False

    @staticmethod
    def _stored_session_key(path: Path) -> str | None:
        """Return the session key recorded in a file's leading metadata record."""
        try:
            with open(path, encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    data = _json_object(json.loads(line))
                    if data.get("_type") != "metadata":
                        return None
                    key_value = cast(object, data.get("key"))
                    return key_value if isinstance(key_value, str) and key_value else None
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
            return None
        return None

    def _session_key_for_file(self, path: Path) -> str:
        """Resolve the session key a stored file belongs to (MIT-1429).

        0.2.x named files ``safe_key(key)`` (e.g. ``websocket_<uuid>.jsonl``);
        0.3 names them ``storage_key(key)``. The key recorded in the metadata
        row wins. A canonical name is trusted unless the stored key shows the
        name is really a lossy legacy name that happens to decode as base64.
        Without a stored key, fall back to the 0.2.x list heuristic.
        """
        stored = self._stored_session_key(path)
        decoded = self.session_key_from_path(path)
        if decoded is not None and (
            stored is None or stored == decoded or self.safe_key(stored) != path.stem
        ):
            return decoded
        if stored is not None:
            return stored
        return path.stem.replace("_", ":", 1)

    def _migrate_session_file(self, src: Path, dst: Path) -> None:
        """Durably move one session file to ``dst`` without losing either side.

        Identical content is deduplicated; on a real conflict the older copy is
        archived under ``.migration-conflicts`` before the source is removed.
        """
        source_snapshot = self._session_file_snapshot(src)
        if source_snapshot is None:
            logger.warning("Skipping invalid or changing legacy session file: {}", src)
            return
        try:
            destination_snapshot = self._session_file_snapshot(dst) if dst.exists() else None
            if dst.exists() and destination_snapshot is None:
                logger.warning(
                    "Keeping legacy session because destination is invalid: {}",
                    dst,
                )
                return

            if destination_snapshot is None:
                self._install_snapshot(src, dst, source_snapshot)
            elif destination_snapshot.digest == source_snapshot.digest:
                pass
            elif source_snapshot.updated_at > destination_snapshot.updated_at:
                archived = self._archive_conflict(dst, destination_snapshot, "destination")
                self._install_snapshot(src, dst, source_snapshot)
                logger.warning("Archived older session migration conflict at {}", archived)
            else:
                archived = self._archive_conflict(src, source_snapshot, "workspace")
                logger.warning("Archived older session migration conflict at {}", archived)

            installed = self._session_file_snapshot(dst)
            if installed is None:
                raise OSError(f"session migration destination is unreadable: {dst}")
            selected_digest = (
                source_snapshot.digest
                if destination_snapshot is None
                or source_snapshot.updated_at > destination_snapshot.updated_at
                else destination_snapshot.digest
            )
            if installed.digest != selected_digest:
                raise OSError(f"session migration selected unexpected data: {dst}")
            if not self._remove_migrated_source(src, source_snapshot):
                logger.warning(
                    "Session migrated but legacy source changed or could not be removed: {}",
                    src,
                )
        except OSError as exc:
            logger.warning("Failed to migrate session {}: {}", src, exc)

    def _migrate_from_workspace(self, workspace: Path) -> None:
        """Durably copy legacy sessions out of the workspace, then remove the source.

        Files land at their canonical ``get_session_path(key)`` name. Files a
        previous build already moved into the store under a legacy name are
        renamed in place too (MIT-1429). Both passes are idempotent.
        """
        old_dir = workspace / "sessions"
        if old_dir.is_symlink():
            logger.warning("Skipping symlinked legacy sessions directory: {}", old_dir)
        elif old_dir.is_dir():
            for src in sorted(old_dir.glob("*.jsonl")):
                if src.is_symlink() or not src.is_file():
                    logger.warning("Skipping unsafe legacy session file: {}", src)
                    continue
                dst = self.get_session_path(self._session_key_for_file(src))
                self._migrate_session_file(src, dst)
        self._repair_legacy_named_files()

    def _repair_legacy_named_files(self) -> None:
        """Rename legacy-named files already inside the store to canonical names."""
        for src in sorted(self.sessions_dir.glob("*.jsonl")):
            if src.is_symlink() or not src.is_file():
                continue
            dst = self.get_session_path(self._session_key_for_file(src))
            if dst == src:
                continue
            logger.info("Renaming legacy-named session file {} -> {}", src.name, dst.name)
            self._migrate_session_file(src, dst)

    def restore_to_workspace(self) -> SessionRestoreResult:
        """Copy canonical sessions back for an explicit downgrade or rollback."""
        restored = 0
        unchanged = 0
        conflicts: list[Path] = []
        old_dir = self.workspace / "sessions"
        if old_dir.is_symlink():
            raise RuntimeError(f"refusing to restore into symlinked sessions directory: {old_dir}")
        ensure_dir(old_dir)

        with self._migration_lock, self._session_files_lock:
            for src in self.sessions_dir.glob("*.jsonl"):
                if self.session_key_from_path(src) is None:
                    continue
                source_snapshot = self._session_file_snapshot(src)
                if source_snapshot is None:
                    conflicts.append(src)
                    continue
                # 0.2.x only reads ``safe_key(key)`` names, so restore under
                # that name; 0.3 maps it back to canonical on next start.
                dst = old_dir / f"{self.safe_key(self._session_key_for_file(src))}.jsonl"
                if dst.exists():
                    destination_snapshot = self._session_file_snapshot(dst)
                    if (
                        destination_snapshot is not None
                        and destination_snapshot.digest == source_snapshot.digest
                    ):
                        unchanged += 1
                    else:
                        conflicts.append(dst)
                    continue
                self._install_snapshot(src, dst, source_snapshot)
                restored += 1
        return SessionRestoreResult(
            restored=restored,
            unchanged=unchanged,
            conflicts=tuple(conflicts),
        )

    @staticmethod
    def safe_key(key: str) -> str:
        return safe_filename(key.replace(":", "_"))

    @staticmethod
    def storage_key(key: str) -> str:
        return base64.urlsafe_b64encode(key.encode()).decode().rstrip("=")

    @staticmethod
    def decode_storage_key(stem: str) -> str | None:
        try:
            padding = 4 - len(stem) % 4
            if padding != 4:
                stem += "=" * padding
            return base64.urlsafe_b64decode(stem).decode("utf-8")
        except _SESSION_DATA_ERRORS:
            return None

    @classmethod
    def session_key_from_path(cls, path: Path) -> str | None:
        key = cls.decode_storage_key(path.stem)
        if key is None or cls.storage_key(key) != path.stem:
            return None
        return key

    def get_session_path(self, key: str) -> Path:
        return self.sessions_dir / f"{self.storage_key(key)}.jsonl"

    def get_runtime_checkpoint_path(self, key: str) -> Path:
        return self.sessions_dir / f"{self.storage_key(key)}{_RUNTIME_CHECKPOINT_SUFFIX}"

    def get_legacy_lossy_path(self, key: str) -> Path:
        return self.sessions_dir / f"{safe_filename(key.replace(':', '_'))}.jsonl"

    def get_legacy_session_path(self, key: str) -> Path:
        return self.legacy_sessions_dir / f"{self.safe_key(key)}.jsonl"

    def load(self, key: str) -> Session | None:
        with self._session_files_lock:
            return self._load_unlocked(key)

    def _load_unlocked(self, key: str) -> Session | None:
        path = self.get_session_path(key)
        if not path.exists():
            return None

        try:
            messages: list[dict[str, Any]] = []
            metadata: dict[str, Any] = {}
            created_at: datetime | None = None
            updated_at: datetime | None = None
            last_consolidated = 0
            provider_state: ProviderConversationState | None = None
            ask_ledger: dict[str, Any] | None = None

            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue

                    raw_data: object = json.loads(line)
                    data = _json_object(raw_data)

                    record_type = data.get("_type")
                    if record_type == "metadata":
                        metadata = _stored_metadata(data.get("metadata", {}))
                        created_at_value = cast(object, data.get("created_at"))
                        updated_at_value = cast(object, data.get("updated_at"))
                        created_at = (
                            datetime.fromisoformat(created_at_value)
                            if isinstance(created_at_value, str) and created_at_value
                            else None
                        )
                        updated_at = (
                            datetime.fromisoformat(updated_at_value)
                            if isinstance(updated_at_value, str) and updated_at_value
                            else None
                        )
                        last_consolidated = _archive_offset(data)
                        ask_ledger = stored_ask_ledger(data.get(ASK_LEDGER_RECORD_FIELD))
                    elif record_type == _PROVIDER_STATE_RECORD_TYPE:
                        provider_state = ProviderConversationState.from_private_record(
                            data.get("state")
                        )
                    else:
                        messages.append(data)

            session = Session(
                key=key,
                messages=messages,
                created_at=created_at or datetime.now(),
                updated_at=updated_at or datetime.now(),
                metadata=metadata,
                last_consolidated=last_consolidated,
                provider_state=provider_state,
                ask_ledger=ask_ledger,
            )
            self._overlay_runtime_checkpoint_unlocked(session, path)
            return session
        except _SESSION_DATA_ERRORS as e:
            logger.warning("Failed to load session {}: {}", key, e)
            repaired = self._repair_unlocked(key)
            if repaired is not None:
                logger.info(
                    "Recovered session {} from corrupt file ({} messages)",
                    key,
                    len(repaired.messages),
                )
            return repaired

    def repair(self, key: str, *, path: Path | None = None) -> Session | None:
        with self._session_files_lock:
            return self._repair_unlocked(key, path=path)

    def _repair_unlocked(self, key: str, *, path: Path | None = None) -> Session | None:
        if path is None:
            path = self.get_session_path(key)
        if not path.exists():
            return None

        try:
            messages: list[dict[str, Any]] = []
            metadata: dict[str, Any] = {}
            created_at: datetime | None = None
            updated_at: datetime | None = None
            last_consolidated = 0
            provider_state: ProviderConversationState | None = None
            ask_ledger: dict[str, Any] | None = None
            skipped = 0

            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        raw_data: object = json.loads(line)
                    except json.JSONDecodeError:
                        skipped += 1
                        continue
                    if not isinstance(raw_data, dict):
                        skipped += 1
                        continue
                    data = cast(dict[str, Any], raw_data)

                    record_type = data.get("_type")
                    if record_type == "metadata":
                        metadata = _stored_metadata(data.get("metadata", {}))
                        created_at_value = cast(object, data.get("created_at"))
                        if isinstance(created_at_value, str) and created_at_value:
                            with suppress(ValueError):
                                created_at = datetime.fromisoformat(created_at_value)
                        updated_at_value = cast(object, data.get("updated_at"))
                        if isinstance(updated_at_value, str) and updated_at_value:
                            with suppress(ValueError):
                                updated_at = datetime.fromisoformat(updated_at_value)
                        last_consolidated = _archive_offset(data)
                        ask_ledger = stored_ask_ledger(data.get(ASK_LEDGER_RECORD_FIELD))
                    elif record_type == _PROVIDER_STATE_RECORD_TYPE:
                        candidate = ProviderConversationState.from_private_record(
                            data.get("state")
                        )
                        if candidate is None:
                            skipped += 1
                        else:
                            provider_state = candidate
                    else:
                        messages.append(data)

            if skipped:
                logger.warning("Skipped {} corrupt lines in session {}", skipped, key)

            if not messages and not metadata and provider_state is None:
                return None

            session = Session(
                key=key,
                messages=messages,
                created_at=created_at or datetime.now(),
                updated_at=updated_at or datetime.now(),
                metadata=metadata,
                last_consolidated=last_consolidated,
                provider_state=provider_state,
                ask_ledger=ask_ledger,
            )
            self._overlay_runtime_checkpoint_unlocked(session, path)
            return session
        except _SESSION_DATA_ERRORS as e:
            logger.warning("Repair failed for session {}: {}", key, e)
            return None

    @staticmethod
    def session_payload(session: Session) -> SessionPayload:
        return {
            "key": session.key,
            "created_at": session.created_at.isoformat(),
            "updated_at": session.updated_at.isoformat(),
            "metadata": session.metadata,
            "messages": session.messages,
        }

    def save(self, session: Session, *, fsync: bool = False) -> None:
        with self._session_files_lock:
            self._save_unlocked(session, fsync=fsync)

    def save_runtime_checkpoint(self, session: Session) -> None:
        """Atomically persist only the volatile in-flight turn state.

        A checkpoint is written several times during a tool-heavy turn. Keeping it
        beside the append history avoids copying the full transcript at each safe
        recovery boundary.
        """
        with self._session_files_lock:
            path = self.get_session_path(session.key)
            if not path.exists():
                # A user turn normally creates the session first. Internal callers
                # may checkpoint a fresh session, so establish the durable base once.
                self._save_unlocked(session)
                return

            checkpoint = session.metadata.get(_RUNTIME_CHECKPOINT_KEY)
            if not isinstance(checkpoint, dict):
                self.get_runtime_checkpoint_path(session.key).unlink(missing_ok=True)
                return

            payload: dict[str, Any] = {
                "version": _RUNTIME_CHECKPOINT_VERSION,
                "session_key": session.key,
                "base_updated_at": session.updated_at.isoformat(),
                "base_message_count": len(session.messages),
                "checkpoint": checkpoint,
                "provider_state": (
                    session.provider_state.to_private_record()
                    if session.provider_state is not None
                    else None
                ),
            }
            target = self.get_runtime_checkpoint_path(session.key)
            tmp = target.with_name(f".{target.name}.{secrets.token_hex(8)}.tmp")
            try:
                with open(tmp, "x", encoding="utf-8") as handle:
                    os.chmod(tmp, 0o600)
                    json.dump(
                        payload,
                        handle,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                os.replace(tmp, target)
            finally:
                tmp.unlink(missing_ok=True)

    @staticmethod
    def _distrust_embedded_checkpoint(session: Session) -> None:
        """Mark the main record's checkpoint as possibly superseded.

        A sidecar that is discarded as stale or mismatched may have held newer
        turn state than the checkpoint embedded in the main record (e.g. a
        crash between a metadata-only rewrite and the sidecar re-base).  We
        cannot tell which is newest, so the embedded checkpoint must not carry
        "no write happened" evidence into recovery: SR-09 auto-continue then
        fails closed and the turn parks for the user.
        """
        checkpoint = session.metadata.get(_RUNTIME_CHECKPOINT_KEY)
        if isinstance(checkpoint, dict):
            session.metadata[_RUNTIME_CHECKPOINT_KEY] = {
                **cast(dict[str, Any], checkpoint),
                "turn_had_write": True,
            }

    def _overlay_runtime_checkpoint_unlocked(self, session: Session, main_path: Path) -> None:
        checkpoint_path = self.get_runtime_checkpoint_path(session.key)
        try:
            checkpoint_stat = checkpoint_path.lstat()
            if not stat.S_ISREG(checkpoint_stat.st_mode):
                logger.warning(
                    "Ignoring non-regular runtime checkpoint for session {}",
                    session.key,
                )
                self._distrust_embedded_checkpoint(session)
                return
            # A complete session save supersedes an older sidecar. This comparison
            # closes the small crash window between replacing the JSONL and unlinking
            # its previous checkpoint.
            if main_path.stat().st_mtime_ns > checkpoint_stat.st_mtime_ns:
                checkpoint_path.unlink(missing_ok=True)
                self._distrust_embedded_checkpoint(session)
                return
            raw = _json_object(json.loads(checkpoint_path.read_text(encoding="utf-8")))
            if (
                raw.get("version") != _RUNTIME_CHECKPOINT_VERSION
                or raw.get("session_key") != session.key
                or raw.get("base_updated_at") != session.updated_at.isoformat()
                or raw.get("base_message_count") != len(session.messages)
                or not isinstance(raw.get("checkpoint"), dict)
            ):
                checkpoint_path.unlink(missing_ok=True)
                self._distrust_embedded_checkpoint(session)
                return
            provider_record = raw.get("provider_state")
            provider_state = (
                None
                if provider_record is None
                else ProviderConversationState.from_private_record(provider_record)
            )
            if provider_record is not None and provider_state is None:
                raise ValueError("invalid checkpoint provider state")
            session.metadata[_RUNTIME_CHECKPOINT_KEY] = cast(
                dict[str, Any], raw["checkpoint"]
            )
            session.provider_state = provider_state
        except FileNotFoundError:
            return
        except _RUNTIME_CHECKPOINT_DATA_ERRORS as exc:
            logger.warning(
                "Ignoring invalid runtime checkpoint for session {}: {}",
                session.key,
                exc,
            )
            self._distrust_embedded_checkpoint(session)
            # Atomic writes mean a malformed target cannot become valid later.
            # Remove it once so future loads do not repeatedly parse and log it.
            with suppress(OSError):
                if checkpoint_path.is_file() and not checkpoint_path.is_symlink():
                    checkpoint_path.unlink()

    def _save_unlocked(self, session: Session, *, fsync: bool = False) -> None:
        path = self.get_session_path(session.key)
        # MIT-2368: every full record write carries a freshly derived ask
        # ledger. It is recomputed from the messages being written, never
        # patched, so the stored copy cannot drift from the transcript.
        refresh_ask_ledger(session)
        tmp_path = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")

        try:
            with open(tmp_path, "x", encoding="utf-8") as f:
                metadata_line = {
                    "_type": "metadata",
                    "key": session.key,
                    "created_at": session.created_at.isoformat(),
                    "updated_at": session.updated_at.isoformat(),
                    "metadata": session.metadata,
                    ASK_LEDGER_RECORD_FIELD: session.ask_ledger,
                    "last_archived": session.last_archived,
                    # Keep old nanobot releases able to read sessions written
                    # during the field-name migration.
                    "last_consolidated": session.last_consolidated,
                }
                f.write(json.dumps(metadata_line, ensure_ascii=False) + "\n")
                if session.provider_state is not None:
                    provider_state_line = {
                        "_type": _PROVIDER_STATE_RECORD_TYPE,
                        "state": session.provider_state.to_private_record(),
                    }
                    f.write(json.dumps(provider_state_line, ensure_ascii=False) + "\n")
                for msg in session.messages:
                    f.write(json.dumps(msg, ensure_ascii=False) + "\n")
                if fsync:
                    f.flush()
                    os.fsync(f.fileno())

            os.replace(tmp_path, path)

            # The full record now contains the authoritative checkpoint state (or
            # its removal), so an older volatile overlay is no longer needed.
            self.get_runtime_checkpoint_path(session.key).unlink(missing_ok=True)

            if fsync:
                with suppress(PermissionError):
                    fd = os.open(str(path.parent), os.O_RDONLY)
                    try:
                        os.fsync(fd)
                    except OSError as exc:
                        if exc.errno != errno.EINVAL:
                            raise
                    finally:
                        os.close(fd)
        finally:
            tmp_path.unlink(missing_ok=True)

    def update_metadata(
        self,
        key: str,
        updates: dict[str, Any],
        *,
        fsync: bool = False,
        touch_updated_at: bool = False,
        updated_at: datetime | None = None,
    ) -> bool:
        """Atomically replace only a session file's metadata record.

        ``touch_updated_at`` refreshes the top-level ``updated_at`` stamp so a
        metadata-only mutation (e.g. tool activity, which never rewrites the
        transcript) is observable by readers that cache on it — the WebUI thread
        ETag derives a cache variant from it, so without the bump a poller
        could keep getting ``304`` and miss a newly recoverable Activity row.
        """
        with self._session_files_lock:
            path = self.get_session_path(key)
            if not path.exists():
                return False
            tmp_path = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
            try:
                with open(path, encoding="utf-8") as source:
                    first_line = source.readline()
                    data = _json_object(json.loads(first_line))
                    if data.get("_type") != "metadata":
                        return False
                    metadata = dict(_stored_metadata(data.get("metadata", {})))
                    apply_metadata_updates(metadata, updates)
                    data["metadata"] = metadata
                    if touch_updated_at:
                        data["updated_at"] = (updated_at or datetime.now()).isoformat()
                    with open(tmp_path, "x", encoding="utf-8") as target:
                        target.write(json.dumps(data, ensure_ascii=False) + "\n")
                        shutil.copyfileobj(source, target)
                        if fsync:
                            target.flush()
                            os.fsync(target.fileno())
                os.replace(tmp_path, path)
                if fsync:
                    self._fsync_directory(path.parent)
                return True
            except _SESSION_DATA_ERRORS as exc:
                logger.warning("Failed to update session metadata {}: {}", key, exc)
                return False
            finally:
                tmp_path.unlink(missing_ok=True)

    def delete(self, key: str) -> bool:
        with self._session_files_lock:
            return self._delete_unlocked(key)

    def _delete_unlocked(self, key: str) -> bool:
        paths = [
            self.get_session_path(key),
            self.get_runtime_checkpoint_path(key),
            self.get_legacy_lossy_path(key),
        ]
        # MIT-1401: the legacy global dir (~/.nanobot/sessions) belongs to the
        # default workspace. A tenant on its own workspace sharing that HOME
        # must never unlink files there when it deletes one of its sessions.
        if is_default_workspace(self.workspace):
            paths.append(self.get_legacy_session_path(key))
        deleted = False
        for path in paths:
            if not path.exists():
                continue
            path.unlink()
            deleted = True
        return deleted

    def read(self, key: str) -> SessionPayload | None:
        with self._session_files_lock:
            return self._read_unlocked(key)

    def _read_unlocked(self, key: str) -> SessionPayload | None:
        path = self.get_session_path(key)
        if not path.exists():
            return None
        try:
            messages: list[dict[str, Any]] = []
            metadata: dict[str, Any] = {}
            created_at: str | None = None
            updated_at: str | None = None
            stored_key: str | None = None
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    raw_data: object = json.loads(line)
                    data = _json_object(raw_data)
                    record_type = data.get("_type")
                    if record_type == "metadata":
                        metadata = _stored_metadata(data.get("metadata", {}))
                        created_at_value = cast(object, data.get("created_at"))
                        updated_at_value = cast(object, data.get("updated_at"))
                        stored_key_value = cast(object, data.get("key"))
                        created_at = (
                            created_at_value if isinstance(created_at_value, str) else None
                        )
                        updated_at = (
                            updated_at_value if isinstance(updated_at_value, str) else None
                        )
                        stored_key = (
                            stored_key_value if isinstance(stored_key_value, str) else None
                        )
                    elif record_type == _PROVIDER_STATE_RECORD_TYPE:
                        continue
                    else:
                        messages.append(data)
            return {
                "key": stored_key or key,
                "created_at": created_at,
                "updated_at": updated_at,
                "metadata": metadata,
                "messages": messages,
            }
        except _SESSION_DATA_ERRORS as e:
            logger.warning("Failed to read session {}: {}", key, e)
            repaired = self._repair_unlocked(key, path=path)
            if repaired is not None:
                logger.info("Recovered read-only session view {} from corrupt file", key)
                return self.session_payload(repaired)
            return None

    def read_metadata(self, key: str) -> SessionMetadataPayload | None:
        with self._session_files_lock:
            return self._read_metadata_unlocked(key)

    def _read_metadata_unlocked(self, key: str) -> SessionMetadataPayload | None:
        path = self.get_session_path(key)
        if not path.exists():
            return None
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    raw_data: object = json.loads(line)
                    data = _json_object(raw_data)
                    if data.get("_type") != "metadata":
                        return None
                    metadata_value = cast(object, data.get("metadata", {}))
                    key_value = cast(object, data.get("key"))
                    created_at_value = cast(object, data.get("created_at"))
                    updated_at_value = cast(object, data.get("updated_at"))
                    payload: SessionMetadataPayload = {
                        "key": key_value if isinstance(key_value, str) and key_value else key,
                        "created_at": (
                            created_at_value if isinstance(created_at_value, str) else None
                        ),
                        "updated_at": (
                            updated_at_value if isinstance(updated_at_value, str) else None
                        ),
                        "metadata": _stored_metadata(metadata_value),
                    }
                    ask_ledger = stored_ask_ledger(data.get(ASK_LEDGER_RECORD_FIELD))
                    if ask_ledger is not None:
                        payload["ask_ledger"] = ask_ledger
                    return payload
            return None
        except _SESSION_DATA_ERRORS as e:
            logger.warning("Failed to read session metadata {}: {}", key, e)
            repaired = self._repair_unlocked(key, path=path)
            if repaired is not None:
                logger.info("Recovered read-only session metadata {} from corrupt file", key)
                recovered: SessionMetadataPayload = {
                    "key": repaired.key,
                    "created_at": repaired.created_at.isoformat(),
                    "updated_at": repaired.updated_at.isoformat(),
                    "metadata": repaired.metadata,
                }
                if repaired.ask_ledger is not None:
                    recovered["ask_ledger"] = repaired.ask_ledger
                return recovered
            return None

    def list_sessions(self) -> list[SessionInfo]:
        with self._session_files_lock:
            return self._list_sessions_unlocked()

    def _list_sessions_unlocked(self) -> list[SessionInfo]:
        sessions: list[SessionInfo] = []

        for path in self.sessions_dir.glob("*.jsonl"):
            storage_key = self.session_key_from_path(path)
            if storage_key is None:
                continue
            try:
                with open(path, encoding="utf-8") as f:
                    first_line = f.readline().strip()
                    if first_line:
                        raw_data: object = json.loads(first_line)
                        data = _json_object(raw_data)
                        if data.get("_type") == "metadata":
                            key_value = cast(object, data.get("key"))
                            key = (
                                key_value
                                if isinstance(key_value, str) and key_value
                                else storage_key
                            )
                            metadata = cast(object, data.get("metadata", {}))
                            title = _metadata_title(metadata)
                            preview = ""
                            fallback_preview = ""
                            scanned_records = 0
                            scanned_chars = 0
                            for line in f:
                                if not line.strip():
                                    continue
                                if _is_provider_state_record_line(line):
                                    continue
                                scanned_records += 1
                                scanned_chars += len(line)
                                if (
                                    scanned_records > _SESSION_LIST_PREVIEW_MAX_RECORDS
                                    or scanned_chars > _SESSION_LIST_PREVIEW_MAX_CHARS
                                ):
                                    break
                                raw_item: object = json.loads(line)
                                item = _json_object(raw_item)
                                if item.get("_type") in {
                                    "metadata",
                                    _PROVIDER_STATE_RECORD_TYPE,
                                }:
                                    continue
                                text = _message_preview_text(item)
                                if not text:
                                    continue
                                if item.get("role") == "user":
                                    preview = text
                                    break
                                if not fallback_preview and item.get("role") == "assistant":
                                    fallback_preview = text
                            preview = preview or fallback_preview
                            fallback_time = datetime.fromtimestamp(path.stat().st_mtime).isoformat()
                            created_at = cast(object, data.get("created_at"))
                            updated_at = cast(object, data.get("updated_at"))
                            sessions.append(
                                {
                                    "key": key,
                                    "created_at": (
                                        created_at
                                        if isinstance(created_at, str) and created_at
                                        else fallback_time
                                    ),
                                    "updated_at": (
                                        updated_at
                                        if isinstance(updated_at, str) and updated_at
                                        else fallback_time
                                    ),
                                    "title": title,
                                    "preview": preview,
                                    "path": str(path),
                                }
                            )
            except FileNotFoundError:
                continue
            except _SESSION_DATA_ERRORS:
                repaired = self._repair_unlocked(storage_key, path=path)
                if repaired is not None:
                    sessions.append(
                        {
                            "key": repaired.key,
                            "created_at": repaired.created_at.isoformat(),
                            "updated_at": repaired.updated_at.isoformat(),
                            "title": _metadata_title(repaired.metadata),
                            "preview": next(
                                (
                                    text
                                    for msg in repaired.messages
                                    if (text := _message_preview_text(msg))
                                ),
                                "",
                            ),
                            "path": str(path),
                        }
                    )
                continue
        return sorted(sessions, key=lambda item: item["updated_at"], reverse=True)


class SessionManager:
    """Manage session identity, caching, retention, and persistence."""

    def __init__(
        self,
        workspace: Path,
        *,
        store: SessionStore | None = None,
        sessions_root: Path | None = None,
    ):
        self.workspace = workspace
        self._jsonl_store = JsonlSessionStore(workspace, sessions_root=sessions_root)
        self._store: SessionStore = store if store is not None else self._jsonl_store
        self.sessions_dir = self._jsonl_store.sessions_dir
        self.workspace_id = self._jsonl_store.workspace_id
        self.legacy_sessions_dir = self._jsonl_store.legacy_sessions_dir
        # Publication snapshots deliberately do not live below the agent
        # workspace. The workspace is where an agent writes reports; this
        # runtime-owned, stable location holds immutable bytes that have
        # already been published. Its deterministic name lets a new process
        # serve grants persisted in JSONL after restart (MIT-1030, ported
        # from the 0.2.x lineage). Created lazily by the first
        # ``store_published_snapshot`` so managers that never publish (CLI,
        # API, tests, non-websocket channels) leave the sessions root alone.
        store_key = hashlib.sha256(str(workspace.resolve()).encode("utf-8")).hexdigest()
        self.published_files_dir = (
            self.sessions_dir.parent / ".nanobot-published-files" / store_key
        )
        # Ziggy-local (fork, MIT-1013): the recall index is fed from the durable
        # save path, so ingestion cannot depend on the model asking for it.
        self._indexer: SessionIndexer | None = None
        self._cache: OrderedDict[str, Session] = OrderedDict()
        # Preserve identity for sessions held by active callers without retaining idle ones.
        self._overflow_cache: WeakValueDictionary[str, Session] = WeakValueDictionary()
        self._max_cached_sessions = SESSION_CACHE_MAX_SIZE
        self._delete_observer: Callable[[str], None] | None = None
        # MIT-2368: told (with the session key) when a write changed a
        # session's ask ledger. Observers may run on a worker thread and must
        # only hand off; they never fail a save.
        self._ask_state_observers: list[Callable[[str], None]] = []

    def _remember(self, session: Session) -> None:
        """Keep recent sessions strongly cached without duplicating live objects."""
        self._overflow_cache.pop(session.key, None)
        self._cache[session.key] = session
        self._cache.move_to_end(session.key)
        while len(self._cache) > self._max_cached_sessions:
            key, evicted = self._cache.popitem(last=False)
            self._overflow_cache[key] = evicted

    def _cached(self, key: str) -> Session | None:
        session = self._cache.get(key)
        if session is not None:
            self._cache.move_to_end(key)
            return session

        session = self._overflow_cache.get(key)
        if session is not None:
            self._remember(session)
        return session

    def get_cached(self, key: str) -> Session | None:
        """Return a cached session without creating or loading one from disk."""
        return self._cached(key)

    def current_ask_ledger(
        self,
        key: str,
        metadata: SessionMetadataPayload | dict[str, Any] | None = None,
    ) -> object:
        """The ask ledger readers should serve for *key* (MIT-2368).

        A cached session's in-memory ledger is the one its last full save
        wrote, so it is served without reading the file. Otherwise the record
        header's, from *metadata* when the caller already read it.
        """
        cached = self._cached(key)
        if cached is not None:
            return cached.ask_ledger
        if metadata is None:
            metadata = self.read_session_metadata(key)
        return metadata.get("ask_ledger") if metadata is not None else None

    def set_delete_observer(self, observer: Callable[[str], None]) -> None:
        """Observe explicit session deletion for process-local state cleanup."""
        self._delete_observer = observer

    def set_indexer(self, indexer: "SessionIndexer | None") -> None:
        """Attach the recall indexer fed by every durable session write.

        Ziggy-local (fork, MIT-1013). ``save`` and ``delete_session`` are the
        only durable entrypoints, so observing them here is what makes recall
        ingestion automatic instead of model-invoked.
        """
        self._indexer = indexer

    @property
    def indexer(self) -> "SessionIndexer | None":
        return self._indexer

    @staticmethod
    def safe_key(key: str) -> str:
        """Public helper used by HTTP handlers to map an arbitrary key to a stable filename stem."""
        return JsonlSessionStore.safe_key(key)

    @staticmethod
    def _storage_key(key: str) -> str:
        """Collision-resistant encoding for internal session storage filenames."""
        return JsonlSessionStore.storage_key(key)

    @staticmethod
    def _decode_storage_key(stem: str) -> str | None:
        """Reverse _storage_key(): decode a base64url (no-padding) stem back to the original key."""
        return JsonlSessionStore.decode_storage_key(stem)

    @staticmethod
    def decode_storage_key(stem: str) -> str | None:
        """Public decoder for components that inspect canonical session filenames."""
        return SessionManager._decode_storage_key(stem)

    @classmethod
    def _session_key_from_path(cls, path: Path) -> str | None:
        """Decode a session key only from a canonical collision-resistant filename."""
        return JsonlSessionStore.session_key_from_path(path)

    def _get_session_path(self, key: str) -> Path:
        """Get the collision-resistant workspace path for a session."""
        return self._jsonl_store.get_session_path(key)

    def _get_runtime_checkpoint_path(self, key: str) -> Path:
        """Get the private in-flight checkpoint path for a session."""
        return self._jsonl_store.get_runtime_checkpoint_path(key)

    def _get_legacy_lossy_path(self, key: str) -> Path:
        """Previous workspace session path using lossy ':' to '_' replacement."""
        return self._jsonl_store.get_legacy_lossy_path(key)

    def _get_legacy_session_path(self, key: str) -> Path:
        """Legacy global session path (~/.nanobot/sessions/)."""
        return self._jsonl_store.get_legacy_session_path(key)

    @contextmanager
    def locked_session_files(self) -> Generator[Path, None, None]:
        """Guard exceptional direct access to canonical JSONL files."""
        with self._jsonl_store.locked_session_files() as sessions_dir:
            yield sessions_dir

    def get_or_create(self, key: str) -> Session:
        """
        Get an existing session or create a new one.

        Args:
            key: Session key (usually channel:chat_id).

        Returns:
            The session.
        """
        session = self._cached(key)
        if session is not None:
            return session

        session = self._load(key)
        if session is None:
            session = Session(key=key)

        self._remember(session)
        return session

    def get_or_create_transient(
        self,
        key: str,
        *,
        disabled_tools: Collection[str] = (),
    ) -> Session:
        """Return a fresh, non-persistent session without loading history."""
        policy = SessionPolicy(
            persist=False,
            log_content=False,
            disabled_tools=frozenset(disabled_tools),
        )
        session = self.get_cached(key)
        if session is None or session.policy != policy:
            session = Session(key=key, policy=policy)
            self._remember(session)
        return session

    def _load(self, key: str) -> Session | None:
        with self.locked_session_files():
            session = self._store.load(key)
            if session is not None:
                session.authority_file_signature = self._file_signature(key)
        return session

    def _file_signature(self, key: str) -> tuple[int, int, int] | None:
        """The session file's identity now: one ``stat``, no read (MIT-1827).

        Every JSONL write replaces the file, so a write by anyone changes the
        inode. Third-party stores have no file to compare: ``None``.
        """
        if self._store is not self._jsonl_store:
            return None
        try:
            info = os.stat(self._jsonl_store.get_session_path(key))
        except OSError:
            return None
        return (info.st_ino, info.st_mtime_ns, info.st_size)

    def _merge_stored_turn_authority_unlocked(self, session: Session) -> None:
        """Narrow *session*'s stored authority to the file's if the file changed.

        Caller holds the session-file lock. Another manager (another process)
        or an older object of this one may have narrowed the session on disk
        since this object read or wrote it; the narrower value wins, so a
        later full save of this object never drops or widens it.
        """
        current = self._file_signature(session.key)
        if current == session.authority_file_signature:
            return
        if current is None:
            session.authority_file_signature = None
            return
        from nanobot.agent.turn_authority import ABSENT, merge_stored

        record = self._store.read_metadata(session.key)
        disk = (
            _stored_metadata(record.get("metadata")).get(_TURN_AUTHORITY_METADATA_KEY, ABSENT)
            if record is not None
            else ABSENT
        )
        memory = session.metadata.get(_TURN_AUTHORITY_METADATA_KEY, ABSENT)
        merged = merge_stored(memory, disk)
        if merged is not memory:
            session.metadata[_TURN_AUTHORITY_METADATA_KEY] = merged
        # Only now: a read that raised above leaves the old signature, so the
        # next admission or save reads the file again.
        session.authority_file_signature = current

    def refresh_stored_turn_authority(self, session: Session) -> None:
        """Before admission: pick up a restriction another writer stored (MIT-1827).

        One ``stat`` when nothing changed; the metadata record is read, under
        the session-file lock, only when the file is not the one this object
        last read or wrote.
        """
        if self._file_signature(session.key) == session.authority_file_signature:
            return
        with self.locked_session_files():
            self._merge_stored_turn_authority_unlocked(session)

    def _repair(self, key: str, *, path: Path | None = None) -> Session | None:
        """Attempt to recover a session from a corrupt JSONL file."""
        return self._jsonl_store.repair(key, path=path)

    def add_ask_state_observer(self, observer: Callable[[str], None]) -> Callable[[], None]:
        """Register *observer* for ask-ledger changes; returns the remover (MIT-2368)."""
        self._ask_state_observers.append(observer)

        def _remove() -> None:
            with suppress(ValueError):
                self._ask_state_observers.remove(observer)

        return _remove

    def _notify_ask_state(self, key: str) -> None:
        for observer in list(self._ask_state_observers):
            try:
                observer(key)
            except Exception as exc:
                # Derived notification: it must never fail the write. Only the
                # key and the error type are logged: a rendered traceback
                # could carry the question text from local variables.
                logger.warning(
                    "ask_state observer failed for session {}: {}",
                    key,
                    type(exc).__name__,
                )

    def save(self, session: Session, *, fsync: bool = False) -> None:
        """Persist a live session and retain it in the cache."""
        ask_rev_before = ask_ledger_rev(session.ask_ledger)
        with self.locked_session_files():
            if not session.policy.persist or session.deleted:
                return
            # MIT-1827: never write back a wider turn authority than the
            # file holds.
            try:
                self._merge_stored_turn_authority_unlocked(session)
                self._store.save(session, fsync=fsync)
            except BaseException:
                # The caller may restore older metadata (a goal-state
                # rollback does): forget what this object knew of the file,
                # so the next admission or save reads it again.
                session.authority_file_signature = None
                raise
            session.authority_file_signature = self._file_signature(session.key)
            self._remember(session)
            if self._indexer is not None:
                # Indexing is derived bookkeeping: it must never fail a turn.
                try:
                    self._indexer.on_session_saved(session)
                except Exception:
                    logger.exception("Recall index update failed for {}", session.key)
        if ask_ledger_rev(session.ask_ledger) != ask_rev_before:
            self._notify_ask_state(session.key)

    def save_runtime_checkpoint(self, session: Session) -> None:
        """Persist volatile recovery state without rewriting long history."""
        ask_rev_before = ask_ledger_rev(session.ask_ledger)
        with self.locked_session_files():
            if not session.policy.persist or session.deleted:
                return
            if self._store is self._jsonl_store:
                created = self._file_signature(session.key) is None
                self._jsonl_store.save_runtime_checkpoint(session)
                if created:
                    # A first checkpoint wrote the whole record: it is this
                    # object's file (MIT-1827). Sidecar-only writes leave the
                    # main file, and so the signature, alone.
                    session.authority_file_signature = self._file_signature(session.key)
                self._remember(session)
                checkpoint_only = True
            else:
                checkpoint_only = False
        if checkpoint_only:
            # A first checkpoint of a session with no file writes the full
            # record (and so a fresh ask ledger).
            if ask_ledger_rev(session.ask_ledger) != ask_rev_before:
                self._notify_ask_state(session.key)
            return
        with self.locked_session_files():
            # Third-party stores keep their existing all-or-nothing semantics until
            # they opt into a dedicated checkpoint primitive.
            self.save(session)

    def rename_model_preset(self, old_name: str, new_name: str) -> int:
        """Rename a session-scoped model preset across durable and live sessions."""
        if old_name == new_name:
            return 0

        cached = dict(self._overflow_cache.items())
        cached.update(self._cache)
        keys = set(cached)
        keys.update(item["key"] for item in self._store.list_sessions())

        changed: list[Session] = []
        try:
            for key in sorted(keys):
                session = cached.get(key) or self._load(key)
                if (
                    session is None
                    or session.metadata.get(SESSION_MODEL_PRESET_METADATA_KEY) != old_name
                ):
                    continue
                session.metadata[SESSION_MODEL_PRESET_METADATA_KEY] = new_name
                changed.append(session)
                if session.policy.persist:
                    self.save(session, fsync=True)
                else:
                    self._remember(session)
        except BaseException:
            for session in reversed(changed):
                session.metadata[SESSION_MODEL_PRESET_METADATA_KEY] = old_name
                try:
                    if session.policy.persist:
                        self.save(session, fsync=True)
                    else:
                        self._remember(session)
                except Exception:
                    logger.exception(
                        "Failed to roll back model preset rename for session {}",
                        session.key,
                    )
            raise
        return len(changed)

    def flush_all(self) -> int:
        """Re-save every cached session with fsync for durable shutdown.

        Returns the number of sessions flushed.  Errors on individual
        sessions are logged but do not prevent other sessions from being
        flushed.
        """
        flushed = 0
        cached = dict(self._overflow_cache.items())
        cached.update(self._cache)
        for key, session in cached.items():
            try:
                self.save(session, fsync=True)
                flushed += 1
            except Exception:
                logger.warning("Failed to flush session {}", key, exc_info=True)
        return flushed

    def invalidate(self, key: str) -> None:
        """Remove a session from the in-memory cache."""
        self._cache.pop(key, None)
        self._overflow_cache.pop(key, None)

    def delete_session(self, key: str) -> bool:
        """Delete persisted state and retire any object held by a background caller."""
        with self.locked_session_files():
            # Serialize the retirement with save/checkpoint, including a save
            # already queued on the file lock. Cache invalidation alone leaves
            # the caller's Session reference able to recreate the file.
            if session := self.get_cached(key):
                session.deleted = True
            self.invalidate(key)
            deleted = self._store.delete(key)
            if self._delete_observer is not None:
                self._delete_observer(key)
            if self._indexer is not None:
                try:
                    self._indexer.on_session_deleted(key)
                except Exception:
                    logger.exception("Recall index delete failed for {}", key)
            return deleted

    def restore_sessions_to_workspace(self) -> SessionRestoreResult:
        """Restore session files to the pre-relocation path for an explicit rollback."""
        return self._jsonl_store.restore_to_workspace()

    def fork_session_before_user_index(
        self,
        source_key: str,
        target_key: str,
        before_user_index: int,
    ) -> Session | None:
        """Create *target_key* from *source_key* before a global user-message index.

        ``before_user_index`` is zero-based over user messages in the full session:
        ``0`` means "before the first user message", ``1`` means "before the
        second user message", and so on. A value equal to the total user-message
        count copies the full session prefix. WebUI assistant-reply forks pass
        the next user index so the selected completed assistant turn is included.
        """
        if before_user_index < 0:
            return None
        source = self._cached(source_key) or self._load(source_key)
        if source is None:
            return None

        copied: list[dict[str, Any]] = []
        user_index = 0
        found_target = False
        for message in source.messages:
            if message.get("role") == "user" and not is_hidden_history_message(message):
                if user_index == before_user_index:
                    found_target = True
                    break
                user_index += 1
            copied.append(public_history_message(message))
        if user_index == before_user_index:
            found_target = True
        if not found_target:
            return None

        metadata = deepcopy(source.metadata)
        for key in _FORK_VOLATILE_METADATA_KEYS:
            metadata.pop(key, None)

        last_consolidated = min(source.last_archived, len(copied))
        if source.last_archived > len(copied):
            metadata.pop("_last_summary", None)
            last_consolidated = 0

        now = datetime.now()
        target = Session(
            key=target_key,
            messages=copied,
            created_at=now,
            updated_at=now,
            metadata=metadata,
            last_consolidated=last_consolidated,
        )
        self.save(target, fsync=True)
        return target

    # -- Shared rooms (Ziggy-local, MIT-1010) --------------------------------
    #
    # A shared room is a *branch* of an owner conversation that guests can
    # read and post into.  The content boundary is ``shareable_messages``:
    # only the transcript a reader could already see is copied forward.
    # Summaries, tool context, instruction metadata, runtime-context blocks and
    # every other private field stay in the owner's session.

    SHAREABLE_MESSAGE_FIELDS: frozenset[str] = frozenset(
        {
            "role",
            "content",
            "timestamp",
            "client_message_id",
            "client_message_ids",
            "participant_id",
            "participant_display_name",
        }
    )

    @classmethod
    def shareable_messages(
        cls,
        messages: list[dict[str, Any]],
        owner_display_name: str,
    ) -> list[dict[str, Any]]:
        """Copy only the transcript users could see before a room was shared.

        Allowlist, not denylist: a new private field added to a message
        elsewhere in the codebase is excluded by default rather than leaking
        into every room created afterwards.
        """
        owner = (owner_display_name or "").strip()[:64] or "Owner"
        shareable: list[dict[str, Any]] = []
        for message in messages:
            visible = cls._shareable_view(message, owner)
            if visible is not None:
                shareable.append(visible)
        return shareable

    @classmethod
    def _shareable_view(cls, message: Any, owner: str) -> dict[str, Any] | None:
        """Project one transcript entry, or ``None`` when it is not shareable.

        *owner* is the display name already clamped the way
        :meth:`shareable_messages` clamps it, so every projection path agrees
        on what an owner-credited message looks like.
        """
        if not isinstance(message, dict):
            return None
        if message.get("role") not in {"user", "assistant"}:
            return None
        if is_hidden_history_message(message):
            return None
        visible = {
            key: deepcopy(value)
            for key, value in message.items()
            if key in cls.SHAREABLE_MESSAGE_FIELDS
        }
        content = visible.get("content")
        if not isinstance(content, str) or not content.strip():
            return None
        if visible.get("role") == "user":
            visible.setdefault("participant_id", "owner")
            visible.setdefault("participant_display_name", owner)
        return visible

    def _shareable_room_messages(
        self,
        messages: list[dict[str, Any]],
        owner_display_name: str,
        *,
        source_key: str,
        source_metadata: dict[str, Any],
        destination_key: str,
    ) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
        """Project *messages* for a room clone and carry over vetted publications.

        A publication grant is copied only when the server-side provenance
        record still matches the very message that links it: the same
        full-content digest, the same timestamp and the same server-minted
        ``_published_message_id`` marker stamped by
        :meth:`grant_published_files`. The link is then rewritten to the
        destination key, so a guest can resolve it through the room session
        alone. A pasted or invented link has no record and is never granted.

        Returns ``(messages, grants, provenance)``; the caller owns merging
        the latter two into the clone metadata.
        """
        owner = (owner_display_name or "").strip()[:64] or "Owner"
        raw_grants = source_metadata.get(_PUBLISHED_GRANTS_KEY)
        raw_provenance = source_metadata.get(_PUBLISHED_PROVENANCE_KEY)
        grants = raw_grants if isinstance(raw_grants, dict) else {}
        provenance = raw_provenance if isinstance(raw_provenance, dict) else {}
        shareable: list[dict[str, Any]] = []
        copied_grants: dict[str, Any] = {}
        copied_provenance: dict[str, Any] = {}
        for message in messages:
            visible = self._shareable_view(message, owner)
            if visible is None:
                continue
            if visible.get("role") == "assistant":
                content = cast(str, visible["content"])
                digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
                timestamp = message.get("timestamp")
                message_id = message.get(_PUBLISHED_MESSAGE_ID_KEY)
                copied: list[tuple[str, str]] = []
                for file_id, grant in grants.items():
                    records = provenance.get(file_id)
                    filename = grant.get("filename") if isinstance(grant, dict) else None
                    if (
                        not isinstance(file_id, str)
                        or _PUBLISHED_FILE_ID_RE.fullmatch(file_id) is None
                        or not isinstance(filename, str)
                        or not isinstance(records, list)
                        or not any(
                            isinstance(record, dict)
                            and record.get("message_sha256") == digest
                            and record.get("timestamp") == timestamp
                            and record.get("message_id") == message_id
                            for record in records
                        )
                    ):
                        continue
                    source_url = self.published_file_url(source_key, file_id)
                    if self._has_published_markdown_link(content, source_url):
                        copied.append((file_id, filename))
                        content = content.replace(
                            source_url,
                            self.published_file_url(destination_key, file_id),
                        )
                if copied:
                    visible["content"] = content
                    destination_message_id = secrets.token_hex(16)
                    # Persisted internally so a room copied again has stable
                    # server-recorded identity even after history compaction.
                    # Output paths strip it; it is never client-supplied.
                    visible[_PUBLISHED_MESSAGE_ID_KEY] = destination_message_id
                    rewritten_digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
                    for file_id, filename in copied:
                        copied_grants[file_id] = {"filename": filename}
                        copied_provenance.setdefault(file_id, []).append(
                            {
                                "message_sha256": rewritten_digest,
                                "timestamp": timestamp,
                                "message_id": destination_message_id,
                            }
                        )
            shareable.append(visible)
        return shareable, copied_grants, copied_provenance

    def clone_session_for_shared_room(
        self,
        source_key: str,
        destination_key: str,
        *,
        metadata: dict[str, Any],
        owner_display_name: str,
        snapshot_message_count: int | None = None,
        snapshot_sha256: str | None = None,
    ) -> Session:
        """Branch *source_key* into a guest-visible room session.

        Unlike :meth:`fork_session` the clone does **not** inherit the source
        metadata: room metadata is supplied explicitly so nothing private rides
        along.  ``snapshot_message_count`` / ``snapshot_sha256`` pin the clone to
        the exact prefix the owner reviewed; a mismatch raises ``ValueError`` so
        a changed conversation is never shared unseen.
        """
        if self._get_session_path(destination_key).exists():
            raise FileExistsError(destination_key)
        if self.read_session_file(source_key) is None:
            raise FileNotFoundError(source_key)
        source = self.get_or_create(source_key)
        messages = deepcopy(source.messages)
        if snapshot_message_count is not None:
            if (
                type(snapshot_message_count) is not int
                or not 0 <= snapshot_message_count <= len(messages)
            ):
                raise ValueError("Invalid snapshot boundary")
            messages = messages[:snapshot_message_count]
            digest = hashlib.sha256(
                json.dumps(messages, sort_keys=True, default=str).encode()
            ).hexdigest()
            if not isinstance(snapshot_sha256, str) or digest != snapshot_sha256:
                raise ValueError("The preview changed; review it again")
        now = datetime.now()
        messages, file_grants, file_provenance = self._shareable_room_messages(
            messages,
            owner_display_name,
            source_key=source.key,
            source_metadata=source.metadata,
            destination_key=destination_key,
        )
        clone_metadata = deepcopy(metadata)
        # Grants are the room's own, never a copy of the source's: only the
        # publications whose provenance survived sanitization ride along, and
        # the transcript links were rewritten to the destination key above.
        clone_metadata.pop(_PUBLISHED_GRANTS_KEY, None)
        clone_metadata.pop(_PUBLISHED_PROVENANCE_KEY, None)
        if file_grants:
            clone_metadata[_PUBLISHED_GRANTS_KEY] = file_grants
            clone_metadata[_PUBLISHED_PROVENANCE_KEY] = file_provenance
        clone = Session(
            key=destination_key,
            messages=messages,
            created_at=now,
            updated_at=now,
            metadata=clone_metadata,
            last_consolidated=0,
        )
        self.save(clone, fsync=True)
        return clone

    def set_session_title(
        self,
        key: str,
        title: str,
        *,
        room_id: str | None = None,
        title_revision: int | None = None,
    ) -> str:
        """Rename a session, honouring the shared-room revision protocol.

        Returns ``updated`` / ``missing`` / ``shared`` / ``older``.  Without a
        ``room_id`` a shared-room session refuses the rename (``shared``) so the
        owner route cannot create a split-brain title against ziggy-control's
        mirror.  With one, an out-of-order mirror write loses (``older``) rather
        than overwriting a newer title.
        """
        persisted = self.read_session_file(key)
        if persisted is None or persisted.get("key") != key:
            return "missing"
        session = self.get_or_create(key)
        metadata = session.metadata if isinstance(session.metadata, dict) else {}
        if room_id is None and metadata.get("shared_room") is True:
            return "shared"
        if room_id is not None and (
            metadata.get("shared_room") is not True or metadata.get("room_id") != room_id
        ):
            return "missing"
        if title_revision is not None:
            current = metadata.get("shared_room_title_revision", 0)
            current = current if isinstance(current, int) and not isinstance(current, bool) else 0
            if title_revision < current:
                return "older"
            metadata["shared_room_title_revision"] = title_revision
        metadata["title"] = title
        # Explicit names such as "Chat" are meaningful; clients must not
        # substitute a message preview for them.
        metadata["title_user_defined"] = True
        session.metadata = metadata
        self.save(session, fsync=True)
        return "updated"

    def read_session_file(self, key: str) -> dict[str, Any] | None:
        """Read a session without populating the cache."""
        return cast(dict[str, Any] | None, self._store.read(key))

    # -- Private Markdown publications (MIT-1030, ported from 0.2.x) --------

    @staticmethod
    def published_file_url(session_key: str, file_id: str) -> str:
        """Return the one canonical relative route emitted by ``publish_file``."""
        if _PUBLISHED_FILE_ID_RE.fullmatch(file_id) is None:
            raise ValueError("invalid published file id")
        return f"/api/sessions/{quote(session_key, safe='')}/files/{file_id}"

    @staticmethod
    def _has_published_markdown_link(content: str, url: str) -> bool:
        """Recognize the exact Markdown-link URL shape emitted by the tool."""
        return f"]({url})" in content

    def store_published_snapshot(self, filename: object, payload: object) -> str:
        """Atomically persist immutable publication bytes in the server store.

        Both parameters are validated rather than trusted: the caller chain
        reaches back into model-influenced data, so the type checks here are
        the last gate before bytes hit the runtime-owned store.
        """
        if not isinstance(payload, bytes) or len(payload) > _MAX_PUBLISHED_FILE_BYTES:
            raise ValueError("invalid published file payload")
        if not isinstance(filename, str) or not filename.endswith(".md"):
            raise ValueError("invalid published filename")
        # Owner-only on both levels: the shared parent and this store.
        for directory in (self.published_files_dir.parent, self.published_files_dir):
            ensure_dir(directory)
            with suppress(OSError):
                os.chmod(directory, 0o700)
        directory_fd = os.open(
            self.published_files_dir,
            os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
        )
        try:
            for _ in range(8):
                file_id = secrets.token_hex(16)
                temp_name = f".{file_id}.tmp"
                try:
                    fd = os.open(
                        temp_name,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW,
                        0o600,
                        dir_fd=directory_fd,
                    )
                except FileExistsError:
                    continue
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(payload)
                        handle.flush()
                        os.fsync(handle.fileno())
                    # link(2), unlike replace, never overwrites an existing
                    # id. Both names are resolved from the trusted directory
                    # descriptor, so a path race cannot redirect storage.
                    try:
                        os.link(
                            temp_name,
                            file_id,
                            src_dir_fd=directory_fd,
                            dst_dir_fd=directory_fd,
                            follow_symlinks=False,
                        )
                    except FileExistsError:
                        continue
                    os.unlink(temp_name, dir_fd=directory_fd)
                    os.fsync(directory_fd)
                    return file_id
                finally:
                    with suppress(FileNotFoundError):
                        os.unlink(temp_name, dir_fd=directory_fd)
        finally:
            os.close(directory_fd)
        raise OSError("could not allocate a publication id")

    def _snapshot_bytes(self, file_id: str) -> bytes | None:
        if _PUBLISHED_FILE_ID_RE.fullmatch(file_id) is None:
            return None
        directory_fd = -1
        try:
            directory_fd = os.open(
                self.published_files_dir,
                os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
            )
            fd = os.open(
                file_id,
                os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory_fd,
            )
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_PUBLISHED_FILE_BYTES:
                    return None
                chunks: list[bytes] = []
                remaining = _MAX_PUBLISHED_FILE_BYTES + 1
                while remaining:
                    chunk = os.read(fd, min(64 * 1024, remaining))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                data = b"".join(chunks)
                return data if len(data) <= _MAX_PUBLISHED_FILE_BYTES else None
            finally:
                os.close(fd)
        except OSError:
            return None
        finally:
            if directory_fd >= 0:
                os.close(directory_fd)

    def read_published_file(self, session_key: str, file_id: str) -> tuple[str, bytes] | None:
        """Return a granted snapshot only; ids are never global capabilities."""
        if _PUBLISHED_FILE_ID_RE.fullmatch(file_id) is None:
            return None
        raw_record = self.read_session_file(session_key)
        if not isinstance(raw_record, dict):
            return None
        if raw_record.get("key") != session_key:
            return None
        raw_metadata = raw_record.get("metadata")
        if not isinstance(raw_metadata, dict):
            return None
        metadata = cast(dict[str, Any], raw_metadata)
        raw_grants = metadata.get(_PUBLISHED_GRANTS_KEY)
        if not isinstance(raw_grants, dict):
            return None
        grants = cast(dict[str, Any], raw_grants)
        raw_grant = grants.get(file_id)
        if not isinstance(raw_grant, dict):
            return None
        grant = cast(dict[str, Any], raw_grant)
        filename = grant.get("filename")
        if not isinstance(filename, str) or not filename.endswith(".md"):
            return None
        data = self._snapshot_bytes(file_id)
        return (filename, data) if data is not None else None

    def grant_published_files(
        self,
        session: Session,
        publications: dict[str, str],
        *,
        messages: Iterable[dict[str, Any]],
    ) -> None:
        """Grant only tool publications rendered in a final visible answer.

        *messages* are this run's persisted transcript entries (the objects
        returned by ``AgentLoop._save_turn``), not an index into
        ``session.messages``: the transcript prefix may be rewritten during a
        turn, so a start index captured before the run is not a stable boundary.

        The full assistant-message digest is durable provenance.  Room cloning
        later requires that digest as well as the exact canonical URL, so a
        pasted or invented id cannot become a room grant.
        """
        if not publications:
            return
        raw_grants = session.metadata.setdefault(_PUBLISHED_GRANTS_KEY, {})
        raw_provenance = session.metadata.setdefault(_PUBLISHED_PROVENANCE_KEY, {})
        if not isinstance(raw_grants, dict) or not isinstance(raw_provenance, dict):
            return
        grants = cast(dict[str, Any], raw_grants)
        provenance = cast(dict[str, Any], raw_provenance)
        for message in messages:
            if message.get("role") != "assistant" or message.get("tool_calls"):
                continue
            content = message.get("content")
            if not isinstance(content, str):
                continue
            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
            timestamp = message.get("timestamp")
            for file_id, filename in publications.items():
                if (
                    _PUBLISHED_FILE_ID_RE.fullmatch(file_id) is None
                    or not filename.endswith(".md")
                    or not self._has_published_markdown_link(
                        content, self.published_file_url(session.key, file_id)
                    )
                    or self._snapshot_bytes(file_id) is None
                ):
                    continue
                message_id = message.get(_PUBLISHED_MESSAGE_ID_KEY)
                if (
                    not isinstance(message_id, str)
                    or _PUBLISHED_FILE_ID_RE.fullmatch(message_id) is None
                ):
                    message_id = secrets.token_hex(16)
                    message[_PUBLISHED_MESSAGE_ID_KEY] = message_id
                grants[file_id] = {"filename": filename}
                raw_records = provenance.setdefault(file_id, [])
                if not isinstance(raw_records, list):
                    continue
                records = cast(list[Any], raw_records)
                record = {
                    "message_sha256": digest,
                    "timestamp": timestamp,
                    "message_id": message_id,
                }
                if record not in records:
                    records.append(record)

    def read_session_snapshot(self, key: str) -> Session | None:
        """Load a detached session snapshot without populating the runtime cache."""
        # Through ``_load`` so the snapshot records the file it read (MIT-1827).
        return self._load(key)

    def read_session_metadata(self, key: str) -> dict[str, Any] | None:
        """Read session metadata without loading the transcript."""
        return cast(dict[str, Any] | None, self._store.read_metadata(key))

    def update_session_metadata(
        self,
        key: str,
        updates: dict[str, Any],
        *,
        fsync: bool = False,
        touch_updated_at: bool = False,
    ) -> bool:
        """Atomically update metadata without replacing session history.

        A ``REMOVE_METADATA_KEY`` value removes that key.

        The cached session object is updated before the session-file lock is
        released, so a save of that object (which takes the same lock) can
        never write the old values back over the new ones.
        """
        stamp = datetime.now() if touch_updated_at else None
        with self.locked_session_files():
            before = self._file_signature(key)
            updated = self._store.update_metadata(
                key,
                updates,
                fsync=fsync,
                touch_updated_at=touch_updated_at,
                updated_at=stamp,
            )
            if updated and (session := self.get_cached(key)) is not None:
                apply_metadata_updates(session.metadata, updates)
                if session.authority_file_signature == before:
                    # It was in step with the file, and this update changed
                    # only the keys just applied to it too.
                    session.authority_file_signature = self._file_signature(key)
                if stamp is not None:
                    session.updated_at = stamp
                    if self._store is self._jsonl_store and isinstance(
                        session.metadata.get(_RUNTIME_CHECKPOINT_KEY), dict
                    ):
                        # The in-flight sidecar is only trusted while its
                        # base_updated_at matches the main record, so re-base
                        # it or the bump would silently drop the
                        # awaiting_tools checkpoint a crash mid-tool needs
                        # (SR-09).
                        self._jsonl_store.save_runtime_checkpoint(session)
        return updated

    def merge_session_metadata(
        self,
        key: str,
        merge: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        fsync: bool = False,
    ) -> dict[str, Any] | None:
        """Read, merge and write metadata as one step under the file lock.

        ``merge`` gets the metadata as stored now and returns the keys to
        write; it may raise to abort without writing. Returns the metadata
        after the write, or None when the session does not exist. Callers that
        computed a partial change from an older read use this so a concurrent
        writer's change is merged, not overwritten.
        """
        with self.locked_session_files():
            record = self._store.read_metadata(key)
            if record is None:
                return None
            current = record.get("metadata")
            current = dict(current) if isinstance(current, dict) else {}
            updates = merge(current)
            if not self.update_session_metadata(key, updates, fsync=fsync):
                return None
            apply_metadata_updates(current, updates)
            return current

    def list_sessions(self) -> list[dict[str, Any]]:
        return cast(list[dict[str, Any]], self._store.list_sessions())
