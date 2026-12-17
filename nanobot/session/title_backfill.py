"""Backfill WebUI chat titles for existing untitled sessions (MIT-2256).

The after-turn path (``maybe_generate_webui_title_after_turn``) only titles a
chat when the user sends the next message, so chats abandoned before their
following turn stay untitled forever. This backfill walks the sidebar session
list newest first and runs the same title generation for chats that are
titleable but still carry no title.

It runs *inside the gateway process*, on the gateway's own ``SessionManager``:
title generation awaits the model for seconds and the manager's cache-same
object guard (``maybe_generate_webui_title``) only protects one process, so a
second process writing session files would lose live turns' messages and
renames. The gateway hands in ``resolve_runtime`` (``AgentLoop.runtime_for_session``)
so every chat is titled with the preset that chat actually runs on.

Calls run sequentially with a sleep between them, and each is marked
``background`` scheduling so a bulk run queues behind live chat rather than
taking the model gateway's interactive slots. Only counts are reported; titles
and message text are owner data and stay out of the output.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from loguru import logger

from nanobot.session.webui_turns import (
    TITLE_GENERATION_MAX_ATTEMPTS,
    WEBUI_TITLE_ATTEMPTS_METADATA_KEY,
    WEBUI_TITLE_METADATA_KEY,
    maybe_generate_webui_title,
)
from nanobot.webui.session_identity import is_webui_session_key
from nanobot.webui.session_list_index import list_webui_sessions

if TYPE_CHECKING:
    from nanobot.session.manager import Session, SessionManager
    from nanobot.utils.llm_runtime import LLMRuntime


@dataclass
class TitleBackfillResult:
    """Outcome counters for one title backfill run over a session store."""

    scanned: int = 0
    candidates: int = 0
    titled: int = 0
    rejected: int = 0
    failed: int = 0
    skipped: int = 0
    attempted: int = 0


def _title_attempts_from(metadata: object) -> int:
    """Stored title-generation attempt count for one session's metadata."""
    if not isinstance(metadata, dict):
        return 0
    attempts = cast(dict[str, Any], metadata).get(WEBUI_TITLE_ATTEMPTS_METADATA_KEY)
    if not isinstance(attempts, int) or isinstance(attempts, bool):
        return 0
    return attempts


def _title_backfill_candidate(metadata: object) -> bool:
    """Whether a titleable session still needs a generated title.

    The caller has already checked ``_titleable`` for the session key. A
    session is a candidate when it has no usable title yet and the user has
    not claimed the title: user-defined or user-edited names are never
    replaced. ``_titleable`` excludes shared-room sessions already.
    """
    if not isinstance(metadata, dict):
        return False
    data = cast(dict[str, Any], metadata)
    if data.get(WEBUI_TITLE_METADATA_KEY):
        return False
    if data.get("title_user_defined") is True:
        return False
    return data.get("title_user_edited") is not True


async def _generate_one(
    manager: SessionManager,
    session_key: str,
    resolve_runtime: Callable[[Session], LLMRuntime],
    should_commit: Callable[[], bool] | None,
) -> bool:
    """Run one title generation with the chat's own runtime, background class.

    The scheduling class is bound around the await only: a bulk run must queue
    behind live chat on the admission gateway, and a finished call must never
    leave the task (or a later foreground call in it) marked background.
    """
    from nanobot.providers.request_context import (
        reset_scheduling_class,
        set_scheduling_class,
    )

    session = manager.get_or_create(session_key)
    runtime = resolve_runtime(session)
    token = set_scheduling_class("background")
    try:
        return await maybe_generate_webui_title(
            sessions=manager,
            session_key=session_key,
            provider=runtime.provider,
            model=runtime.model,
            should_commit=should_commit,
        )
    finally:
        reset_scheduling_class(token)


def _read_sidebar_sets() -> tuple[set[str], set[str]]:
    """Archived keys and UI-named keys from the WebUI sidebar state file."""
    from nanobot.webui.sidebar_state import read_webui_sidebar_state

    sidebar_state = read_webui_sidebar_state()
    archived_keys = {
        key
        for key in sidebar_state.get("archived_keys", [])
        if isinstance(key, str)
    }
    title_overrides = {
        key
        for key in sidebar_state.get("title_overrides", {})
        if isinstance(key, str)
    }
    return archived_keys, title_overrides


def _has_title_input(manager: SessionManager, key: str) -> bool:
    """Whether the stored transcript has user text to title from.

    Reads a detached snapshot (no cache entry), so it can run off the event
    loop; the same input function the live path uses decides.
    """
    from nanobot.session.webui_turns import _title_inputs  # pyright: ignore[reportPrivateUsage]

    snapshot = manager.read_session_snapshot(key)
    if snapshot is None:
        return False
    user_text, _assistant_text = _title_inputs(snapshot)
    return bool(user_text)


