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
        )
    finally:
        reset_scheduling_class(token)


async def backfill_titles(
    manager: SessionManager,
    resolve_runtime: Callable[[Session], LLMRuntime],
    *,
    limit: int,
    dry_run: bool,
    sleep_s: float,
) -> TitleBackfillResult:
    """Generate titles for untitled WebUI sessions, newest first.

    Enumeration goes through ``list_webui_sessions`` (the sidebar's own index)
    and generation goes through ``maybe_generate_webui_title`` — the same
    prompt, guard and save path the live turn uses; neither is reimplemented
    here. Calls run sequentially with ``sleep_s`` between them. ``resolve_runtime``
    is called once per chat so a session pinned to a model preset is titled by
    that preset's provider and model, exactly as a live turn would.

    Skipped chats (sidebar-archived, UI-named, exhausted attempt budget, or
    with no titleable input) are excluded before ``limit`` is counted, so an
    exhausted chat can never sit in front of an older eligible one; only real
    provider failures count as ``failed``.
    """
    from nanobot.session.webui_turns import _titleable  # pyright: ignore[reportPrivateUsage]
    from nanobot.webui.sidebar_state import read_webui_sidebar_state

    result = TitleBackfillResult()
    rows = list_webui_sessions(manager)
    result.scanned = len(rows)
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
    pending_sleep = 0.0

    for row in rows:
        if result.candidates >= limit:
            break
        key = row.get("key")
        if not isinstance(key, str) or not is_webui_session_key(key):
            continue
        payload = manager.read_session_file(key)
        if not isinstance(payload, dict):
            continue
        metadata = payload.get("metadata")
        if not isinstance(metadata, dict):
            continue
        meta: dict[str, Any] = cast(dict[str, Any], metadata)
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
        session = manager.get_or_create(key)
        from nanobot.session.webui_turns import _title_inputs  # pyright: ignore[reportPrivateUsage]

        user_text, _assistant_text = _title_inputs(session)
        if not user_text:
            # The same input function the live path uses finds nothing to
            # prompt with: not a failure, just nothing to do (review point 4).
            result.skipped += 1
            continue
        result.candidates += 1
        if dry_run:
            continue

        await asyncio.sleep(pending_sleep)
        pending_sleep = sleep_s
        result.attempted += 1
        attempts_before = _title_attempts_from(meta)
        try:
            generated = await _generate_one(manager, key, resolve_runtime)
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


def _session_metadata(manager: SessionManager, key: str) -> dict[str, Any]:
    """Fresh metadata for one session, without creating it."""
    record = manager.read_session_metadata(key)
    metadata = record.get("metadata") if isinstance(record, dict) else None
    return cast(dict[str, Any], metadata) if isinstance(metadata, dict) else {}
