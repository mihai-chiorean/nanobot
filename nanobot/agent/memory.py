"""Memory storage, transcript archiving, and session checkpoint consolidation."""

# Tool schemas are installed by the ``@tool_parameters`` class decorator at
# runtime; static analyzers cannot observe that it clears ``parameters`` from
# ``__abstractmethods__`` before these classes are instantiated.
# pyright: reportAbstractUsage=false, reportPrivateUsage=false

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import threading
import weakref
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, cast
from uuid import uuid4

from loguru import logger

from nanobot.events import NO_EVENTS, ContextCompactionEvent, EventSink
from nanobot.llm_usage.context import llm_usage_source
from nanobot.providers.base import LLMProvider, LLMResponse, ProviderConversationState
from nanobot.providers.conversation_state import ProviderConversationStateController
from nanobot.runtime_context import public_history_messages
from nanobot.session.manager import Session, SessionManager
from nanobot.session.summary import is_summary_checkpoint, session_summary_from_metadata
from nanobot.utils.gitstore import DEFAULT_TRACKED_PATTERNS, GitStore, history_dir_for
from nanobot.utils.helpers import (
    build_assistant_message,
    content_with_media_breadcrumbs,
    ensure_dir,
    estimate_prompt_tokens_chain,
    strip_think,
    truncate_text,
    truncate_text_to_tokens,
)
from nanobot.utils.prompt_templates import render_template
from nanobot.utils.workspace_prompts import (
    WORKSPACE_PROMPT_MAX_CHARS,
    has_workspace_prompt_override,
    load_workspace_prompt_override,
    workspace_prompt_file,
)

if TYPE_CHECKING:
    from nanobot.agent.tools.registry import ToolRegistry
    from nanobot.utils.llm_runtime import LLMRuntime

# ---------------------------------------------------------------------------
# MemoryStore — pure file I/O layer
# ---------------------------------------------------------------------------

#: Sidecar carrying the source of each fact in MEMORY.md (MIT-1441).
#: Written by code — from the Dream run's git diff, which is ground truth —
#: never by the Dream model turn itself: a free-form file-editing agent can
#: neither reliably attach nor preserve an inline provenance comment, so the
#: provenance lives beside the file it describes instead of inside it.
PROVENANCE_FILENAME = "provenance.jsonl"


def provenance_key(line: str) -> str:
    """The sidecar key for one MEMORY.md fact line.

    Writer (:meth:`MemoryStore.record_dream_provenance`) and reader
    (``memory_explain``) both go through this, so a lookup can never drift
    from the form the record was stored under.
    """
    return hashlib.sha256(line.strip().encode("utf-8")).hexdigest()[:16]


def count_tokens(text: str) -> int:
    """Token count for memory budgeting, matching the model's tokenizer.

    Uses tiktoken ``cl100k_base`` (the encoding file ships in the runtime
    image via ``TIKTOKEN_CACHE_DIR``). If tiktoken cannot load — offline dev
    box, missing cache — falls back to a conservative ``len(text) // 4`` so
    Dream budgeting degrades to an estimate instead of failing.
    """
    if not text:
        return 0
    try:
        # Late import keeps the lru_cache lookup monkeypatchable in tests and
        # mirrors truncate_text_to_tokens' tiktoken-availability handling.
        from nanobot.utils.helpers import _get_token_encoding

        return len(_get_token_encoding().encode(text))
    except Exception:
        return len(text) // 4


_DREAM_HISTORY_READ_DENIAL = (
    "The history entries to consolidate are already in your prompt under "
    "'Conversation History'. Work from those and from the memory files; the raw "
    "history log is not part of a Dream run."
)


