"""Backfill WebUI chat titles for existing untitled sessions (MIT-2256).

The after-turn path (``maybe_generate_webui_title_after_turn``) only titles a
chat when the user sends the next message, so chats abandoned before their
following turn stay untitled forever. This backfill walks the sidebar session
list newest first and runs the same title generation for chats that are
titleable but still carry no title.

The run is sequential: never more than one model call in flight, because the
GPU serving the gateway is shared. Only session keys and counts are printed;
titles and message text are owner data and stay out of the output.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from loguru import logger

from nanobot.providers.base import LLMProvider
from nanobot.session.manager import SessionManager
from nanobot.session.webui_turns import (
    WEBUI_TITLE_ATTEMPTS_METADATA_KEY,
    WEBUI_TITLE_METADATA_KEY,
    maybe_generate_webui_title,
)
from nanobot.webui.session_identity import is_webui_session_key
from nanobot.webui.session_list_index import list_webui_sessions


@dataclass
class TitleBackfillResult:
    """Outcome counters for one title backfill run over a session store."""

    scanned: int = 0
    candidates: int = 0
    titled: int = 0
    rejected: int = 0
    failed: int = 0
    attempted: int = 0
    candidate_keys: list[str] = field(default_factory=list)


def _title_attempts_from(payload: object) -> int:
    """Stored title-generation attempt count for a session file payload."""
    if not isinstance(payload, dict):
        return 0
    metadata = payload.get("metadata")
    if not isinstance(metadata, dict):
        return 0
    attempts = metadata.get(WEBUI_TITLE_ATTEMPTS_METADATA_KEY)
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
    if metadata.get(WEBUI_TITLE_METADATA_KEY):
        return False
    if metadata.get("title_user_defined") is True:
        return False
    return metadata.get("title_user_edited") is not True


def _session_has_user_message(messages: object) -> bool:
    """Whether the stored session carries at least one user message.

    Title generation needs user text as its prompt input, so a session with
    only assistant (or system/tool) records is skipped instead of burned as a
    model-call attempt.
    """
    if not isinstance(messages, list):
        return False
    for item in messages:
        if isinstance(item, dict) and item.get("role") == "user":
            text = item.get("content")
            if isinstance(text, str) and text.strip():
                return True
    return False


async def backfill_titles(
    manager: SessionManager,
    provider: LLMProvider,
    model: str,
    *,
    limit: int,
    dry_run: bool,
    sleep_s: float,
) -> TitleBackfillResult:
    """Generate titles for untitled WebUI sessions, newest first.

    Enumeration goes through ``list_webui_sessions`` (the sidebar's own index)
    and generation goes through ``maybe_generate_webui_title`` — the same
    prompt, guard and save path the live turn uses; neither is reimplemented
    here. Calls run sequentially with ``sleep_s`` between them.
    """
    from nanobot.session.webui_turns import _titleable  # pyright: ignore[reportPrivateUsage]

    result = TitleBackfillResult()
    rows = list_webui_sessions(manager)
    result.scanned = len(rows)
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
        if not _titleable(key, metadata) or not _title_backfill_candidate(metadata):
            continue
        if not _session_has_user_message(payload.get("messages")):
            continue
        result.candidates += 1
        result.candidate_keys.append(key)
        if dry_run:
            continue

        await asyncio.sleep(pending_sleep)
        pending_sleep = sleep_s
        result.attempted += 1
        attempts_before = _title_attempts_from(payload)
        try:
            generated = await maybe_generate_webui_title(
                sessions=manager,
                session_key=key,
                provider=provider,
                model=model,
            )
        except Exception as e:
            logger.warning("Title backfill: failed to generate title for {}: {}", key, e)
            result.failed += 1
            continue
        if generated:
            result.titled += 1
        elif _title_attempts_from(manager.read_session_file(key)) > attempts_before:
            # The live path counts a real (non-error) answer that produced no
            # usable title towards giving up: that is a rejected answer, not a
            # failed call. A provider failure returns False without touching
            # the attempt counter, so it stays classifiable as failed.
            result.rejected += 1
        else:
            result.failed += 1

    return result