async def backfill_titles(
    manager: SessionManager,
    resolve_runtime: Callable[[Session], LLMRuntime],
    *,
    limit: int,
    dry_run: bool,
    sleep_s: float,
    result: TitleBackfillResult | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> TitleBackfillResult:
    """Generate titles for untitled WebUI sessions, newest first.

    Enumeration goes through ``list_webui_sessions`` (the sidebar's own index)
    and generation goes through ``maybe_generate_webui_title`` — the same
    prompt, guard and commit path the live turn uses; neither is reimplemented
    here. Calls run sequentially with ``sleep_s`` between them. ``resolve_runtime``
    is called once per chat so a session pinned to a model preset is titled by
    that preset's provider and model, exactly as a live turn would.

    Skipped chats (sidebar-archived, UI-named, exhausted attempt budget, or
    with no titleable input) are excluded before ``limit`` is counted, so an
    exhausted chat can never sit in front of an older eligible one; only real
    provider failures count as ``failed``.

    The run shares the gateway's event loop with live chat, so every disk read
    (enumeration, metadata, transcript) runs in a worker thread, chats are
    filtered on metadata alone before any transcript is read, and the loop
    gets a turn between rows, skipped rows and dry runs included.

    ``result`` is updated in place as the run goes, so a caller can report
    live progress and keep partial counts if the run fails or is cancelled.
    Once ``should_stop`` returns True the run starts no further chat and a
    model answer still in flight commits nothing.
    """
    from nanobot.session.webui_turns import _titleable  # pyright: ignore[reportPrivateUsage]

    if result is None:
        result = TitleBackfillResult()

    def stopped() -> bool:
        return should_stop is not None and should_stop()

    def may_commit() -> bool:
        return not stopped()

    rows = await asyncio.to_thread(list_webui_sessions, manager)
    result.scanned = len(rows)
    archived_keys, title_overrides = await asyncio.to_thread(_read_sidebar_sets)
    pending_sleep = 0.0

    for row in rows:
        # Yield on every row, whatever happens to it below.
        await asyncio.sleep(0)
        if result.candidates >= limit or stopped():
            break
        key = row.get("key")
        if not isinstance(key, str) or not is_webui_session_key(key):
            continue
        meta = _metadata_of(await asyncio.to_thread(manager.read_session_metadata, key))
        if meta is None:
            continue
        if not _titleable(key, meta) or not _title_backfill_candidate(meta):
            continue
        if key in archived_keys or key in title_overrides:
            # The sidebar hides archived chats and overrides name the chat
            # itself; skipping them costs no limit slot (review point 5).
            result.skipped += 1
            continue
        if _title_attempts_from(meta) >= TITLE_GENERATION_MAX_ATTEMPTS:
            # Already exhausted: a live call would make no model call and burn
            # a limit slot on every run, so older chats behind it would never
            # be reached (review point 4).
            result.skipped += 1
            continue
        if not await asyncio.to_thread(_has_title_input, manager, key):
            # The same input function the live path uses finds nothing to
            # prompt with: not a failure, just nothing to do (review point 4).
            result.skipped += 1
            continue
        result.candidates += 1
        if dry_run:
            continue

        await asyncio.sleep(pending_sleep)
        pending_sleep = sleep_s
        if stopped():
            break
        result.attempted += 1
        attempts_before = _title_attempts_from(meta)
        try:
            generated = await _generate_one(manager, key, resolve_runtime, may_commit)
        except Exception as e:
            # Log the exception type only: a provider error can echo the
            # prompt (owner message text) into the logs (review point 7).
            logger.warning(
                "Title backfill: failed to generate title for {}: {}",
                key,
                type(e).__name__,
            )
            result.failed += 1
            continue
        if stopped():
            # Stopped while the model ran: nothing was committed for this chat.
            break
        if generated:
            result.titled += 1
        elif _title_attempts_from(_session_metadata(manager, key)) > attempts_before:
            # The live path counts a real (non-error) answer that produced no
            # usable title towards giving up: that is a rejected answer, not a
            # failed call. A provider failure returns False without touching
            # the attempt counter, so it stays classifiable as failed.
            result.rejected += 1
        else:
            result.failed += 1

    return result


def _metadata_of(record: object) -> dict[str, Any] | None:
    """The ``metadata`` dict of a ``read_session_metadata`` record, if any."""
    if not isinstance(record, dict):
        return None
    metadata = cast(dict[str, Any], record).get("metadata")
    return cast(dict[str, Any], metadata) if isinstance(metadata, dict) else None


def _session_metadata(manager: SessionManager, key: str) -> dict[str, Any]:
    """Fresh metadata for one session, without creating it."""
    return _metadata_of(manager.read_session_metadata(key)) or {}