class MemoryStore:
    """Pure file I/O for memory files: MEMORY.md, archive.md, history.jsonl,
    SOUL.md, USER.md."""

    _DEFAULT_MAX_HISTORY = 1000
    # Durable files whose real working-tree delta grounds Dream commit messages.
    # Deliberately excludes memory/.dream_cursor so progress bookkeeping never
    # appears as a durable-memory edit in the audit record.
    # memory/provenance.jsonl is deliberately absent too: it is written by code
    # FROM this diff (record_dream_provenance), never by the model turn, so
    # diffing it here would be circular. It rides in the same auto-commit via
    # GitStore's tracked-file list instead.
    # memory/archive.md is included (MIT-1871): Dream demotes facts there, and
    # an archive-only edit must still produce a commit /dream-restore can undo.
    _DREAM_CONTENT_PATHS = ("SOUL.md", "USER.md", "memory/MEMORY.md", "memory/archive.md")
    _LEGACY_ENTRY_START_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2}[^\]]*)\]\s*")
    _LEGACY_TIMESTAMP_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\]\s*")
    _LEGACY_RAW_MESSAGE_RE = re.compile(
        r"^\[\d{4}-\d{2}-\d{2}[^\]]*\]\s+[A-Z][A-Z0-9_]*(?:\s+\[tools:\s*[^\]]+\])?:"
    )

    def __init__(self, workspace: Path, max_history_entries: int = _DEFAULT_MAX_HISTORY):
        from nanobot.config.schema import DreamConfig

        self.workspace = workspace
        self.max_history_entries = max_history_entries
        # Token budget for the injected core (memory/MEMORY.md). DreamConfig is
        # the source of truth; the Agent overwrites this from config when the
        # loop is built (see AgentLoop.from_config wiring).
        self.core_memory_tokens = DreamConfig().core_memory_tokens
        self.memory_dir = ensure_dir(workspace / "memory")
        self.memory_file = self.memory_dir / "MEMORY.md"
        # Facts Dream retires out of the injected MEMORY.md (MIT-1874). Also a
        # plain file Dream rewrites directly; the recall index catches those
        # edits with its mtime check at search time.
        self.archive_file = self.memory_dir / "archive.md"
        self.history_file = self.memory_dir / "history.jsonl"
        self.provenance_file = self.memory_dir / PROVENANCE_FILENAME
        self.legacy_history_file = self.memory_dir / "HISTORY.md"
        self.soul_file = workspace / "SOUL.md"
        self.user_file = workspace / "USER.md"
        self._cursor_file = self.memory_dir / ".cursor"
        self._dream_cursor_file = self.memory_dir / ".dream_cursor"
        self._corruption_logged = False  # rate-limit invalid cursor warning
        self._malformed_entry_logged = False  # rate-limit bad history shape warning
        self._oversize_logged = False  # rate-limit oversized-entry warning
        self._dream_prompt_oversize_logged = False
        self._append_lock = threading.Lock()  # serialize cursor allocation + append
        # MIT-1591: one lock over the whole provenance read-dedup-append-prune
        # sequence, so two Dream runs sharing a store can never interleave and
        # double-append (or clobber each other's prune rewrite).
        self._provenance_lock = threading.Lock()
        # Ziggy-local (fork, MIT-1013): the curated layer feeds recall too, so
        # `recall` can surface a remembered fact and not only raw chat. Set by
        # the Agent once the per-workspace index exists; None in plain CLI use.
        self._recall: Any = None
        # SM-01 (MIT-1842): bare history repo OUTSIDE the workspace so the
        # agent's file tools cannot rewrite its own undo history. The derived
        # path is workspace-only (see history_dir_for); the file-tool resolver
        # independently refuses it.
        self._git = GitStore(
            workspace,
            tracked_files=DEFAULT_TRACKED_PATTERNS,
            git_dir=history_dir_for(workspace) / "workspace.git",
        )
        self._maybe_migrate_legacy_history()

    @property
    def git(self) -> GitStore:
        return self._git

    def set_recall_indexer(self, indexer: Any) -> None:
        """Attach the recall index fed by curated-memory writes (Ziggy-local)."""
        self._recall = indexer
        self._reindex_curated()

    def _reindex_curated(self) -> None:
        if self._recall is None:
            return
        try:
            self._recall.index_memory_files(self)
        except Exception:
            logger.exception("Recall index update failed for curated memory")

    # -- generic helpers -----------------------------------------------------

    @staticmethod
    def read_file(path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""

    def _maybe_migrate_legacy_history(self) -> None:
        """One-time upgrade from legacy HISTORY.md to history.jsonl.

        The migration is best-effort and prioritizes preserving as much content
        as possible over perfect parsing.
        """
        if not self.legacy_history_file.exists():
            return
        if self.history_file.exists() and self.history_file.stat().st_size > 0:
            return

        try:
            legacy_text = self.legacy_history_file.read_text(
                encoding="utf-8",
                errors="replace",
            )
        except OSError:
            logger.exception("Failed to read legacy HISTORY.md for migration")
            return

        entries = self._parse_legacy_history(legacy_text)
        try:
            if entries:
                self._write_entries(entries)
                last_cursor = entries[-1]["cursor"]
                self._cursor_file.write_text(str(last_cursor), encoding="utf-8")
                # Default to "already processed" so upgrades do not replay the
                # user's entire historical archive into Dream on first start.
                self._dream_cursor_file.write_text(str(last_cursor), encoding="utf-8")

            backup_path = self._next_legacy_backup_path()
            self.legacy_history_file.replace(backup_path)
            logger.info(
                "Migrated legacy HISTORY.md to history.jsonl ({} entries)",
                len(entries),
            )
        except Exception:
            logger.exception("Failed to migrate legacy HISTORY.md")

    def _parse_legacy_history(self, text: str) -> list[dict[str, Any]]:
        normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
        if not normalized:
            return []

        fallback_timestamp = self._legacy_fallback_timestamp()
        entries: list[dict[str, Any]] = []
        chunks = self._split_legacy_history_chunks(normalized)

        for cursor, chunk in enumerate(chunks, start=1):
            timestamp = fallback_timestamp
            content = chunk
            match = self._LEGACY_TIMESTAMP_RE.match(chunk)
            if match:
                timestamp = match.group(1)
                remainder = chunk[match.end():].lstrip()
                if remainder:
                    content = remainder

            entries.append({
                "cursor": cursor,
                "timestamp": timestamp,
                "content": content,
            })
        return entries

    def _split_legacy_history_chunks(self, text: str) -> list[str]:
        lines = text.split("\n")
        chunks: list[str] = []
        current: list[str] = []
        saw_blank_separator = False

        for line in lines:
            if saw_blank_separator and line.strip() and current:
                chunks.append("\n".join(current).strip())
                current = [line]
                saw_blank_separator = False
                continue
            if self._should_start_new_legacy_chunk(line, current):
                chunks.append("\n".join(current).strip())
                current = [line]
                saw_blank_separator = False
                continue
            current.append(line)
            saw_blank_separator = not line.strip()

        if current:
            chunks.append("\n".join(current).strip())
        return [chunk for chunk in chunks if chunk]

    def _should_start_new_legacy_chunk(self, line: str, current: list[str]) -> bool:
        if not current:
            return False
        if not self._LEGACY_ENTRY_START_RE.match(line):
            return False
        if self._is_raw_legacy_chunk(current) and self._LEGACY_RAW_MESSAGE_RE.match(line):
            return False
        return True

    def _is_raw_legacy_chunk(self, lines: list[str]) -> bool:
        first_nonempty = next((line for line in lines if line.strip()), "")
        match = self._LEGACY_TIMESTAMP_RE.match(first_nonempty)
        if not match:
            return False
        return first_nonempty[match.end():].lstrip().startswith("[RAW]")

    def _legacy_fallback_timestamp(self) -> str:
        try:
            return datetime.fromtimestamp(
                self.legacy_history_file.stat().st_mtime,
            ).strftime("%Y-%m-%d %H:%M")
        except OSError:
            return datetime.now().strftime("%Y-%m-%d %H:%M")

    def _next_legacy_backup_path(self) -> Path:
        candidate = self.memory_dir / "HISTORY.md.bak"
        suffix = 2
        while candidate.exists():
            candidate = self.memory_dir / f"HISTORY.md.bak.{suffix}"
            suffix += 1
        return candidate

    # -- MEMORY.md (long-term facts) -----------------------------------------

    def read_memory(self) -> str:
        return self.read_file(self.memory_file)

    def write_memory(self, content: str) -> None:
        self.memory_file.write_text(content, encoding="utf-8")
        self._reindex_curated()

    # -- memory/archive.md (facts retired from MEMORY.md by Dream) ----------

    def read_archive(self) -> str:
        return self.read_file(self.archive_file)

    def write_archive(self, content: str) -> None:
        self.archive_file.write_text(content, encoding="utf-8")
        self._reindex_curated()

    # -- SOUL.md -------------------------------------------------------------

    def read_soul(self) -> str:
        return self.read_file(self.soul_file)

    def write_soul(self, content: str) -> None:
        self.soul_file.write_text(content, encoding="utf-8")
        self._reindex_curated()

    # -- USER.md -------------------------------------------------------------

    def read_user(self) -> str:
        return self.read_file(self.user_file)

    def write_user(self, content: str) -> None:
        self.user_file.write_text(content, encoding="utf-8")
        self._reindex_curated()

    # -- context injection (used by context.py) ------------------------------

    def get_memory_context(self) -> str:
        long_term = self.read_memory()
        return f"## Long-term Memory\n{long_term}" if long_term else ""

    # -- history.jsonl — append-only, JSONL format ---------------------------

    def _normalize_history_entry(
        self,
        entry: str,
        *,
        max_chars: int | None = None,
    ) -> str:
        """Return the exact bounded, model-safe text accepted by the journal."""
        limit = max_chars if max_chars is not None else _HISTORY_ENTRY_HARD_CAP
        raw = entry.rstrip()
        content = strip_think(raw)
        if len(content) > limit:
            if not self._oversize_logged:
                self._oversize_logged = True
                logger.warning(
                    "history entry exceeds {} chars ({}); truncating. "
                    "Usually means a caller forgot its own cap; "
                    "further occurrences suppressed.",
                    limit,
                    len(content),
                )
            content = truncate_text(content, limit)
        return content

    def append_history(
        self,
        entry: str,
        *,
        max_chars: int | None = None,
        session_key: str | None = None,
    ) -> int:
        """Append *entry* to history.jsonl and return its auto-incrementing cursor.

        Entries are passed through `strip_think` to drop template-level leaks
        (e.g. unclosed `<think` prefixes, `<channel|>` markers) before being
        persisted. If the cleaned content is empty but the raw entry wasn't,
        the record is persisted with an empty string rather than falling back
        to the raw leak — otherwise `strip_think`'s guarantees would be
        undone when Dream consumes the journal entry.

        A defensive cap (*max_chars*, default ``_HISTORY_ENTRY_HARD_CAP``) is
        applied as a final safety net: individual callers should cap their own
        content more tightly; this default only exists to catch unintentional
        large writes (e.g. an LLM echoing its input back as a "summary").
        """
        content = self._normalize_history_entry(entry, max_chars=max_chars)
        if entry.rstrip() and not content:
            logger.debug(
                "history entry stripped to empty (likely template leak); "
                "persisting empty content to avoid re-polluting Dream input",
            )
        return self._append_history_record(content, session_key=session_key)

    def _append_history_record(self, content: str, *, session_key: str | None = None) -> int:
        """Persist already sanitized, bounded content without rewriting chunk edges."""
        ts = datetime.now().strftime("%Y-%m-%d %H:%M")
        # Cursor allocation and the append must be atomic: concurrent writers
        # could otherwise read the same current cursor and emit duplicates.
        with self._append_lock:
            cursor = self._next_cursor()
            record = {"cursor": cursor, "timestamp": ts, "content": content}
            if session_key:
                record["session_key"] = session_key
            with open(self.history_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
            self._cursor_file.write_text(str(cursor), encoding="utf-8")
        # Consolidation summaries are the densest thing in memory: one line per
        # archived chunk, already stripped. Index them as they are written.
        if content and self._recall is not None:
            try:
                self._recall.index.append_text(
                    f"history:{session_key or 'shared'}",
                    content,
                    kind="history",
                    ts=ts,
                )
            except Exception:
                logger.exception("Recall index update failed for history entry")
        return cursor

    @staticmethod
    def _valid_cursor(value: Any) -> int | None:
        """Non-negative int cursors only; reject bool (``isinstance(True, int)`` is True)."""
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        return value

    def _iter_valid_entries(self) -> Iterator[tuple[dict[str, Any], int]]:
        """Yield ``(entry, cursor)`` for well-formed entries; warn once on corruption."""
        poisoned: Any = None
        malformed_cursor: int | None = None
        for entry in self._read_entries():
            raw = entry.get("cursor")
            if raw is None:
                continue
            cursor = self._valid_cursor(raw)
            if cursor is None:
                poisoned = raw
                continue
            if not self._valid_history_payload(entry):
                malformed_cursor = cursor
                continue
            yield entry, cursor
        if poisoned is not None and not self._corruption_logged:
            self._corruption_logged = True
            logger.warning(
                "history.jsonl contains an invalid cursor ({!r}); dropping it. "
                "Usually caused by an external writer; further occurrences suppressed.",
                poisoned,
            )
        if malformed_cursor is not None and not self._malformed_entry_logged:
            self._malformed_entry_logged = True
            logger.warning(
                "history.jsonl contains a malformed entry at cursor {}; dropping it. "
                "Usually caused by an external writer; further occurrences suppressed.",
                malformed_cursor,
            )

    @staticmethod
    def _valid_history_payload(entry: dict[str, Any]) -> bool:
        if not isinstance(entry.get("timestamp"), str):
            return False
        if not isinstance(entry.get("content"), str):
            return False
        session_key = entry.get("session_key")
        return session_key is None or isinstance(session_key, str)

    def _read_cursor_counter(self) -> int | None:
        """Return the persisted cursor counter when it is usable."""
        if not self._cursor_file.exists():
            return None
        with suppress(ValueError, OSError):
            cursor = int(self._cursor_file.read_text(encoding="utf-8").strip())
            if cursor >= 0:
                return cursor
        return None

    def _next_cursor(self) -> int:
        """Read the current cursor counter and return the next value."""
        cursor_counter = self._read_cursor_counter()
        last = self._read_last_entry() or {}
        last_cursor = self._valid_cursor(last.get("cursor"))
        if cursor_counter is not None:
            if last_cursor is not None:
                return max(cursor_counter, last_cursor) + 1
            max_history_cursor = max((c for _, c in self._iter_valid_entries()), default=0)
            return max(cursor_counter, max_history_cursor) + 1

        # Fast path: trust the tail when intact.  Otherwise scan the whole
        # file and take ``max`` — that stays correct even if the monotonic
        # invariant was broken by external writes.
        if last_cursor is not None:
            return last_cursor + 1
        return max((c for _, c in self._iter_valid_entries()), default=0) + 1

    def read_unprocessed_history(self, since_cursor: int) -> list[dict[str, Any]]:
        """Return history entries with a valid cursor > *since_cursor*."""
        return [e for e, c in self._iter_valid_entries() if c > since_cursor]

    def compact_history(self) -> None:
        """Drop oldest processed entries without discarding pending Dream input."""
        if self.max_history_entries <= 0:
            return
        entries = self._read_entries()
        if len(entries) <= self.max_history_entries:
            return
        last_dream_cursor = self.get_last_dream_cursor()
        first_unprocessed = next(
            (
                index
                for index, entry in enumerate(entries)
                if (
                    (cursor := self._valid_cursor(entry.get("cursor"))) is not None
                    and cursor > last_dream_cursor
                )
            ),
            len(entries),
        )
        keep_from = min(len(entries) - self.max_history_entries, first_unprocessed)
        kept = entries[keep_from:]
        if len(kept) > self.max_history_entries:
            logger.warning(
                "History compaction retained {} unprocessed entries beyond the configured "
                "limit of {}",
                len(kept),
                self.max_history_entries,
            )
        self._write_entries(kept)

    # -- JSONL helpers -------------------------------------------------------

    def _read_entries(self) -> list[dict[str, Any]]:
        """Read all entries from history.jsonl."""
        entries: list[dict[str, Any]] = []
        with suppress(FileNotFoundError):
            with open(self.history_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            parsed: object = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(parsed, dict):
                            entries.append(cast(dict[str, Any], parsed))

        return entries

    def _read_last_entry(self) -> dict[str, Any] | None:
        """Read the last entry from the JSONL file efficiently."""
        try:
            with open(self.history_file, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                if size == 0:
                    return None
                read_size = min(size, 4096)
                f.seek(size - read_size)
                data = f.read().decode("utf-8")
                lines = [line for line in data.split("\n") if line.strip()]
                if not lines:
                    return None
                parsed: object = json.loads(lines[-1])
                return cast(dict[str, Any], parsed) if isinstance(parsed, dict) else None
        except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
            return None

    def _write_entries(self, entries: list[dict[str, Any]]) -> None:
        """Overwrite history.jsonl with the given entries (atomic write)."""
        tmp_path = self.history_file.with_suffix(self.history_file.suffix + ".tmp")
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                for entry in entries:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.history_file)

            # fsync the directory so the rename is durable.
            # On Windows, opening a directory with O_RDONLY raises
            # PermissionError — skip the dir sync there (NTFS
            # journals metadata synchronously).
            with suppress(PermissionError):
                fd = os.open(str(self.history_file.parent), os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    # -- dream cursor --------------------------------------------------------

    def get_last_dream_cursor(self) -> int:
        if self._dream_cursor_file.exists():
            with suppress(ValueError, OSError):
                return int(self._dream_cursor_file.read_text(encoding="utf-8").strip())
        return 0

    def set_last_dream_cursor(self, cursor: int) -> None:
        self._dream_cursor_file.write_text(str(cursor), encoding="utf-8")

    def get_latest_cursor(self) -> int:
        return max(self._next_cursor() - 1, 0)

    @property
    def dream_prompt_file(self) -> Path:
        return workspace_prompt_file(self.workspace, "dream")

    def has_dream_prompt_override(self) -> bool:
        return has_workspace_prompt_override(self.dream_prompt_file)

    @staticmethod
    def default_dream_prompt(
        *,
        core_tokens: int = 0,
        core_budget: int | None = None,
    ) -> str:
        from nanobot.agent.skills import BUILTIN_SKILLS_DIR
        from nanobot.config.schema import DreamConfig

        if core_budget is None:
            core_budget = DreamConfig().core_memory_tokens
        return render_template(
            "agent/dream.md",
            strip=True,
            skill_creator_path=str(BUILTIN_SKILLS_DIR / "skill-creator" / "SKILL.md"),
            core_tokens=core_tokens,
            core_budget=core_budget,
        )

    def core_memory_stats(self) -> tuple[int, int]:
        """(current core token count, budget) for memory/MEMORY.md."""
        return (count_tokens(self.read_memory()), self.core_memory_tokens)

    def core_memory_line(self) -> str:
        """Budget line for Dream commit bodies and INFO logs."""
        tokens, budget = self.core_memory_stats()
        return f"core: {tokens}/{budget} tokens"

    def _dream_template(self) -> str:
        text, original_chars = load_workspace_prompt_override(self.dream_prompt_file)
        if text is not None:
            if (
                original_chars > WORKSPACE_PROMPT_MAX_CHARS
                and not self._dream_prompt_oversize_logged
            ):
                self._dream_prompt_oversize_logged = True
                logger.warning(
                    "workspace Dream prompt exceeds {} chars ({}); truncating. "
                    "Further occurrences suppressed.",
                    WORKSPACE_PROMPT_MAX_CHARS, original_chars,
                )
            return text
        return self.default_dream_prompt(
            core_tokens=count_tokens(self.read_memory()),
            core_budget=self.core_memory_tokens,
        )

    def build_dream_prompt(
        self, *, max_entries: int = 20
    ) -> tuple[str, int, list[dict[str, Any]]] | None:
        """Build the Dream prompt with unprocessed history context.

        Returns ``(prompt, last_cursor, batch)`` or ``None`` if nothing to
        process, where *batch* is the list of raw history entries fed into the
        prompt. The caller threads *batch* to :meth:`record_dream_provenance`
        so the fact provenance names the very entries the run consumed.

        The current contents of the durable memory files (SOUL.md, USER.md,
        memory/MEMORY.md) reach Dream through the normal agent system context.
        """
        last_cursor = self.get_last_dream_cursor()
        entries = self.read_unprocessed_history(since_cursor=last_cursor)
        if not entries:
            return None

        batch = entries[:max_entries]
        history_text = "\n".join(
            f"[{e['timestamp']}] {truncate_text(e['content'], 1000)}"
            for e in batch
        )
        template = self._dream_template()
        prompt = f"{template}\n\n## Conversation History\n{history_text}"
        return (prompt, batch[-1]["cursor"], batch)

    def dream_content_diff(self) -> str:
        """Structured summary of uncommitted changes to the durable memory files.

        Returns "" when git is unavailable or no content file changed. This is
        the ground-truth input for diff-grounded Dream commit messages.
        """
        if not self._git.is_initialized():
            return ""
        return self._git.summarize_working_tree(list(self._DREAM_CONTENT_PATHS))

    # -- MEMORY.md provenance sidecar (MIT-1441) -------------------------------

    _MEMORY_DIFF_FILE = "memory/MEMORY.md"

    @classmethod
    def _added_memory_lines(cls, diff_body: str) -> list[str]:
        """Fact lines *diff_body* added to memory/MEMORY.md, in order.

        *diff_body* is the string :meth:`dream_content_diff` returns (a
        per-file ``+N -M`` summary plus a fenced ```diff block of unified
        hunks, see :meth:`GitStore.summarize_working_tree`). The added lines
        of that diff are the ground truth of what the Dream run wrote — no
        model compliance is involved, which is why provenance is parsed from
        the diff rather than asked of the model.

        Blank lines and Markdown headings (``#``…) are structural, not facts,
        and are skipped: a heading carries no claim to trace back to a
        conversation, and recording it would bury the real entries.
        """
        added: list[str] = []
        seen: set[str] = set()
        in_memory_file = False
        for line in diff_body.splitlines():
            if line.startswith("+++ "):
                in_memory_file = line[4:].strip() == cls._MEMORY_DIFF_FILE
                continue
            if line.startswith("--- "):
                in_memory_file = False
                continue
            if not in_memory_file or not line.startswith("+"):
                continue
            fact = line[1:].strip()
            if not fact or fact.startswith("#"):
                continue
            if fact not in seen:
                seen.add(fact)
                added.append(fact)
        return added

    def _read_provenance_records(self) -> list[dict[str, Any]]:
        """Read all records from provenance.jsonl; never raises.

        The sidecar is an audit enhancement, so an unreadable file — missing,
        locked, or a mid-read I/O error — reads as "no records" instead of
        propagating into the async Dream run or the memory_explain tool.
        """
        return self._read_provenance_records_checked() or []

    def _read_provenance_records_checked(self) -> list[dict[str, Any]] | None:
        """Like :meth:`_read_provenance_records`, but distinguishes an unreadable
        sidecar (``None``) from an empty one (``[]``).

        A caller about to rewrite the file must treat ``None`` as "do not
        rewrite": what could not be read is not the same as what is not there,
        and rewriting on the strength of a failed read could erase records
        nobody ever saw.
        """
        records: list[dict[str, Any]] = []
        try:
            with open(self.provenance_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        parsed: object = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(parsed, dict):
                        records.append(cast(dict[str, Any], parsed))
        except FileNotFoundError:
            return []
        except OSError:
            logger.exception(
                "Could not read dream provenance from {}; running without audit records",
                self.provenance_file,
            )
            return None
        return records

    def _current_memory_fact_keys(self) -> set[str] | None:
        """Sidecar keys of the fact lines currently in MEMORY.md, or None.

        Mirrors :meth:`_added_memory_lines`' definition of a fact: blank lines
        and Markdown headings are structural, were never recorded, and so never
        keep a record alive. A missing MEMORY.md has no facts at all (every
        record is orphaned); an unreadable one yields ``None`` so the caller
        skips the prune — a transient I/O error must never be able to wipe the
        audit trail.
        """
        try:
            content = self.memory_file.read_text(encoding="utf-8")
        except FileNotFoundError:
            return set()
        except OSError:
            logger.exception(
                "Could not read {} for provenance pruning; keeping every record",
                self.memory_file,
            )
            return None
        return {
            provenance_key(fact)
            for line in content.splitlines()
            if (fact := line.strip()) and not fact.startswith("#")
        }

    def find_provenance(self, line: str) -> dict[str, Any] | None:
        """The sidecar record for one MEMORY.md line, or None.

        The most recent record wins: a fact corrected by a later Dream run
        cites the run that last introduced the line as it now stands.
        """
        key = provenance_key(line)
        found: dict[str, Any] | None = None
        for record in self._read_provenance_records():
            if record.get("key") == key:
                found = record
        return found

    def record_dream_provenance(self, diff_body: str, batch: list[dict[str, Any]]) -> None:
        """Sync the provenance sidecar after a Dream run.

        Two things happen, under one store-wide lock so a concurrent Dream run
        (a manual /dream plus the cron job) can never interleave between the
        dedup read and the write (MIT-1591):

        * source records are appended for facts *diff_body* (the run's real
          working-tree diff) added to MEMORY.md, attributed to *batch* — the
          history entries the run consumed;
        * records whose key no longer matches any fact in the current
          MEMORY.md are pruned (facts the run deleted), so the file stops
          growing without bound. The prune runs even when this run added no
          facts at all — that is the common shape of a deletion-only run.

        Each record is one JSON line in memory/provenance.jsonl::

            {"key", "line", "session_key", "cursor_start", "cursor_end", "date"}

        *cursor_start* / *cursor_end* are the batch's history cursors; the
        ``memory_explain`` tool reads them as the 1-based message range of the
        cited conversation, which is the numbering the citation shows a
        human. Never raises into the Dream run: provenance is an audit
        enhancement, not a load-bearing step. A prune rewrite that fails is
        logged and leaves the existing file untouched.
        """
        added = self._added_memory_lines(diff_body)
        new_records = self._dream_provenance_records(added, batch)
        try:
            with self._provenance_lock:
                self._sync_provenance_locked(new_records)
        except OSError:
            logger.exception("Could not write dream provenance to {}", self.provenance_file)

    def _dream_provenance_records(
        self,
        added: list[str],
        batch: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Candidate records for *added* fact lines, attributed to *batch*.

        Attribution is deliberately restricted to the single-session batch:
        with several distinct session keys in one batch there is no honest
        answer to "which conversation produced this fact", and a guessed
        source is worse than none, so such runs are skipped at debug level
        (documented limitation).
        """
        if not added or not batch:
            return []
        session_keys = {
            entry.get("session_key")
            for entry in batch
            if entry.get("session_key")
        }
        if len(session_keys) != 1:
            logger.debug(
                "Dream provenance skipped: batch spans {} distinct session(s); "
                "fact sources are only recorded for single-session batches",
                len(session_keys),
            )
            return []
        session_key = next(iter(session_keys))
        cursors = [
            cursor
            for entry in batch
            if not isinstance(cursor := entry.get("cursor"), bool)
            and isinstance(cursor, int)
        ]
        if not cursors:
            logger.debug("Dream provenance skipped: batch carries no usable cursors")
            return []
        record_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return [
            {
                "key": provenance_key(fact),
                "line": fact,
                "session_key": session_key,
                "cursor_start": min(cursors),
                "cursor_end": max(cursors),
                "date": record_date,
            }
            for fact in added
        ]

    def _sync_provenance_locked(self, new_records: list[dict[str, Any]]) -> None:
        """Dedup-append *new_records* and prune orphaned records; the caller
        must hold ``_provenance_lock``. Raises OSError if a write fails."""
        records = self._read_provenance_records_checked()
        if records is None:
            # Unreadable sidecar: keep its bytes and only append, exactly as
            # before the prune existed. Rewriting from a read that failed is
            # how an audit trail disappears; appending through that failed
            # dedup read is the pinned degraded-but-safe behavior.
            if not new_records:
                return
            with open(self.provenance_file, "a", encoding="utf-8") as f:
                for record in new_records:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
            return

        live_keys = self._current_memory_fact_keys()
        kept = (
            records
            if live_keys is None
            else [record for record in records if record.get("key") in live_keys]
        )
        known = {record.get("key") for record in kept}
        additions: list[dict[str, Any]] = []
        for record in new_records:
            if record["key"] in known:
                continue
            known.add(record["key"])
            additions.append(record)
        if not additions and len(kept) == len(records):
            return
        self._write_provenance_records(kept + additions)

    def _write_provenance_records(self, records: list[dict[str, Any]]) -> None:
        """Overwrite provenance.jsonl with *records* (atomic write)."""
        tmp_path = self.provenance_file.with_suffix(self.provenance_file.suffix + ".tmp")
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                for record in records:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.provenance_file)

            # fsync the directory so the rename is durable.
            # On Windows, opening a directory with O_RDONLY raises
            # PermissionError — skip the dir sync there (NTFS
            # journals metadata synchronously).
            with suppress(PermissionError):
                fd = os.open(str(self.provenance_file.parent), os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    def build_dream_tools(self, skills_drafts: bool = True) -> ToolRegistry:
        """Build the restricted tool registry used by Dream runs.

        MIT-1850: ``skills_drafts`` (from ``tools.skills.drafts``) makes Dream's
        skill writes land in ``skills/_proposed/`` instead of going live.
        """
        from nanobot.agent.skills import BUILTIN_SKILLS_DIR
        from nanobot.agent.tools.apply_patch import ApplyPatchTool
        from nanobot.agent.tools.file_state import FileStates
        from nanobot.agent.tools.filesystem import EditFileTool, ReadFileTool, WriteFileTool
        from nanobot.agent.tools.registry import ToolRegistry

        tools = ToolRegistry()
        file_states = FileStates()
        workspace = self.workspace
        skills_dir = workspace / "skills"
        skills_dir.mkdir(parents=True, exist_ok=True)

        extra_read = [BUILTIN_SKILLS_DIR] if BUILTIN_SKILLS_DIR.exists() else None
        # Before Dream's first edit, put any tracked file that never entered
        # history (e.g. a pre-existing archive.md) into a baseline commit, so
        # /dream-restore can bring its original content back. Not a "dream:"
        # commit: /dream-restore must not undo the baseline itself.
        self._git.snapshot_uncommitted_paths("snapshot: pre-dream baseline")
        # Demoted facts land in memory/archive.md; create it empty so Dream's
        # first demotion is an edit of an existing file, not an unscoped create.
        if not self.archive_file.exists():
            self.archive_file.touch()
        editable_files = [self.memory_file, self.soul_file, self.user_file, self.archive_file]

        tools.register(ReadFileTool(
            workspace=workspace,
            allowed_dir=workspace,
            extra_read_allowed_dirs=extra_read,
            file_states=file_states,
            # Dream's input is the batch in its prompt, bounded per entry. The
            # raw log is not: megabytes of every past entry, about 128,000
            # characters per read. A run that walks it overflows the context
            # window in seven or eight reads and fails, and the same batch is
            # retried on every later run.
            read_denied_files={self.history_file: _DREAM_HISTORY_READ_DENIAL},
        ))
        tools.register(EditFileTool(
            workspace=workspace,
            allowed_dir=skills_dir,
            extra_write_allowed_files=editable_files,
            file_states=file_states,
            skills_drafts=skills_drafts,
        ))
        tools.register(ApplyPatchTool(
            workspace=workspace,
            allowed_dir=skills_dir,
            extra_write_allowed_files=editable_files,
            file_states=file_states,
            skills_drafts=skills_drafts,
        ))
        tools.register(WriteFileTool(
            workspace=workspace,
            allowed_dir=skills_dir,
            extra_write_allowed_files=editable_files,
            file_states=file_states,
            skills_drafts=skills_drafts,
        ))
        return tools

    @staticmethod
    def dream_run_completed(
        resp: object | None,
    ) -> bool:
        """Return True when the Dream agent reached a normal terminal response."""
        metadata = getattr(resp, "metadata", None)
        if not isinstance(metadata, dict):
            return False
        return cast(dict[str, Any], metadata).get("_stop_reason") == "completed"

    @staticmethod
    def dream_incompletion_reason(
        resp: object | None,
    ) -> str:
        """Human-readable explanation of why a Dream run cannot advance."""
        metadata = getattr(resp, "metadata", None)
        if isinstance(metadata, dict):
            stop_reason = cast(dict[str, Any], metadata).get("_stop_reason", "unknown")
        else:
            stop_reason = "missing response metadata"
        return f"stop_reason: {stop_reason}"

    # -- message formatting utility ------------------------------------------

    @staticmethod
    def _format_messages(messages: list[dict[str, Any]]) -> str:
        lines: list[str] = []
        for message in messages:
            content = content_with_media_breadcrumbs(
                message.get("role"),
                message.get("content", ""),
                message.get("media"),
            )
            if not content:
                continue
            tools_used = message.get("tools_used")
            tools = (
                f" [tools: {', '.join(cast(list[str], tools_used))}]"
                if tools_used
                else ""
            )
            raw_timestamp = message.get("timestamp")
            timestamp = str(raw_timestamp) if raw_timestamp is not None else "?"
            role = str(message.get("role") or "unknown")
            lines.append(f"[{timestamp[:16]}] {role.upper()}{tools}: {content}")
        return "\n".join(lines)

    def raw_archive(
        self,
        messages: list[dict[str, Any]],
        *,
        max_chars: int | None = None,
        session_key: str | None = None,
    ) -> str:
        """Persist raw messages in bounded chunks and return a checkpoint."""
        limit = max_chars if max_chars is not None else _RAW_ARCHIVE_MAX_CHARS
        chunk_size = min(max(1, limit), _HISTORY_ENTRY_HARD_CAP - 1_000)
        # Clean the complete text first: a thinking block may span chunk boundaries.
        formatted = strip_think(self._format_messages(public_history_messages(messages)))
        chunks = [
            formatted[start:start + chunk_size]
            for start in range(0, len(formatted), chunk_size)
        ] or [""]
        for part, chunk in enumerate(chunks, start=1):
            suffix = f" (part {part}/{len(chunks)})" if len(chunks) > 1 else ""
            # The whole text is sanitized and each record fits the hard cap.
            # Normalizing again would trim meaningful whitespace at chunk edges.
            self._append_history_record(
                f"[RAW] {len(messages)} messages{suffix}\n{chunk}",
                session_key=session_key,
            )
        logger.warning(
            "Memory consolidation degraded: raw-archived {} messages in {} entries",
            len(messages),
            len(chunks),
        )
        checkpoint = self._normalize_history_entry(
            f"[RAW] {len(messages)} messages\n{formatted}",
            max_chars=limit,
        )
        return checkpoint

    def _build_raw_checkpoint(
        self,
        messages: list[dict[str, Any]],
        *,
        max_chars: int | None = None,
    ) -> str:
        """Build the same bounded checkpoint as :meth:`raw_archive` without writing it."""
        limit = max_chars if max_chars is not None else _RAW_ARCHIVE_MAX_CHARS
        checkpoint = (
            f"[RAW] {len(messages)} messages\n"
            f"{self._format_messages(public_history_messages(messages))}"
        )
        return self._normalize_history_entry(checkpoint, max_chars=limit)

    # ------------------------------------------------------------------
    # Dream helpers
    # ------------------------------------------------------------------

    @staticmethod
    def dream_session_key() -> str:
        """Return a unique session key for a Dream run, e.g. ``dream:20260528-100000``."""
        return f"dream:{datetime.now():%Y%m%d-%H%M%S}"

    @staticmethod
    def build_dream_commit_message(
        prefix: str,
        diff_body: str,
        *,
        core_tokens: int | None = None,
        core_budget: int | None = None,
    ) -> str:
        """Build a Dream commit message grounded in the real working-tree diff.

        *diff_body* is a structured, machine-derived summary of the actual file
        changes (see :meth:`dream_content_diff` /
        :meth:`GitStore.summarize_working_tree`). The LLM narrative is
        deliberately excluded so the audit record (``/dream-log``) reflects the
        filesystem's truth, not the model's self-report.

        When *core_tokens* and *core_budget* are given, ``core: n/budget
        tokens`` is appended to the body so every Dream commit records where
        the memory core stood against its budget (MIT-1871).

        An empty *diff_body* yields the bare *prefix*, which ``auto_commit``
        turns into a no-op when there is nothing to stage.
        """
        diff_body = (diff_body or "").strip()
        if not diff_body:
            return prefix
        message = f"{prefix}\n\n{diff_body}"
        if core_tokens is not None and core_budget is not None:
            message += f"\n\ncore: {core_tokens}/{core_budget} tokens"
        return message

    @staticmethod
    def prune_dream_sessions(sessions: SessionManager, *, keep: int = 10) -> None:
        """Remove the oldest Dream session files, keeping only the N most recent.

        Only current base64url-encoded Dream session keys are considered.
        Non-dream session files are never touched.
        """
        with sessions.locked_session_files() as sessions_dir:
            dream_files: list[tuple[Path, str]] = []
            for path in sessions_dir.glob("*.jsonl"):
                decoded_key = SessionManager.decode_storage_key(path.stem)
                if decoded_key is not None and decoded_key.startswith("dream:"):
                    dream_files.append((path, decoded_key))
            dream_files.sort(key=lambda item: item[0].stat().st_mtime)

            for path, key in dream_files[: max(0, len(dream_files) - keep)]:
                if sessions.delete_session(key):
                    logger.debug("Pruned old dream session: {}", path.stem)
                else:
                    logger.warning("Failed to prune dream session {}", path)


# ---------------------------------------------------------------------------
# Memory ingestion and context-pressure coordination
# ---------------------------------------------------------------------------

# Raw fallbacks use a tighter cap. Completed model summaries may scale with the
# configured generation budget, while append_history() still enforces the
# emergency hard cap against pathological provider output.
_RAW_ARCHIVE_MAX_CHARS = 16_000   # fallback dump (LLM failed)
_HISTORY_ENTRY_HARD_CAP = 64_000  # emergency cap in append_history
_ARCHIVE_TOOL_RESULT = (
    "Session archival does not execute tools. Use only the supplied conversation and "
    "return the requested compact checkpoint now; do not call another tool."
)


class MemoryArchiver:
    """Write durable transcript batches to the Memory ingestion journal.

    The archiver deliberately has no SessionManager dependency: it may read a
    captured transcript batch and append to history.jsonl, but it cannot mutate
    provider continuation state or advance a session watermark.
    """

    def __init__(
        self,
        store: MemoryStore,
        build_messages: Callable[..., list[dict[str, Any]]],
        get_tool_definitions: Callable[[], list[dict[str, Any]]],
        resolve_prompt_context: Callable[[Session], tuple[str | None, Path | None]] | None = None,
    ) -> None:
        self.store = store
        self._build_messages = build_messages
        self._get_tool_definitions = get_tool_definitions
        self._resolve_prompt_context = resolve_prompt_context

    def _raw_checkpoint(
        self,
        messages: list[dict[str, Any]],
        *,
        session_key: str,
        previous_summary: str | None,
        max_tokens: int,
    ) -> str:
        """Persist the failed chunk and return a bounded replacement checkpoint."""
        raw = self.store.raw_archive(messages, session_key=session_key)
        return self._combine_raw_checkpoint(
            raw,
            previous_summary=previous_summary,
            max_tokens=max_tokens,
        )

    @staticmethod
    def _combine_raw_checkpoint(
        raw: str,
        *,
        previous_summary: str | None,
        max_tokens: int,
    ) -> str:
        """Return a bounded checkpoint that preserves prior and newly archived context."""
        token_limit = max(1, max_tokens)
        if not previous_summary:
            return truncate_text_to_tokens(raw, token_limit)

        combined = (
            "[Previous archived context]\n"
            f"{previous_summary}\n\n"
            "[Newly archived raw context]\n"
            f"{raw}"
        )
        bounded = truncate_text_to_tokens(combined, token_limit)
        if bounded == combined:
            return combined

        # Keep evidence from both sides when their full concatenation cannot fit.
        section_limit = max(1, (token_limit - 32) // 2)
        return truncate_text_to_tokens(
            "[Previous archived context]\n"
            f"{truncate_text_to_tokens(previous_summary, section_limit)}\n\n"
            "[Newly archived raw context]\n"
            f"{truncate_text_to_tokens(raw, section_limit)}",
            token_limit,
        )

    async def archive(
        self,
        source_messages: list[dict[str, Any]],
        *,
        runtime: LLMRuntime,
        session_key: str,
        history: list[dict[str, Any]],
        request_tools: list[dict[str, Any]],
        previous_summary: str | None = None,
        input_token_budget: int | None = None,
        fallback_max_tokens: int | None = None,
        provider_state: ProviderConversationState | None = None,
        defer_on_transient: bool = False,
    ) -> str | None:
        """Append the archive prompt to H and persist its summary.

        With ``defer_on_transient`` a retryable provider error (for example an
        admission ``capacity_unavailable``) returns ``None`` without writing a
        raw checkpoint, so the caller can leave the session for a later retry.
        """
        if not source_messages:
            return None

        def raw_fallback() -> str:
            return self._raw_checkpoint(
                source_messages,
                session_key=session_key,
                previous_summary=previous_summary,
                max_tokens=(
                    fallback_max_tokens
                    if fallback_max_tokens is not None
                    else runtime.generation.max_tokens
                ),
            )

        prompt = render_template(
            "agent/consolidator_archive.md",
            strip=True,
            archive_count=len(source_messages),
        )
        prompt_message = {"role": "user", "content": prompt}
        provider_context = None
        state_controller: ProviderConversationStateController | None = None
        state_messages: list[dict[str, Any]] = []
        call_tools = request_tools
        if provider_state is not None:
            instruction_messages: list[dict[str, Any]] = []
            for message in history:
                if message.get("role") not in {"system", "developer"}:
                    break
                instruction_messages.append(dict(message))
            request_messages = [*instruction_messages, prompt_message]
            state_controller = ProviderConversationStateController(
                provider=runtime.provider,
                model=runtime.model,
                messages=state_messages,
                state=provider_state,
                session_id=session_key,
            )
            state_messages.append(dict(prompt_message))
            provider_context = state_controller.prepare_request(
                state_messages,
                context_window_tokens=runtime.context_window_tokens,
            )
            if provider_context is None or provider_context.conversation_state is None:
                return raw_fallback()
            call_tools = []
        else:
            request_messages = [
                *[dict(message) for message in history],
                prompt_message,
            ]
        if input_token_budget is not None and provider_context is None:
            estimated, source = estimate_prompt_tokens_chain(
                runtime.provider,
                runtime.model,
                request_messages,
                call_tools,
            )
            if input_token_budget <= 0 or estimated > input_token_budget:
                logger.debug(
                    "Memory archive input does not fit for {}: {}/{} via {}; raw-dumping",
                    session_key,
                    estimated,
                    input_token_budget,
                    source,
                )
                return raw_fallback()

        response: LLMResponse | None = None
        for attempt in range(2):
            try:
                with llm_usage_source("dream"):
                    response = await runtime.provider.chat_stream_with_retry(
                        model=runtime.model,
                        messages=request_messages,
                        tools=call_tools,
                        temperature=runtime.generation.temperature,
                        max_tokens=runtime.generation.max_tokens,
                        reasoning_effort=runtime.generation.reasoning_effort,
                        provider_context=provider_context,
                    )
            except Exception:
                phase = "provider call" if attempt == 0 else "tool-call recovery"
                logger.warning(
                    "Memory archive {} failed, raw-dumping to history",
                    phase,
                )
                return raw_fallback()
            if response.should_execute_tools is not True or attempt == 1:
                break

            logger.info(
                "Memory archive provider returned {} tool call(s); requesting checkpoint",
                len(response.tool_calls),
            )
            assistant_message = build_assistant_message(
                response.content,
                tool_calls=[call.to_openai_tool_call() for call in response.tool_calls],
                reasoning_content=response.reasoning_content,
                thinking_blocks=response.thinking_blocks,
            )
            tool_messages = [
                {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "name": call.name,
                    "content": _ARCHIVE_TOOL_RESULT,
                }
                for call in response.tool_calls
            ]
            request_messages = [
                *request_messages,
                assistant_message,
                *tool_messages,
            ]
            if state_controller is not None:
                state_controller.observe_response(
                    response,
                    state_messages,
                )
                state_messages.extend([
                    state_controller.project_response_message(
                        dict(assistant_message),
                        response,
                    ),
                    *[dict(message) for message in tool_messages],
                ])
                provider_context = state_controller.prepare_request(
                    state_messages,
                    context_window_tokens=runtime.context_window_tokens,
                )
                if provider_context is None or provider_context.conversation_state is None:
                    return raw_fallback()
        assert response is not None
        if (
            defer_on_transient
            and response.finish_reason == "error"
            and LLMProvider.is_transient_response(response)
        ):
            logger.warning(
                "Memory archive for {} hit a retryable provider error; leaving it for a later retry",
                session_key,
            )
            return None
        if response.finish_reason in {"error", "length"}:
            logger.warning(
                "Memory archive provider did not complete ({}), raw-dumping to history",
                response.finish_reason,
            )
            return raw_fallback()
        if response.has_tool_calls is True:
            logger.warning("Memory archive provider returned tool calls, raw-dumping to history")
            return raw_fallback()
        summary = response.content
        if not summary or not summary.strip():
            logger.warning("Memory archive provider returned no summary, raw-dumping to history")
            return raw_fallback()
        summary = self.store._normalize_history_entry(summary)
        if not summary:
            logger.warning("Memory archive provider summary was not safe to replay, raw-dumping")
            return raw_fallback()
        if summary != "(nothing)":
            self.store.append_history(summary, session_key=session_key)
        return summary

    async def archive_session(
        self,
        session: Session,
        *,
        archive_end: int,
        runtime: LLMRuntime,
        input_token_budget: int,
        defer_on_transient: bool = False,
    ) -> str | None:
        """Archive a captured session prefix without mutating the session."""
        messages = [
            message for message in session.messages[session.last_archived:archive_end]
            if not message.get("_command") and not is_summary_checkpoint(message)
        ]
        if not messages:
            return None
        session_summary = session_summary_from_metadata(
            session.metadata,
            fallback_last_active=session.updated_at,
        )
        previous_summary = session_summary["text"] if session_summary else None

        if input_token_budget <= 0:
            logger.debug(
                "Memory archive has no safe input budget for {}; raw-dumping",
                session.key,
            )
            return self._raw_checkpoint(
                messages,
                session_key=session.key,
                previous_summary=previous_summary,
                max_tokens=runtime.generation.max_tokens,
            )
        prefix = Session(
            key=session.key,
            messages=list(session.messages[:archive_end]),
            last_consolidated=session.last_archived,
        )
        history = prefix.get_history(max_tokens=input_token_budget)
        archive_history = Session(
            key=session.key,
            messages=messages,
        ).get_history()
        if not archive_history or history[-len(archive_history):] != archive_history:
            logger.debug(
                "Memory archive cannot replay the full chunk for {}; raw-dumping",
                session.key,
            )
            return self._raw_checkpoint(
                messages,
                session_key=session.key,
                previous_summary=previous_summary,
                max_tokens=runtime.generation.max_tokens,
            )
        channel = session.key.split(":", 1)[0] if ":" in session.key else None
        workspace: Path | None = None
        if self._resolve_prompt_context is not None:
            channel, workspace = self._resolve_prompt_context(session)
        history_messages = self._build_messages(
            history=history,
            current_message=None,
            channel=channel,
            session_summary=session_summary,
            workspace=workspace,
        )
        tools = self._get_tool_definitions()
        return await self.archive(
            messages,
            runtime=runtime,
            session_key=session.key,
            history=history_messages,
            request_tools=tools,
            previous_summary=previous_summary,
            input_token_budget=input_token_budget,
            defer_on_transient=defer_on_transient,
        )


class Consolidator:
    """Coordinate session Memory checkpoints through ``MemoryArchiver``."""

    _SAFETY_BUFFER = 1024  # extra headroom for tokenizer estimation drift

    def __init__(
        self,
        store: MemoryStore,
        sessions: SessionManager,
        build_messages: Callable[..., list[dict[str, Any]]],
        get_tool_definitions: Callable[[], list[dict[str, Any]]],
        resolve_prompt_context: Callable[[Session], tuple[str | None, Path | None]] | None = None,
    ):
        self.store = store
        self.sessions = sessions
        self._build_messages = build_messages
        self._get_tool_definitions = get_tool_definitions
        self.archiver = MemoryArchiver(
            store=store,
            build_messages=build_messages,
            get_tool_definitions=get_tool_definitions,
            resolve_prompt_context=resolve_prompt_context,
        )
        self._locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )

    def get_lock(self, session_key: str) -> asyncio.Lock:
        """Return the shared consolidation lock for one session."""
        return self._locks.setdefault(session_key, asyncio.Lock())

    async def summarize_transcript(
        self,
        accepted_messages: list[dict[str, Any]],
        previous_summary: str | None,
        *,
        runtime: LLMRuntime,
        session_key: str,
        tools: list[dict[str, Any]],
        provider_state: ProviderConversationState | None = None,
    ) -> str | None:
        """Summarize the exact transcript prefix already accepted by the model."""
        source_messages = [
            dict(message)
            for message in accepted_messages
            if message.get("role") != "system"
        ]
        if not source_messages:
            return None

        max_output_tokens = max(0, runtime.generation.max_tokens)
        input_token_budget = runtime.context_window_tokens - max_output_tokens
        checkpoint_tokens = min(
            max_output_tokens,
            max(1, (input_token_budget - self._SAFETY_BUFFER) // 2),
        )

        summary = await self.archiver.archive(
            source_messages,
            runtime=runtime,
            session_key=session_key,
            history=accepted_messages,
            request_tools=tools,
            previous_summary=previous_summary,
            input_token_budget=input_token_budget,
            fallback_max_tokens=max(1, checkpoint_tokens),
            provider_state=provider_state,
        )
        if summary is None:
            return None
        return truncate_text_to_tokens(summary, max(1, max_output_tokens))

    async def summarize_provider_compaction(
        self,
        state: ProviderConversationState,
        fallback_messages: list[dict[str, Any]],
        previous_summary: str | None,
        *,
        runtime: LLMRuntime,
        session_key: str,
        tools: list[dict[str, Any]],
    ) -> str | None:
        """Prompt a native compacted state without replaying its raw history."""
        return await self.summarize_transcript(
            fallback_messages,
            previous_summary,
            runtime=runtime,
            session_key=session_key,
            tools=tools,
            provider_state=state,
        )

    @staticmethod
    def _full_replay_history(
        session: Session,
    ) -> list[dict[str, Any]]:
        """Return all messages that can reach the next model prompt."""
        if not session.messages:
            return []
        return session.get_history()

    def estimate_session_prompt_tokens(
        self,
        session: Session,
        *,
        runtime: LLMRuntime,
    ) -> tuple[int, str]:
        """Estimate prompt size from the full replayable session history."""
        history = self._full_replay_history(session)
        channel = session.key.split(":", 1)[0] if ":" in session.key else None
        summary = session_summary_from_metadata(
            session.metadata,
            fallback_last_active=session.updated_at,
        )
        probe_messages = self._build_messages(
            history=history,
            current_message="[token-probe]",
            channel=channel,
            session_summary=summary,
        )
        return estimate_prompt_tokens_chain(
            runtime.provider,
            runtime.model,
            probe_messages,
            self._get_tool_definitions(),
        )

    def _input_token_budget(self, runtime: LLMRuntime) -> int:
        """Available input token budget for consolidation LLM."""
        return (
            runtime.context_window_tokens
            - runtime.generation.max_tokens
            - self._SAFETY_BUFFER
        )

    async def archive_session(
        self,
        session: Session,
        *,
        archive_end: int,
        runtime: LLMRuntime,
        defer_on_transient: bool = False,
    ) -> str | None:
        """Archive one captured session range through the shared Memory path."""
        return await self.archiver.archive_session(
            session,
            archive_end=archive_end,
            runtime=runtime,
            input_token_budget=self._input_token_budget(runtime),
            defer_on_transient=defer_on_transient,
        )

    async def compact_idle_session(
        self,
        session_key: str,
        *,
        runtime: LLMRuntime,
        max_suffix: int = 0,
        events: EventSink = NO_EVENTS,
        defer_on_transient: bool = False,
        hold: Callable[[Session], bool] | None = None,
    ) -> str | None:
        """Replace archived history with a summary checkpoint.

        ``max_suffix`` is accepted for SDK compatibility and no longer retains
        archived messages. All compaction triggers share checkpoint replay.
        ``defer_on_transient`` (the idle sweep) leaves the session untouched on
        a retryable provider error instead of raw-archiving it.
        ``hold`` (the idle sweep, MIT-2403) is asked about the reloaded
        session inside the lock, before the range is captured; ``True``
        leaves the session untouched (returns ``""``). The user's ``/compact``
        and SDK callers pass none.
        """
        lock = self.get_lock(session_key)
        async with lock:
            self.sessions.invalidate(session_key)
            session = self.sessions.get_or_create(session_key)
            if hold is not None and hold(session):
                return ""

            archive_start = session.last_archived
            messages_to_archive = list(session.messages[archive_start:])
            has_new_messages = any(
                not message.get("_command") and not is_summary_checkpoint(message)
                for message in messages_to_archive
            )
            if not has_new_messages:
                return ""

            compaction_id = uuid4().hex
            await events.emit(
                ContextCompactionEvent(compaction_id=compaction_id, phase="started"),
            )
            last_active = session.updated_at
            archive_end = archive_start + len(messages_to_archive)
            try:
                summary = await self.archive_session(
                    session, archive_end=archive_end, runtime=runtime,
                    defer_on_transient=defer_on_transient,
                )
                if summary:
                    # Concurrent appends remain after the captured boundary.
                    session.commit_summary_checkpoint(
                        summary, insert_at=archive_end, last_active=last_active,
                    )
                    # Resume from the summary and retained transcript, not the old provider history.
                    session.provider_state = None
                    self.sessions.save(session)
            except (Exception, asyncio.CancelledError) as exc:
                await events.emit(
                    ContextCompactionEvent(
                        compaction_id=compaction_id,
                        phase="cancelled" if isinstance(exc, asyncio.CancelledError) else "failed",
                    ),
                )
                raise
            if not summary:
                await events.emit(
                    ContextCompactionEvent(compaction_id=compaction_id, phase="failed"),
                )
                return None

            await events.emit(
                ContextCompactionEvent(
                    compaction_id=compaction_id,
                    phase="succeeded",
                ),
            )

            logger.info(
                "Idle-session compact for {}: archived={}, visible={}, retained={}, summary={}",
                session_key,
                len(messages_to_archive),
                len(session.get_history()),
                len(session.messages),
                bool(summary),
            )

            return summary
