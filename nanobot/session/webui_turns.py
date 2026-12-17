"""Session turn helpers for WebUI-capable WebSocket sessions."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Any, cast
from uuid import uuid4

from loguru import logger

from nanobot.agent.tools.context import current_request_context
from nanobot.agent.turn_delivery import TurnRoute
from nanobot.bus.events import InboundMessage
from nanobot.bus.outbound_events import (
    AskStateSyncEvent,
    GoalStateSyncEvent,
    GoalStatusEvent,
    RuntimeModelUpdatedEvent,
    SessionUpdatedEvent,
    TurnEndEvent,
    TurnModelUpdatedEvent,
    UserInputEvent,
    outbound_message_for_event,
)
from nanobot.bus.queue import MessageBus
from nanobot.bus.runtime_events import (
    GoalStateChanged,
    RuntimeEventContext,
    RuntimeModelChanged,
    SessionTurnStarted,
    TurnCompleted,
    TurnRunStatusChanged,
    TurnRuntimeAdmitted,
    UserInputAccepted,
)
from nanobot.llm_usage.context import llm_usage_source
from nanobot.providers.base import LLMProvider, LLMUsage
from nanobot.providers.fallback_provider import FallbackModelObserver
from nanobot.providers.inference_gateway import (
    MODEL_UNAVAILABLE,
    PROMPT_TOO_LONG,
    ModelUnavailable,
    PromptTooLong,
    model_unavailable_message,
    prompt_too_long_message,
)
from nanobot.runtime_context import public_history_message
from nanobot.session.ask_ledger import ask_state, stored_ask_ledger
from nanobot.session.goal_state import goal_state_ws_blob
from nanobot.session.history_visibility import is_hidden_history_message
from nanobot.session.manager import (
    REMOVE_METADATA_KEY,
    Session,
    SessionManager,
    apply_metadata_updates,
)
from nanobot.session.recovery import RecoveryCoordinator
from nanobot.session.session_handles import session_handle_for_name
from nanobot.session.session_messages import (
    SessionMessageEnvelope,
    session_message_envelope,
)
from nanobot.utils.helpers import strip_think, truncate_text
from nanobot.utils.llm_runtime import LLMRuntime
from nanobot.webui.metadata import (
    WEBSOCKET_TURN_OWNER_METADATA_KEY,
    WEBUI_TURN_METADATA_KEY,
)
from nanobot.webui.session_identity import is_webui_session_key, webui_chat_id
from nanobot.webui.transcript import append_session_message_input

WEBUI_SESSION_METADATA_KEY = "webui"
WEBUI_TITLE_METADATA_KEY = "title"
WEBUI_TITLE_USER_EDITED_METADATA_KEY = "title_user_edited"
TITLE_MAX_CHARS = 48
TITLE_GENERATION_MAX_TOKENS = 96
TITLE_GENERATION_REASONING_EFFORT = "none"

# Generated titles that read like the user's request rather than the chat's
# subject ("can you help me…", "how to…") are dropped instead of stored.
_TITLE_REQUEST_PREFIXES = (
    "can you",
    "could you",
    "help",
    "please",
    "i need",
    "i want",
    "how do i",
    "how to",
    "question",
    "request",
)
_TITLE_MAX_WORDS = 8
# A model that keeps answering with unusable titles must not cost one extra
# call on every turn of the chat: stop asking after this many bad answers.
WEBUI_TITLE_ATTEMPTS_METADATA_KEY = "title_generation_attempts"
TITLE_GENERATION_MAX_ATTEMPTS = 3

# Latest active turn projection per ``chat_id`` (websocket only). It survives browser refresh
# while the gateway process stays up and is implicitly dropped on restart.
_WEBSOCKET_TURN_WALL_STARTED_AT: dict[str, float] = {}
_WEBSOCKET_TURN_IDS: dict[str, str] = {}
_WEBSOCKET_TURN_OWNERS: dict[str, str] = {}


@dataclass(frozen=True)
class _WebsocketTurn:
    started_at: float
    turn_id: str | None
    transcript_persistence_failed: bool = False


# All in-flight lifecycle owners per chat, in admission order. The three maps
# above remain the latest-owner projection consumed by the HTTP API.
_WEBSOCKET_ACTIVE_TURNS: dict[str, dict[str, _WebsocketTurn]] = {}


def _session_message_public_metadata(
    envelope: SessionMessageEnvelope,
) -> dict[str, Any]:
    source = session_handle_for_name(
        envelope["source_session_key"],
        envelope["source_handle"],
    )
    return {
        "message_id": envelope["message_id"],
        "session": source.public_payload(),
    }


def _validated_llm_runtime(value: object) -> LLMRuntime | None:
    """Keep runtime-event consumers defensive if an external publisher violates the contract."""
    return value if isinstance(value, LLMRuntime) else None


def _sync_websocket_turn_projection(chat_id: str) -> None:
    turns = _WEBSOCKET_ACTIVE_TURNS.get(chat_id)
    if not turns:
        _WEBSOCKET_ACTIVE_TURNS.pop(chat_id, None)
        _WEBSOCKET_TURN_WALL_STARTED_AT.pop(chat_id, None)
        _WEBSOCKET_TURN_IDS.pop(chat_id, None)
        _WEBSOCKET_TURN_OWNERS.pop(chat_id, None)
        return

    owner = next(reversed(turns))
    turn = turns[owner]
    _WEBSOCKET_TURN_WALL_STARTED_AT[chat_id] = turn.started_at
    _WEBSOCKET_TURN_OWNERS[chat_id] = owner
    if turn.turn_id is None:
        _WEBSOCKET_TURN_IDS.pop(chat_id, None)
    else:
        _WEBSOCKET_TURN_IDS[chat_id] = turn.turn_id


def mark_webui_session(session: Session, metadata: dict[str, Any]) -> bool:
    """Persist a WebUI marker only when the inbound websocket frame opted in."""
    if metadata.get(WEBUI_SESSION_METADATA_KEY) is not True:
        return False
    session.metadata[WEBUI_SESSION_METADATA_KEY] = True
    return True


def _titleable(session_key: str, metadata: dict[str, Any]) -> bool:
    """Whether a title may be generated for this session.

    Any websocket-namespace chat qualifies — the ``webui`` opt-in flag is not
    required because the 2.0 app never sends it. Shared-room sessions are
    excluded: their titles belong to ziggy-control's mirror.
    """
    if not is_webui_session_key(session_key):
        return False
    return metadata.get("shared_room") is not True


def _title_is_user_owned(session: Session) -> bool:
    """True once the user named the chat (rename route or legacy WebUI edit)."""
    return _metadata_title_is_user_owned(session.metadata)


def _title_attempts(session: Session) -> int:
    return _metadata_title_attempts(session.metadata)


def _metadata_title_is_user_owned(metadata: Mapping[str, Any]) -> bool:
    """``_title_is_user_owned`` for a metadata dict (as stored on disk)."""
    return (
        metadata.get(WEBUI_TITLE_USER_EDITED_METADATA_KEY) is True
        or metadata.get("title_user_defined") is True
    )


def _metadata_title_attempts(metadata: Mapping[str, Any]) -> int:
    attempts = metadata.get(WEBUI_TITLE_ATTEMPTS_METADATA_KEY)
    if not isinstance(attempts, int) or isinstance(attempts, bool):
        return 0
    return attempts


class _TitleCommitSkippedError(Exception):
    """Abort a title commit without writing (see ``maybe_generate_webui_title``)."""


def _title_reads_like_request(title: str) -> bool:
    """Reject titles that restate the request instead of naming the subject."""
    text = title.casefold()
    for prefix in _TITLE_REQUEST_PREFIXES:
        # Whole words only: "Helpdesk migration" and "Requests library
        # upgrade" are subjects, "Help me migrate" is a request.
        if text.startswith(prefix) and not text[len(prefix) : len(prefix) + 1].isalnum():
            return True
    return len(text.split()) > _TITLE_MAX_WORDS


def _sanitize_title(raw: str | None) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    text = re.sub(r"^\s*(title|标题)\s*[:：]\s*", "", text, flags=re.IGNORECASE)
    text = text.strip().strip("\"'`“”‘’")
    text = strip_think(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text.rstrip("。.!！?？,，;；:")


def clean_generated_title(raw: str | None) -> str:
    text = _sanitize_title(raw)
    if len(text) > TITLE_MAX_CHARS:
        text = text[: TITLE_MAX_CHARS - 1].rstrip() + "…"
    return text


def _title_inputs(session: Session) -> tuple[str, str]:
    user_text = ""
    assistant_text = ""
    for message in session.messages:
        if message.get("_command") is True:
            continue
        if is_hidden_history_message(message):
            continue
        message = public_history_message(message)
        role = message.get("role")
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        content = strip_think(content)
        if not content:
            continue
        if role == "user" and not user_text:
            user_text = content.strip()
        elif role == "assistant" and not assistant_text:
            assistant_text = content.strip()
        if user_text and assistant_text:
            break
    return user_text, assistant_text


def _latest_title_inputs(session: Session) -> tuple[str, str]:
    """Latest user/assistant texts, for turns executed on a shared session."""
    user_text = ""
    assistant_text = ""
    for message in reversed(session.messages):
        if message.get("_command") is True:
            continue
        if is_hidden_history_message(message):
            continue
        message = public_history_message(message)
        role = message.get("role")
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        content = strip_think(content)
        if not content:
            continue
        if role == "user" and not user_text:
            user_text = content.strip()
        elif role == "assistant" and not assistant_text:
            assistant_text = content.strip()
        if user_text and assistant_text:
            break
    return user_text, assistant_text


async def maybe_generate_webui_title(
    *,
    sessions: SessionManager,
    session_key: str,
    provider: LLMProvider,
    model: str,
    target_session_key: str | None = None,
    should_commit: Callable[[], bool] | None = None,
) -> bool:
    """Generate and persist a short title for WebUI-owned sessions.

    ``session_key`` owns the conversation content. Under unified-session
    routing this is the shared session while WebUI renders per-chat sessions,
    so pass ``target_session_key`` to project the title onto that per-chat
    session instead of storing it on the shared one.

    ``should_commit`` is checked after the model answers; returning False
    drops the answer (a stopped background caller). Returns True only when a
    title was written.
    """
    routed_session = sessions.get_or_create(session_key)
    target_is_routed = target_session_key is None or target_session_key == session_key
    if target_is_routed or target_session_key is None:
        target_session = routed_session
    else:
        target_session = sessions.get_or_create(target_session_key)
    if not _titleable(session_key, routed_session.metadata) and not _titleable(
        target_session.key, target_session.metadata
    ):
        return False
    if _title_is_user_owned(target_session):
        return False
    current_title = target_session.metadata.get(WEBUI_TITLE_METADATA_KEY)
    if isinstance(current_title, str) and current_title.strip():
        cleaned_current_title = clean_generated_title(current_title)
        if cleaned_current_title:
            if cleaned_current_title != current_title:
                target_session.metadata[WEBUI_TITLE_METADATA_KEY] = cleaned_current_title
                sessions.save(target_session)
            return False
        target_session.metadata.pop(WEBUI_TITLE_METADATA_KEY, None)
    if _title_attempts(target_session) >= TITLE_GENERATION_MAX_ATTEMPTS:
        return False

    if target_is_routed:
        user_text, assistant_text = _title_inputs(routed_session)
    else:
        # Shared-session content mixes every channel; generation runs right
        # after this turn, so its exchange is the latest pair.
        user_text, assistant_text = _latest_title_inputs(routed_session)
    if not user_text:
        return False

    prompt = (
        "Name the subject of this chat for a sidebar.\n"
        "Rules:\n"
        "- 2 to 5 words, a noun phrase, most specific term first (a company, "
        "product, place, person or acronym from the chat).\n"
        "- Name the topic, not the request: never start with Help, Question, "
        "Request, Can you, How to, Please.\n"
        "- Same language as the user. No quotes. No ending punctuation.\n"
        "- Return only the title.\n"
        "Example: \"can you help me work through the ATR deal diligence\" -> "
        "ATR acquisition diligence\n\n"
        f"User: {truncate_text(user_text, 1_000)}"
    )
    if assistant_text:
        prompt += f"\nAssistant: {truncate_text(assistant_text, 1_000)}"

    try:
        with llm_usage_source("system"):
            response = await provider.chat_stream_with_retry(
                [
                    {
                        "role": "system",
                        "content": (
                            "You write short, neutral chat titles. "
                            "Return only the title text."
                        ),
                    },
                    {"role": "user", "content": prompt},
                ],
                tools=None,
                model=model,
                max_tokens=TITLE_GENERATION_MAX_TOKENS,
                temperature=0.2,
                reasoning_effort=TITLE_GENERATION_REASONING_EFFORT,
                retry_mode="standard",
            )
    except Exception:
        logger.debug("Failed to generate webui session title for {}", session_key, exc_info=True)
        return False

    if should_commit is not None and not should_commit():
        # The caller was stopped while the model ran (gateway shutdown): a late
        # answer commits nothing.
        return False
    # Judge the model's whole answer: truncation would hide an over-long one.
    rejected = _title_reads_like_request(_sanitize_title(response.content))
    title = clean_generated_title(response.content)
    usable = bool(title) and not title.lower().startswith("error") and not rejected
    if not usable:
        logger.debug(
            "WebUI title generation returned no usable title for {} (finish_reason={})",
            session_key,
            response.finish_reason,
        )
        if response.finish_reason == "error":
            # A provider outage is not the model's answer; only real answers
            # count towards giving up.
            return False
    # The model call can take seconds, and ``target_session`` may be stale by
    # now: compaction can reload the chat into a new object, which can then
    # gain messages or be deleted. Never save this object from here; commit
    # only the title keys, decided against the metadata as stored now, under
    # the session-file lock. A missing record (chat deleted) writes nothing,
    # and a rename or another title that landed meanwhile wins. The manager
    # applies the same keys to the cached object, if any.
    def has_usable_title(metadata: Mapping[str, Any]) -> bool:
        value = metadata.get(WEBUI_TITLE_METADATA_KEY)
        return isinstance(value, str) and bool(clean_generated_title(value))

    def merge(current: dict[str, Any]) -> dict[str, Any]:
        # The live cached object is checked too: it may hold a rename that is
        # not on disk yet.
        live = sessions.get_cached(target_session.key)
        for metadata in (current, live.metadata if live is not None else {}):
            if _metadata_title_is_user_owned(metadata) or has_usable_title(metadata):
                raise _TitleCommitSkippedError
        stored = current.get(WEBUI_TITLE_METADATA_KEY)
        if usable:
            return {
                WEBUI_TITLE_METADATA_KEY: title,
                WEBUI_TITLE_ATTEMPTS_METADATA_KEY: REMOVE_METADATA_KEY,
            }
        # Count from the stored value: overlapping calls must add up.
        updates: dict[str, Any] = {
            WEBUI_TITLE_ATTEMPTS_METADATA_KEY: _metadata_title_attempts(current) + 1
        }
        if stored is not None:
            # A stored title that cleans to nothing is no title (see above).
            updates[WEBUI_TITLE_METADATA_KEY] = REMOVE_METADATA_KEY
        return updates

    try:
        with sessions.locked_session_files():
            written = sessions.merge_session_metadata(target_session.key, merge)
            if (
                written is None
                and sessions.get_cached(target_session.key) is target_session
                and not target_session.deleted
            ):
                # No record on disk, yet this object is still the live cached
                # one: a chat that was never persisted (e.g. the per-chat
                # projection under unified routing), not a deleted one
                # (deletion retires and evicts the cached object under this
                # lock). Persisting the live object is what a turn would do.
                updates = merge(dict(target_session.metadata))
                apply_metadata_updates(target_session.metadata, updates)
                sessions.save(target_session)
                written = target_session.metadata
    except _TitleCommitSkippedError:
        return False
    return usable and written is not None


async def maybe_generate_webui_title_after_turn(
    *,
    channel: str,
    chat_id: str,
    metadata: dict[str, Any],
    sessions: SessionManager,
    session_key: str,
    provider: LLMProvider,
    model: str,
) -> bool:
    if channel != "websocket" or not _titleable(
        f"{channel}:{chat_id}", metadata
    ):
        return False
    origin_session_key = f"{channel}:{chat_id}"
    return await maybe_generate_webui_title(
        sessions=sessions,
        session_key=session_key,
        provider=provider,
        model=model,
        target_session_key=(
            origin_session_key if origin_session_key != session_key else None
        ),
    )


def websocket_turn_wall_started_at(chat_id: str) -> float | None:
    """Return ``time.time()`` when the active user turn began, if still running."""
    return _WEBSOCKET_TURN_WALL_STARTED_AT.get(chat_id)


def websocket_turn_id(chat_id: str) -> str | None:
    """Return the WebUI identity of the active turn, when one was provided."""
    return _WEBSOCKET_TURN_IDS.get(chat_id)


def register_queued_websocket_turn_if_idle(
    chat_id: str,
    turn_id: str | None,
) -> str | None:
    """Track an accepted WebUI turn while it waits for AgentLoop admission."""
    if websocket_turn_wall_started_at(chat_id) is not None:
        return None
    owner = uuid4().hex
    _WEBSOCKET_ACTIVE_TURNS.setdefault(chat_id, {})[owner] = _WebsocketTurn(
        started_at=time.time(),
        turn_id=turn_id,
    )
    _sync_websocket_turn_projection(chat_id)
    return owner


def websocket_turn_owner_is_registered(
    chat_id: str,
    owner: str,
    turn_id: str | None,
) -> bool:
    """Return whether websocket ingress registered this owner for the turn."""
    turn = _WEBSOCKET_ACTIVE_TURNS.get(chat_id, {}).get(owner)
    return turn is not None and turn.turn_id == turn_id


def websocket_turn_transcript_persistence_failed(
    chat_id: str,
    owner: str | None = None,
) -> bool:
    """Return whether one active owner has an incomplete canonical transcript."""
    turns = _WEBSOCKET_ACTIVE_TURNS.get(chat_id)
    if not turns:
        return False
    selected_owner = owner or next(reversed(turns))
    turn = turns.get(selected_owner)
    return turn.transcript_persistence_failed if turn is not None else False


def mark_websocket_turn_transcript_persistence_failed(
    chat_id: str,
    owner: str | None,
) -> bool:
    """Keep a turn active when any canonical display event could not be written."""
    if not owner:
        return False
    turns = _WEBSOCKET_ACTIVE_TURNS.get(chat_id)
    if turns is None or owner not in turns:
        return False
    turns[owner] = replace(turns[owner], transcript_persistence_failed=True)
    return True


def clear_websocket_turn_if_current(
    chat_id: str,
    owner: str | None,
    *,
    preserve_persistence_failure: bool = False,
) -> bool:
    """Clear one lifecycle owner without disturbing concurrent turns for the chat."""
    if not owner:
        return False
    turns = _WEBSOCKET_ACTIVE_TURNS.get(chat_id)
    if turns is not None:
        if owner not in turns:
            return False
        if preserve_persistence_failure and turns[owner].transcript_persistence_failed:
            return False
        turns.pop(owner)
        _sync_websocket_turn_projection(chat_id)
        return True

    # Compatibility for callers/tests that populated the legacy projection
    # directly before the multi-owner registry existed.
    if (
        chat_id in _WEBSOCKET_TURN_WALL_STARTED_AT
        and _WEBSOCKET_TURN_OWNERS.get(chat_id) == owner
    ):
        _WEBSOCKET_TURN_WALL_STARTED_AT.pop(chat_id, None)
        _WEBSOCKET_TURN_IDS.pop(chat_id, None)
        _WEBSOCKET_TURN_OWNERS.pop(chat_id, None)
        return True
    return False


def clear_websocket_turns(chat_id: str) -> None:
    """Forget every in-process turn projection for a discarded chat."""
    _WEBSOCKET_ACTIVE_TURNS.pop(chat_id, None)
    _sync_websocket_turn_projection(chat_id)


async def publish_turn_run_status(
    bus: MessageBus,
    msg: InboundMessage,
    status: str,
    *,
    started_at: float | None = None,
) -> None:
    """Notify WebSocket clients while a user turn is executing (timing strip)."""
    if msg.channel != "websocket":
        return
    cid = str(msg.chat_id)
    started_at_event: float | None = None
    if status == "running":
        if isinstance(started_at, int | float) and started_at > 0:
            t0 = float(started_at)
        else:
            t0 = time.time()
        started_at_event = t0
        owner = msg.metadata.get(WEBSOCKET_TURN_OWNER_METADATA_KEY)
        if not isinstance(owner, str) or not owner:
            owner = uuid4().hex
            msg.metadata[WEBSOCKET_TURN_OWNER_METADATA_KEY] = owner
        turn_id = msg.metadata.get(WEBUI_TURN_METADATA_KEY)
        current_turn_id = turn_id if isinstance(turn_id, str) and turn_id else None
        turns = _WEBSOCKET_ACTIVE_TURNS.setdefault(cid, {})
        # Re-registration makes this owner the latest projection.
        turns.pop(owner, None)
        turns[owner] = _WebsocketTurn(started_at=t0, turn_id=current_turn_id)
        _sync_websocket_turn_projection(cid)
    await bus.publish_outbound(
        outbound_message_for_event(
            channel=msg.channel,
            chat_id=cid,
            event=GoalStatusEvent(status=status, started_at=started_at_event),
            metadata=msg.metadata,
        ),
    )

@dataclass(frozen=True)
class WebuiTurnRoutePolicy:
    """Expose independently dispatched agent turns to WebUI sessions."""

    sessions: SessionManager

    def __call__(
        self,
        msg: InboundMessage,
        session_key: str,
        route: TurnRoute,
    ) -> TurnRoute:
        """Make an independently dispatched agent turn visible in WebUI."""
        routed = route
        internal_user_input = msg.channel == "system" and msg.is_user_input
        if (
            (
                (
                    msg.channel == "system"
                    and msg.sender_id == "subagent"
                    and msg.metadata.get("injected_event") == "subagent_result"
                )
                or internal_user_input
            )
            and route.channel == "websocket"
        ):
            session = self.sessions.get_or_create(session_key)
            if session.metadata.get(WEBUI_SESSION_METADATA_KEY) is True:
                metadata = dict(route.metadata)
                turn_prefix = "session-input" if internal_user_input else "subagent"
                metadata.update({
                    WEBUI_SESSION_METADATA_KEY: True,
                    "_wants_stream": True,
                    WEBUI_TURN_METADATA_KEY: f"{turn_prefix}:{uuid4().hex}",
                })
                routed = replace(route, metadata=metadata, publish_lifecycle=True)

        if routed.channel == "websocket" and routed.publish_lifecycle:
            metadata = dict(routed.metadata)
            turn_id = metadata.get(WEBUI_TURN_METADATA_KEY)
            current_turn_id = turn_id if isinstance(turn_id, str) and turn_id else None
            queued_owner = metadata.get(WEBSOCKET_TURN_OWNER_METADATA_KEY)
            owner = (
                queued_owner
                if (
                    msg.channel == "websocket"
                    and isinstance(queued_owner, str)
                    and websocket_turn_owner_is_registered(
                        str(msg.chat_id),
                        queued_owner,
                        current_turn_id,
                    )
                )
                else uuid4().hex
            )
            metadata[WEBSOCKET_TURN_OWNER_METADATA_KEY] = owner
            routed = replace(routed, metadata=metadata)
            # Direct websocket turns publish their final idle transition from
            # the original input message. Carry the same server-owned identity
            # there, overwriting any untrusted client-supplied value.
            if msg.channel == "websocket":
                msg.metadata[WEBSOCKET_TURN_OWNER_METADATA_KEY] = owner

        return routed


def _turn_model_event(event: TurnRuntimeAdmitted) -> TurnModelUpdatedEvent:
    note = event.model_note or {}
    requested = note.get("requested_model")
    reason = note.get("fallback_reason")
    return TurnModelUpdatedEvent(
        model=event.runtime.model,
        model_preset=event.runtime.model_preset,
        context_window_tokens=event.runtime.context_window_tokens,
        fallback=note.get("fallback") is True,
        requested_model=requested if isinstance(requested, str) else None,
        fallback_reason=reason if isinstance(reason, str) else None,
    )


def gateway_failure_message(
    failure_error_kind: str | None,
    failure_detail: Mapping[str, Any] | None,
) -> str | None:
    """The plain sentence for an inference gateway refusal, else None."""
    if failure_detail is None:
        return None
    if failure_error_kind == MODEL_UNAVAILABLE:
        return model_unavailable_message(
            ModelUnavailable(
                model=_text_or_none(failure_detail.get("model")),
                status=_text_or_none(failure_detail.get("status")),
                status_reason=_text_or_none(failure_detail.get("status_reason")),
                status_until=_text_or_none(failure_detail.get("status_until")),
            )
        )
    if failure_error_kind == PROMPT_TOO_LONG:
        return prompt_too_long_message(
            PromptTooLong(model=_text_or_none(failure_detail.get("model")))
        )
    return None


def _text_or_none(value: object) -> str | None:
    return value if isinstance(value, str) else None


def build_webui_fallback_model_observer(bus: MessageBus) -> FallbackModelObserver:
    """Translate provider fallback choices into chat-scoped WebUI events."""

    async def _publish(model: str) -> None:
        context = current_request_context()
        if context is None or context.channel != "websocket":
            return
        chat_id = str(context.chat_id or "").strip()
        if not chat_id:
            return
        await bus.publish_outbound(
            outbound_message_for_event(
                channel=context.channel,
                chat_id=chat_id,
                event=TurnModelUpdatedEvent(
                    model=model,
                    model_preset=(
                        context.runtime.model_preset
                        if context.runtime is not None
                        else None
                    ),
                    fallback=True,
                ),
                metadata=context.metadata,
            )
        )

    return _publish


@dataclass
class WebuiTurnCoordinator:
    """Translate generic runtime events into WebUI/WebSocket wire messages."""

    bus: MessageBus
    sessions: SessionManager
    schedule_background: Callable[[Awaitable[None]], None]
    recovery: RecoveryCoordinator | None = None
    # MIT-2368: the event loop that owns the bus; ask-ledger changes reported
    # by the session store (possibly on a worker thread) are handed to it.
    _loop: asyncio.AbstractEventLoop | None = field(default=None, init=False, repr=False)
    _ask_sent_rev: dict[str, int] = field(default_factory=dict, init=False, repr=False)

    def bind_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Name the loop that publishes ``ask_state`` frames (MIT-2368)."""
        self._loop = loop

    def _on_ask_state_changed(self, session_key: str) -> None:
        """Session-store observer: may run on any thread, so it only hands off.

        Nothing is sent from here: the frame is built and published on the
        bound event loop. Without a running loop the change is not announced;
        clients still read it from history.
        """
        if not is_webui_session_key(session_key):
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(self._schedule_ask_state, session_key)

    def _schedule_ask_state(self, session_key: str) -> None:
        self.schedule_background(self._publish_ask_state(session_key))

    def current_ask_state(self, session_key: str) -> dict[str, Any] | None:
        """The session's ``ask_state`` from its stored ledger, or ``None``."""
        ledger = stored_ask_ledger(self.sessions.current_ask_ledger(session_key))
        if ledger is None:
            return None
        return ask_state(ledger, session_key=session_key)

    async def _publish_ask_state(self, session_key: str) -> None:
        blob = self.current_ask_state(session_key)
        if blob is None:
            return
        rev = blob["rev"]
        sent = self._ask_sent_rev.get(session_key)
        # Several writes in one burst are announced once: a frame for a rev
        # already sent (or older) carries nothing new.
        if isinstance(sent, int) and isinstance(rev, int) and rev <= sent:
            return
        chat_id = webui_chat_id(session_key)
        if chat_id is None:
            return
        if isinstance(rev, int):
            self._ask_sent_rev[session_key] = rev
        await self.bus.publish_outbound(
            outbound_message_for_event(
                channel="websocket",
                chat_id=chat_id,
                event=AskStateSyncEvent(ask_state=blob),
            )
        )

    def subscribe(self) -> Callable[[], None]:
        """Subscribe this coordinator to runtime events."""
        unsubscribe = [
            self.sessions.add_ask_state_observer(self._on_ask_state_changed),
            self.bus.subscribe(
                self._handle_user_input_accepted,
                UserInputAccepted,
            ),
            self.bus.subscribe(
                self._handle_session_turn_started,
                SessionTurnStarted,
            ),
            self.bus.subscribe(
                self._handle_run_status_changed,
                TurnRunStatusChanged,
            ),
            self.bus.subscribe(
                self._handle_turn_runtime_admitted,
                TurnRuntimeAdmitted,
            ),
            self.bus.subscribe(
                self._handle_turn_completed_event,
                TurnCompleted,
            ),
            self.bus.subscribe(
                self._handle_goal_state_changed,
                GoalStateChanged,
            ),
            self.bus.subscribe(
                self._handle_runtime_model_changed,
                RuntimeModelChanged,
            ),
        ]

        def _unsubscribe() -> None:
            for fn in reversed(unsubscribe):
                fn()

        return _unsubscribe

    @contextmanager
    def connected(self) -> Generator[None, None, None]:
        """Keep connections alive through shutdown, then release the coordinator."""
        disconnect = self.subscribe()
        try:
            yield
        finally:
            disconnect()

    @staticmethod
    def _ctx_msg(ctx: RuntimeEventContext) -> InboundMessage:
        return InboundMessage(
            channel=ctx.channel,
            sender_id="runtime",
            chat_id=ctx.chat_id,
            content="",
            metadata=dict(ctx.metadata or {}),
            session_key_override=ctx.session_key,
        )

    @staticmethod
    def _is_websocket_event(ctx: RuntimeEventContext) -> bool:
        return ctx.channel == "websocket"

    async def _handle_user_input_accepted(self, event: UserInputAccepted) -> None:
        envelope = session_message_envelope(event.context.metadata)
        session_key = event.context.session_key
        if (
            event.context.channel != "system"
            or envelope is None
            or envelope["target_session_key"] != session_key
            or not is_webui_session_key(session_key)
        ):
            return
        persisted = self.sessions.read_session_metadata(session_key)
        metadata_value: object = persisted.get("metadata") if persisted is not None else None
        metadata = (
            cast(dict[str, Any], metadata_value)
            if isinstance(metadata_value, dict)
            else None
        )
        if metadata is None or metadata.get(WEBUI_SESSION_METADATA_KEY) is not True:
            return
        public_metadata = _session_message_public_metadata(envelope)
        try:
            append_session_message_input(
                session_key,
                content=event.content,
                created_at_ms=envelope["created_at_ms"],
                session_message=public_metadata,
            )
        except (OSError, TypeError, ValueError):
            logger.warning(
                "Failed to persist session input {}",
                envelope["message_id"],
                exc_info=True,
            )
        await self.bus.publish_outbound(outbound_message_for_event(
            channel="websocket",
            chat_id=session_key.split(":", 1)[1],
            event=UserInputEvent(
                content=event.content,
                created_at_ms=envelope["created_at_ms"],
                provenance={"session_message": public_metadata},
            ),
        ))

    def _handle_session_turn_started(self, event: SessionTurnStarted) -> None:
        if not self._is_websocket_event(event.context):
            return
        session = self.sessions.get_or_create(event.context.session_key)
        mark_webui_session(session, event.context.metadata)

    async def _handle_run_status_changed(self, event: TurnRunStatusChanged) -> None:
        if not self._is_websocket_event(event.context):
            return
        await publish_turn_run_status(
            self.bus,
            self._ctx_msg(event.context),
            event.status,
            started_at=event.started_at,
        )

    async def _handle_turn_runtime_admitted(self, event: TurnRuntimeAdmitted) -> None:
        if not self._is_websocket_event(event.context):
            return
        await self.bus.publish_outbound(
            outbound_message_for_event(
                channel=event.context.channel,
                chat_id=event.context.chat_id,
                event=_turn_model_event(event),
                metadata=event.context.metadata,
            )
        )

    async def _handle_turn_completed_event(self, event: TurnCompleted) -> None:
        if not self._is_websocket_event(event.context):
            return
        msg = self._ctx_msg(event.context)
        await self.handle_turn_end(
            msg,
            session_key=event.context.session_key,
            latency_ms=event.latency_ms,
            usage=event.usage,
            round_usages=event.round_usages,
            context_window_tokens=(
                event.runtime.context_window_tokens if event.runtime is not None else None
            ),
            outcome=event.outcome,
            failure_kind=event.failure_kind,
            failure_error_kind=event.failure_error_kind,
            failure_attempts=event.failure_attempts,
            used=event.used,
            other_steps=event.other_steps,
            failure_detail=event.failure_detail,
        )
        if self.recovery is not None:
            await self.recovery.turn_completed(
                event.context.session_key, outcome=event.outcome
            )
        if event.outcome != "cancelled":
            # The user stopped this turn: do not spend a model call on it.
            self._schedule_title_update_from_event(event)

    async def _handle_goal_state_changed(self, event: GoalStateChanged) -> None:
        if not self._is_websocket_event(event.context):
            return
        cid = str(event.context.chat_id or "").strip()
        if not cid:
            return
        await self.bus.publish_outbound(
            outbound_message_for_event(
                channel=event.context.channel,
                chat_id=cid,
                event=GoalStateSyncEvent(
                    goal_state=goal_state_ws_blob(event.session_metadata),
                ),
                metadata=event.context.metadata,
            ),
        )

    async def _handle_runtime_model_changed(self, event: RuntimeModelChanged) -> None:
        await self.bus.publish_outbound(
            outbound_message_for_event(
                channel="websocket",
                chat_id="*",
                event=RuntimeModelUpdatedEvent(
                    model=event.model,
                    model_preset=event.model_preset,
                ),
            )
        )

    async def handle_turn_end(
        self,
        msg: InboundMessage,
        *,
        session_key: str,
        latency_ms: int | None,
        usage: LLMUsage | None = None,
        round_usages: tuple[LLMUsage, ...] = (),
        context_window_tokens: int | None = None,
        outcome: str = "completed",
        failure_kind: str | None = None,
        failure_error_kind: str | None = None,
        failure_attempts: int | None = None,
        used: list[dict[str, Any]] | None = None,
        other_steps: int | None = None,
        failure_detail: dict[str, Any] | None = None,
    ) -> None:
        if msg.channel != "websocket":
            return

        session = self.sessions.get_or_create(session_key)
        await self.bus.publish_outbound(
            outbound_message_for_event(
                channel=msg.channel,
                chat_id=msg.chat_id,
                event=TurnEndEvent(
                    latency_ms=latency_ms,
                    goal_state=goal_state_ws_blob(session.metadata),
                    usage=usage,
                    round_usages=round_usages,
                    context_window_tokens=context_window_tokens,
                    outcome=outcome,
                    failure_kind=failure_kind,
                    failure_error_kind=failure_error_kind,
                    failure_attempts=failure_attempts,
                    failure_message=(
                        gateway_failure_message(failure_error_kind, failure_detail)
                        or (
                            "Model provider request failed. Check the provider configuration "
                            "or service status, then try again."
                        )
                        if failure_kind == "model"
                        else "This turn failed and has ended."
                        if outcome == "failed"
                        else None
                    ),
                    used=used,
                    other_steps=other_steps,
                    ask_state=_with_asks(self.current_ask_state(session_key)),
                    failure_detail=failure_detail if failure_kind == "model" else None,
                ),
                metadata=msg.metadata,
            )
        )

    def _schedule_title_update_from_event(self, event: TurnCompleted) -> None:
        title_context = _validated_llm_runtime(event.auxiliary_runtime or event.runtime)
        if (
            event.context.channel != "websocket"
            or not _titleable(
                f"{event.context.channel}:{event.context.chat_id}",
                event.context.metadata,
            )
            or title_context is None
        ):
            return

        async def _generate_title_and_notify(
            title_llm: LLMRuntime = title_context,
        ) -> None:
            generated = await maybe_generate_webui_title_after_turn(
                channel=event.context.channel,
                chat_id=event.context.chat_id,
                metadata=event.context.metadata,
                sessions=self.sessions,
                session_key=event.context.session_key,
                provider=title_llm.provider,
                model=title_llm.model,
            )
            if generated:
                await self._publish_session_metadata_updated(
                    channel=event.context.channel,
                    chat_id=event.context.chat_id,
                    metadata=event.context.metadata,
                )

        self.schedule_background(_generate_title_and_notify())

    async def _publish_session_metadata_updated(
        self,
        *,
        channel: str,
        chat_id: str,
        metadata: dict[str, Any],
    ) -> None:
        await self.bus.publish_outbound(
            outbound_message_for_event(
                channel=channel,
                chat_id=chat_id,
                event=SessionUpdatedEvent(scope="metadata"),
                metadata=metadata,
            )
        )


def _with_asks(blob: dict[str, Any] | None) -> dict[str, Any] | None:
    """The turn_end copy is left off for a chat that never asked anything.

    The standalone ``ask_state`` frame still goes out on every ``rev``
    change, including the one that empties the list (a cleared chat).
    """
    if blob is None or not blob.get("asks"):
        return None
    return blob
