"""Auto compact: proactive compression of idle sessions to reduce token cost and latency."""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable, Coroutine

from loguru import logger

from nanobot.events import NO_EVENTS, EventSink
from nanobot.providers.request_context import reset_scheduling_class, set_scheduling_class
from nanobot.session.ask_ledger import (
    ask_ledger_for_read,
    compute_ask_facts,
    holds_idle_compaction,
    stored_ask_ledger,
)
from nanobot.session.manager import Session, SessionManager
from nanobot.session.summary import (
    SessionSummary,
    is_summary_checkpoint,
    session_summary_from_metadata,
)

if TYPE_CHECKING:
    from nanobot.agent.memory import Consolidator
    from nanobot.utils.llm_runtime import LLMRuntime

SessionEventFactory = Callable[[str], EventSink]


class AutoCompact:
    _INTERNAL_SESSION_PREFIXES = ("dream:",)

    def __init__(self, sessions: SessionManager, consolidator: Consolidator,
                 session_ttl_minutes: int = 0,
                 bind_events: SessionEventFactory | None = None):
        self.sessions = sessions
        self.consolidator = consolidator
        self._ttl = session_ttl_minutes
        self._archiving: set[str] = set()
        self._summaries: dict[str, SessionSummary] = {}
        self._bind_events = bind_events
        # MIT-1439: one idle archive in flight per runtime.
        self._archive_slot = asyncio.Semaphore(1)

    def _is_expired(self, ts: datetime | str | None,
                    now: datetime | None = None) -> bool:
        if self._ttl <= 0 or not ts:
            return False
        try:
            if isinstance(ts, str):
                ts = datetime.fromisoformat(ts)
            current = now or datetime.now()
            if getattr(ts, "tzinfo", None) is not None or current.tzinfo is not None:
                idle_seconds = current.timestamp() - ts.timestamp()
            else:
                idle_seconds = (current - ts).total_seconds()
        except (OSError, OverflowError, TypeError, ValueError):
            # list_sessions() forwards raw persisted metadata; an unusable value
            # must not escape the idle scan and stop the agent loop.
            return False
        return idle_seconds >= self._ttl * 60

    def _has_unarchived_messages(self, key: str) -> bool:
        session = self.sessions.get_or_create(key)
        return any(
            not message.get("_command") and not is_summary_checkpoint(message)
            for message in session.messages[session.last_archived:]
        )

    def _question_waiting(self, key: str, metadata_payload: object = None) -> bool:
        """Whether *key* has an open ``ask_user`` question still inside its window.

        MIT-2403: compacting such a chat would move the question out of the
        replay window, and a reply would then start a new turn instead of
        answering it. Reads the stored ask ledger (the cached session's, or the
        record's first line), never the transcript; only a record written
        before the ledger existed is computed from its transcript.
        """
        payload = metadata_payload if isinstance(metadata_payload, dict) else None
        try:
            ledger = stored_ask_ledger(self.sessions.current_ask_ledger(key, payload))
        except Exception:
            # The idle scan must not stop the loop; compaction stays as it was.
            logger.exception("Auto-compact: could not read the ask ledger of {}", key)
            return False
        if ledger is None:
            # A record written before the ledger existed. Without an
            # unarchived tail there is nothing to archive and nothing to
            # protect: the scan skips it anyway, so derive nothing (such a
            # chat may never be saved again to store its ledger).
            if not self._has_unarchived_messages(key):
                return False
            ledger = ask_ledger_for_read(None, lambda: self.sessions.get_or_create(key))
        return holds_idle_compaction(ledger)

    @staticmethod
    def _holds_reloaded_session(session: Session) -> bool:
        """The hold, from a freshly reloaded transcript (inside the consolidation lock)."""
        try:
            return holds_idle_compaction(compute_ask_facts(session))
        except Exception:
            logger.exception("Auto-compact: could not compute the ask ledger of {}", session.key)
            return False

    @classmethod
    def _is_internal_session(cls, key: str) -> bool:
        return key.startswith(cls._INTERNAL_SESSION_PREFIXES)

    def check_expired(
        self,
        schedule_background: Callable[[Coroutine[Any, Any, None]], None],
        resolve_runtime: Callable[[Session], LLMRuntime],
        active_session_keys: Collection[str] = (),
    ) -> None:
        """Schedule archival for idle sessions, skipping those with in-flight agent tasks."""
        now = datetime.now()
        for info in self.sessions.list_sessions():
            key = info.get("key", "")
            if not key or self._is_internal_session(key) or key in self._archiving:
                continue
            if key in active_session_keys:
                continue
            updated_at = info.get("updated_at")
            if not self._is_expired(updated_at, now):
                continue
            # MIT-2403: a question the user can still answer keeps the chat
            # as it is until it is answered or its own answer window ends.
            # Checked before the transcript is touched; again in _archive.
            if self._question_waiting(key):
                continue
            if self._has_unarchived_messages(key):
                session = self.sessions.get_or_create(key)
                # Ziggy-local (MIT-1010): never rewrite a shared room's history.
                # Compaction replaces turns with a summary, and every guest who
                # can read the room would see their own messages disappear.
                # Checked here (after the cheap filters) and again in _archive,
                # because a room can be created between the two.
                if session.metadata.get("shared_room") is True:
                    continue
                try:
                    runtime = resolve_runtime(session)
                except (KeyError, ValueError):
                    # Invalid session selections remain recoverable through /model.
                    continue
                self._archiving.add(key)
                schedule_background(
                    self._archive_if_still_idle(
                        key, runtime=runtime, active_session_keys=active_session_keys,
                    )
                )

    async def _archive_if_still_idle(
        self,
        key: str,
        *,
        runtime: LLMRuntime,
        active_session_keys: Collection[str],
    ) -> None:
        """Queue one idle archive behind the others; skip it if the chat woke up.

        MIT-1439: after a restart every idle session is due at once, so the
        archives run one at a time as background load. The queue can be long,
        so the session is re-checked once it reaches the front.
        ``active_session_keys`` is the loop's live view of in-flight turns.
        """
        async with self._archive_slot:
            session = self.sessions.get_or_create(key)
            if key in active_session_keys or not self._is_expired(session.updated_at):
                self._archiving.discard(key)
                return
            scheduling_token = set_scheduling_class("background")
            try:
                await self._archive(key, runtime=runtime)
            finally:
                reset_scheduling_class(scheduling_token)

    async def _archive(self, key: str, *, runtime: LLMRuntime) -> None:
        if self._is_internal_session(key):
            self._archiving.discard(key)
            return
        # Re-check under the archive path: a room can be created between the
        # scan above and this coroutine running.
        payload = self.sessions.read_session_metadata(key)
        metadata = payload.get("metadata") if isinstance(payload, dict) else None
        if isinstance(metadata, dict) and metadata.get("shared_room") is True:
            self._archiving.discard(key)
            return
        # MIT-2403: and a question can be asked between the scan and this
        # point by a write that does not move the idle clock (turn rows are
        # appended without touching ``updated_at``). This is an early exit;
        # the deciding check is ``hold`` below, inside the consolidation lock
        # after the reload, because the lock can be busy for a while.
        if self._question_waiting(key, payload):
            self._archiving.discard(key)
            return
        try:
            summary = await self.consolidator.compact_idle_session(
                key,
                runtime=runtime,
                events=self._bind_events(key) if self._bind_events else NO_EVENTS,
                defer_on_transient=True,
                hold=self._holds_reloaded_session,
            )
            if summary:
                session = self.sessions.get_or_create(key)
                stored = session_summary_from_metadata(
                    session.metadata,
                    fallback_last_active=session.updated_at,
                )
                if stored is not None:
                    self._summaries[key] = stored
        except Exception:
            logger.exception("Auto-compact: failed for {}", key)
        finally:
            self._archiving.discard(key)

    def prepare_session(self, session: Session, key: str) -> tuple[Session, SessionSummary | None]:
        if self._is_internal_session(key):
            self._archiving.discard(key)
            self._summaries.pop(key, None)
            return session, None
        if key in self._archiving or self._is_expired(session.updated_at):
            logger.info("Auto-compact: reloading session {} (archiving={})", key, key in self._archiving)
            session = self.sessions.get_or_create(key)
        # Hot path: summary from in-memory dict (process hasn't restarted).
        entry = self._summaries.pop(key, None)
        if entry:
            return session, entry
        # Cold path: summary persisted in session metadata (process restarted).
        # Persisted metadata may outlive schema changes; a malformed summary must
        # not abort turn preparation.
        return session, session_summary_from_metadata(
            session.metadata,
            fallback_last_active=session.updated_at,
        )
