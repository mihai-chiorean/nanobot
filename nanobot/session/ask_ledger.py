"""The ``ask_user`` ledger: which parked question a plain reply answers (MIT-2368).

``ask_user`` parks a turn until the user answers. The runtime decides which
parked call the next plain reply answers with :func:`pending_ask_user_id` and
:func:`ask_user_call_is_expired` (``AgentLoop._detect_ask_user_resume``),
unchanged from before MIT-2368. The ledger reports that same decision to
clients (``ask_state``) so they stop guessing it from transcript rows; tests
hold the two to the same answer (``test_resume_detection_matches_ledger``).

The ledger is derived and must never cost the user anything: every
computation here tolerates any stored value (timestamps of any type or
range), and a computation that still fails leaves the record without a ledger
(readers then report nothing) instead of failing a save, a turn or a read.

``build_ask_ledger`` scans the transcript into facts. ``refresh_ask_ledger``
keeps a derived copy of those facts on the session record
(:data:`ASK_LEDGER_RECORD_FIELD`, ``Session.ask_ledger``); it is recomputed from the messages on every
full session write and never patched by hand, so the copy is only a cache that
lets list and history reads avoid loading the transcript. ``ask_state`` turns
facts into per-call states at a given wall-clock time (expiry is a clock rule,
so it is applied when read, not when written).

This module is a leaf: it imports nothing from the agent or the channels, so
the session store can use it.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, cast

from loguru import logger

from nanobot.session.summary import is_summary_checkpoint

ASK_USER_TOOL_NAME = "ask_user"

# A parked ``ask_user`` is only answerable while it is the live tail of the
# conversation. MIT-1029 asks "what happens when the user never answers": an
# abandoned question must not be silently resolved by whichever unrelated
# message happens to arrive days later -- that message is a fresh request, and
# the stale question is left for the history/compaction path to expire. A
# question parked longer than this is treated as abandoned and the next plain
# message starts a new turn instead of becoming the tool result.
ASK_USER_ANSWER_MAX_AGE_S = 24 * 60 * 60

# A pending question stamped up to this far in the future still holds idle
# compaction (clock skew between writers); further ahead it does not
# (``holds_idle_compaction``, MIT-2403).
IDLE_HOLD_CLOCK_SKEW_S = 5 * 60

# Field of the session record's first (``_type: metadata``) line, beside
# ``metadata``; mirrored in memory as ``Session.ask_ledger``.
ASK_LEDGER_RECORD_FIELD = "ask_ledger"
ASK_LEDGER_VERSION = 1
# Newest asks kept in the stored ledger (the open one a reply would answer is
# always kept, whatever its position).
ASK_LEDGER_MAX_ASKS = 64
ASK_STATE_WIRE_VERSION = 1
# Stamped on the tool row that carries a reply into a parked call, so the
# ledger can say which turn answered it. Rows written before MIT-2368 lack it.
ASK_ANSWER_TURN_ID_KEY = "ask_answer_turn_id"

# Stamped on the tool row of an accepted answer (MIT-2369): the identity of
# the inbound message it consumed, so a redelivery of that same message (the
# durable chat inbox replaying it after a restart, a client resending its
# ``client_message_id``, a follow-up requeued after a restart) is recognised
# as already consumed. Keys: ``chat_id`` and ``client_message_id`` (the
# inbox receipt), ``followup_id`` (a requeued follow-up); only those known.
ASK_ANSWER_SOURCE_KEY = "ask_answer_source"
# Inbound-message metadata: the message arrived while ``answer_held`` was
# true (stamped where the routing decision is taken before the turn starts:
# recovery admission, and injection into a running turn), so it is never an
# answer, whatever the state when its own turn starts.
ASK_ANSWER_HELD_INBOUND_META = "_ask_answer_held"

# Outbound-message metadata naming the parked call a question frame belongs to
# (the WebSocket channel projects it as ``ask_call_id`` on the ``message``).
ASK_USER_CALL_ID_OUTBOUND_META = "_ask_user_call_id"

_RECOVERY_INTERRUPTED_KEY = "_recovery_interrupted"
# Session metadata set while a turn is pending: from the moment a user turn
# (or an accepted answer) is stored until the save that ends the turn
# (``nanobot.session.recovery.PENDING_USER_TURN_KEY``; that module imports the
# session store, so the names are repeated here).
_PENDING_USER_TURN_KEY = "pending_user_turn"
# The WebUI recovery state (``recovery.RECOVERY_METADATA_KEY``) and the
# statuses in which the user still has to decide (Continue or Dismiss) or a
# Continue run is going on.
_RECOVERY_METADATA_KEY = "webui_recovery"
_RECOVERY_DECISION_STATUSES = frozenset({"awaiting_user", "resuming", "failed"})


def _utcnow() -> datetime:
    """Wall clock for expiry and ``as_of`` (one seam, so tests can freeze it)."""
    return datetime.now(timezone.utc)


def _now_ms() -> int:
    return int(time.time() * 1000)


# -- transcript helpers (moved verbatim from nanobot/agent/tools/ask.py) ------


def _tool_call_name(tool_call: dict[str, Any]) -> str:
    function = tool_call.get("function")
    if isinstance(function, dict):
        function_data = cast(dict[str, Any], function)
        name = function_data.get("name")
        if isinstance(name, str):
            return name
    name_value = tool_call.get("name")
    return name_value if isinstance(name_value, str) else ""


def _tool_call_arguments(tool_call: dict[str, Any]) -> dict[str, Any]:
    function_value = tool_call.get("function")
    raw: Any
    if isinstance(function_value, dict):
        raw = cast(dict[str, Any], function_value).get("arguments")
    else:
        raw = tool_call.get("arguments")
    if isinstance(raw, dict):
        return cast(dict[str, Any], raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return cast(dict[str, Any], parsed) if isinstance(parsed, dict) else {}
    return {}


def _assistant_tool_calls(message: dict[str, Any]) -> list[dict[str, Any]]:
    raw = message.get("tool_calls")
    if not isinstance(raw, list):
        return []
    return [cast(dict[str, Any], item) for item in cast(list[object], raw) if isinstance(item, dict)]


def pending_ask_user_id(history: list[dict[str, Any]]) -> str | None:
    """Return the tool-call id of the newest unanswered ``ask_user`` call."""
    pending: dict[str, str] = {}
    for message in history:
        role = message.get("role")
        if role == "assistant":
            for tool_call in _assistant_tool_calls(message):
                tool_call_id = tool_call.get("id")
                if isinstance(tool_call_id, str):
                    pending[tool_call_id] = _tool_call_name(tool_call)
        elif role == "tool":
            tool_call_id = message.get("tool_call_id")
            if isinstance(tool_call_id, str):
                pending.pop(tool_call_id, None)
    for tool_call_id, name in reversed(list(pending.items())):
        if name == "ask_user":
            return tool_call_id
    return None


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    # Session rows are written with naive local time (datetime.now().isoformat()),
    # so a naive value is local time, not UTC. Reading it as UTC shrinks or grows
    # the answer window by the host's UTC offset (about 7h on a host at UTC-7).
    return parsed if parsed.tzinfo is not None else parsed.astimezone()


def _ask_user_asked_at(history: list[dict[str, Any]], tool_call_id: str) -> tuple[bool, datetime | None]:
    """``(found, timestamp)`` of the newest assistant row parking ``tool_call_id``."""
    for message in reversed(history):
        if message.get("role") != "assistant":
            continue
        for tool_call in _assistant_tool_calls(message):
            if tool_call.get("id") != tool_call_id or _tool_call_name(tool_call) != "ask_user":
                continue
            return True, _safe_timestamp(message.get("timestamp"))
    return False, None


def ask_user_call_is_expired(
    history: list[dict[str, Any]],
    tool_call_id: str,
    *,
    max_age_s: float = ASK_USER_ANSWER_MAX_AGE_S,
    now: datetime | None = None,
) -> bool:
    """Whether the assistant row parking ``tool_call_id`` is older than ``max_age_s``.

    Reads the persisted ``timestamp`` the session writer stamps on every row
    (``Session.add_message``). A missing or unparseable timestamp returns
    ``False`` so a data glitch never orphans a resumable question; the caller
    still gates on :func:`pending_ask_user_id`, which is what makes the call
    resumable in the first place.
    """
    found, timestamp = _ask_user_asked_at(history, tool_call_id)
    if not found or timestamp is None:
        return False
    return _past_age(timestamp, now=now, max_age_s=max_age_s)


def answer_held(metadata: Mapping[str, Any]) -> bool:
    """Whether a typed reply sent now is held back from answering any call.

    True while a turn is pending (its marker is on disk: the turn is running,
    or the process stopped in it) and while a WebUI recovery decision is
    pending (Continue or Dismiss not chosen yet, or a Continue run going on).
    A reply sent then joins the running turn as a follow-up, or supersedes
    the recovery and closes the interrupted turn; it answers nothing.
    """
    if metadata.get(_PENDING_USER_TURN_KEY) is True:
        return True
    state = metadata.get(_RECOVERY_METADATA_KEY)
    if not isinstance(state, dict):
        return False
    recovery = cast(dict[str, Any], state)
    return (
        recovery.get("status") in _RECOVERY_DECISION_STATUSES
        and isinstance(recovery.get("recovery_id"), str)
    )


def ask_answer_target(
    messages: list[dict[str, Any]],
    history: list[dict[str, Any]],
    metadata: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> str | None:
    """The call a typed reply sent now is taken as the answer to, or ``None``.

    The one rule, shared by the runtime (``AgentLoop._detect_ask_user_resume``
    reads it for the state the reply arrived in) and the ledger (``waiting``
    is this call: :func:`build_ask_ledger` records the same parts, and
    :func:`ask_state` applies the clock part when read). ``None`` in a shared
    room, while :func:`answer_held`, when no ``ask_user`` call is open in
    ``history``, and when the newest open one is older than 24 hours.
    """
    if answer_held(metadata):
        return None
    return open_ask_call(messages, history, metadata, now=now)


def open_ask_call(
    messages: list[dict[str, Any]],
    history: list[dict[str, Any]],
    metadata: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> str | None:
    """The open question: the call a typed reply answers once no turn holds it.

    :func:`ask_answer_target` without the :func:`answer_held` part, so it is
    the same call while a turn runs (the ledger reports it ``held``, then
    ``waiting``). ``None`` in a shared room, when no ``ask_user`` call is open
    in ``history``, and when the newest open one is older than 24 hours.
    The model is shown this call as waiting for the user (MIT-2370).
    """
    if not _session_answerable(metadata):
        return None
    call_id = pending_ask_user_id(history)
    if call_id is None or ask_user_call_is_expired(messages, call_id, now=now):
        return None
    return call_id


def _past_age(asked_at: datetime, *, now: datetime | None, max_age_s: float) -> bool:
    base = now if now is not None else _utcnow()
    return (base - asked_at).total_seconds() > max_age_s


# -- facts -------------------------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _safe_timestamp(value: Any) -> datetime | None:
    """:func:`_parse_timestamp` that never raises.

    A naive stamp at the edge of the datetime range cannot be converted to
    local time (``ValueError``); the ledger treats it like a missing stamp.
    """
    try:
        return _parse_timestamp(value)
    except (ValueError, OverflowError, TypeError):
        return None


def _expires_at(asked_at: datetime | None) -> datetime | None:
    """Expiry of an ask, or ``None`` (never) when there is none to compute.

    Past ``datetime.max`` (an ask stamped in year 9999) the answer window
    never ends within the calendar: reported as no expiry.
    """
    if asked_at is None:
        return None
    try:
        return asked_at + timedelta(seconds=ASK_USER_ANSWER_MAX_AGE_S)
    except OverflowError:
        return None


def has_ask_user_call(messages: list[dict[str, Any]]) -> bool:
    """Cheap pre-check: whether any assistant row requested ``ask_user``."""
    for message in messages:
        if message.get("role") != "assistant":
            continue
        for tool_call in _assistant_tool_calls(message):
            if _tool_call_name(tool_call) == ASK_USER_TOOL_NAME:
                return True
    return False


def build_ask_ledger(
    messages: list[dict[str, Any]],
    history: list[dict[str, Any]],
    *,
    answer_held: bool = False,
) -> dict[str, Any]:
    """Scan the transcript into ask facts.

    ``messages`` is the whole stored transcript (``Session.messages``);
    ``history`` is the replay window the runtime answers from
    (``Session.get_history()``), exactly what ``_detect_ask_user_resume``
    reads.

    ``answer_held`` is :func:`answer_held` for the session: a turn or a
    recovery decision is pending, so a reply sent now is not an answer
    (:func:`ask_answer_target`). The fact is recorded only when it holds back
    a call a reply would otherwise answer, so ordinary turns in a chat with
    old asks change nothing here.
    """
    in_window: set[str] = set()
    for message in history:
        if message.get("role") != "assistant":
            continue
        for tool_call in _assistant_tool_calls(message):
            call_id = tool_call.get("id")
            if isinstance(call_id, str) and _tool_call_name(tool_call) == ASK_USER_TOOL_NAME:
                in_window.add(call_id)

    pending_call_id = pending_ask_user_id(history)

    # Each ask is paired with the first result for its id that comes after it
    # (a model can reuse a call id: ask(q), answer(q), ask(q) leaves the second
    # ask open). One entry per call id is kept: the latest ask with that id,
    # which is also the one the resume path reads.
    asks: dict[str, dict[str, Any]] = {}
    awaiting: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    # Position of each ask, and of each summary checkpoint marker: the first
    # marker after an ask is the compaction that took it out of the window.
    positions: dict[int, int] = {}
    checkpoint_positions: list[int] = []
    checkpoint_stamps: list[Any] = []
    for index, message in enumerate(messages):
        if is_summary_checkpoint(message):
            checkpoint_positions.append(index)
            checkpoint_stamps.append(message.get("timestamp"))
            continue
        role = message.get("role")
        if role == "tool":
            call_id = message.get("tool_call_id")
            if isinstance(call_id, str):
                for entry, _ in awaiting.pop(call_id, []):
                    _record_result(entry, message)
            continue
        if role != "assistant":
            continue
        for tool_call in _assistant_tool_calls(message):
            call_id = tool_call.get("id")
            if not isinstance(call_id, str) or _tool_call_name(tool_call) != ASK_USER_TOOL_NAME:
                continue
            turn_id = message.get("turn_id")
            asked_at = _safe_timestamp(message.get("timestamp"))
            entry: dict[str, Any] = {
                "call_id": call_id,
                "turn_id": turn_id if isinstance(turn_id, str) and turn_id else None,
                "asked_at": _iso(asked_at),
                "expires_at": _iso(_expires_at(asked_at)),
                "in_window": call_id in in_window,
            }
            asks.pop(call_id, None)
            asks[call_id] = entry
            positions[id(entry)] = index
            awaiting.setdefault(call_id, []).append((entry, tool_call))
    for pairs in awaiting.values():
        for entry, tool_call in pairs:
            entry["status"] = "open"
            if not entry["in_window"]:
                # MIT-2403: record when the question left the window, so the
                # state can say whether its answer window had ended by then.
                # Positions are ascending: one binary search per ask.
                marker = bisect.bisect_right(checkpoint_positions, positions[id(entry)])
                archived_at = (
                    _safe_timestamp(checkpoint_stamps[marker])
                    if marker < len(checkpoint_stamps)
                    else None
                )
                if archived_at is not None:
                    entry["archived_at"] = _iso(archived_at)
            arguments = _tool_call_arguments(tool_call)
            question = arguments.get("question")
            options = arguments.get("options")
            entry["question"] = question if isinstance(question, str) else ""
            entry["options"] = (
                [option for option in cast(list[object], options) if isinstance(option, str)]
                if isinstance(options, list)
                else []
            )

    ordered = list(asks.values())
    if len(ordered) > ASK_LEDGER_MAX_ASKS:
        kept = ordered[-ASK_LEDGER_MAX_ASKS:]
        if pending_call_id is not None and all(a["call_id"] != pending_call_id for a in kept):
            pending_entry = asks.get(pending_call_id)
            if pending_entry is not None:
                kept = [pending_entry, *kept[1:]]
        ordered = kept

    facts: dict[str, Any] = {
        "v": ASK_LEDGER_VERSION,
        "pending_call_id": pending_call_id,
        "asks": ordered,
    }
    if answer_held and pending_call_id is not None:
        facts["answer_held"] = True
    return facts


def _record_result(entry: dict[str, Any], row: Mapping[str, Any]) -> None:
    """Set *entry*'s outcome from the tool row that closed it."""
    if row.get(_RECOVERY_INTERRUPTED_KEY) is True:
        entry["status"] = "not_asked"
        entry["reason"] = "interrupted"
    elif isinstance(row.get(ASK_ANSWER_TURN_ID_KEY), str):
        entry["status"] = "answered"
        entry["answered_turn_id"] = row[ASK_ANSWER_TURN_ID_KEY]
        entry["answered_at"] = _iso(_safe_timestamp(row.get("timestamp")))
    elif isinstance(row.get("content"), str) and cast(str, row["content"]).startswith("Error:"):
        # Legacy rows (no answer stamp): an error result was written by the
        # registry or argument validation in the asking turn; the resume path
        # never prefixes the user's reply.
        entry["status"] = "not_asked"
        entry["reason"] = "error"
    else:
        entry["status"] = "answered"
        entry["answered_turn_id"] = None
        entry["answered_at"] = _iso(_safe_timestamp(row.get("timestamp")))


def _digest(facts: Mapping[str, Any]) -> str:
    body = {key: facts.get(key) for key in ("v", "pending_call_id", "asks")}
    if facts.get("answer_held") is True:
        # Only when set, so a ledger without it keeps its earlier digest.
        body["answer_held"] = True
    raw = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def stored_ask_ledger(value: object) -> dict[str, Any] | None:
    """*value* as a stored ledger of this version, or ``None``."""
    if not isinstance(value, dict):
        return None
    ledger = cast(dict[str, Any], value)
    if ledger.get("v") != ASK_LEDGER_VERSION or not isinstance(ledger.get("asks"), list):
        return None
    if not isinstance(ledger.get("rev"), int):
        return None
    return ledger


def _session_answerable(metadata: Mapping[str, Any]) -> bool:
    return metadata.get("shared_room") is not True


def compute_ask_facts(session: Any) -> dict[str, Any] | None:
    """Facts for a ``Session``, or ``None`` when no reply can answer anything in it.

    ``None`` for a session without any ``ask_user`` call, and for a shared
    room: every turn there is a room turn, which never answers a parked call
    (``_detect_ask_user_resume``), so a room has no open question to report.
    """
    messages = cast(list[dict[str, Any]], session.messages)
    metadata = cast(dict[str, Any], session.metadata)
    if not _session_answerable(metadata) or not has_ask_user_call(messages):
        return None
    return build_ask_ledger(
        messages,
        session.get_history(),
        answer_held=answer_held(metadata),
    )


def refresh_ask_ledger(session: Any) -> bool:
    """Recompute the session's stored ledger from its messages; True when it changed.

    Called by the session store before every full write, so every ``rev``
    change is a write. ``rev`` only moves forward: it is at least the stored
    ``rev`` + 1 and at least the current epoch milliseconds, so it keeps
    increasing across restarts and even if the key was lost.
    """
    old = stored_ask_ledger(session.ask_ledger)
    key = str(getattr(session, "key", ""))
    try:
        facts = compute_ask_facts(session)
        if facts is None:
            # Stored even when empty: a missing key then means "written by a
            # runtime without the ledger", which readers compute on demand.
            facts = build_ask_ledger([], [])
        digest = _digest(facts)
    except Exception as exc:
        # Derived data must never fail the write that called this. The record
        # is written without a ledger; readers then compute it (and fail the
        # same way, reporting nothing) rather than serve a stale one.
        logger.warning(
            "Could not compute the ask ledger for session {}: {}",
            key,
            type(exc).__name__,
        )
        if old is not None:
            _raise_rev_floor(key, cast(int, old["rev"]))
        session.ask_ledger = None
        return old is not None
    if old is not None and old.get("digest") == digest:
        return False
    old_rev = cast(int, old["rev"]) if old is not None else 0
    rev = max(old_rev + 1, _rev_floor(key) + 1, _now_ms())
    session.ask_ledger = {**facts, "rev": rev, "digest": digest}
    return True


# The last ``rev`` of a session whose ledger had to be dropped, so the next
# ledger still continues above it (in this process; after a restart the epoch
# milliseconds alone are past it).
_rev_floors: dict[str, int] = {}
_rev_floors_lock = threading.Lock()


def _raise_rev_floor(key: str, rev: int) -> None:
    with _rev_floors_lock:
        _rev_floors[key] = max(rev, _rev_floors.get(key, 0))


def _rev_floor(key: str) -> int:
    with _rev_floors_lock:
        return _rev_floors.get(key, 0)


def ask_ledger_rev(value: object) -> int | None:
    ledger = stored_ask_ledger(value)
    return cast(int, ledger["rev"]) if ledger is not None else None


# -- states ------------------------------------------------------------------


def _entry_expired(entry: Mapping[str, Any], now: datetime) -> bool:
    asked_at = _safe_timestamp(entry.get("asked_at"))
    if asked_at is None:
        return False
    try:
        return _past_age(asked_at, now=now, max_age_s=ASK_USER_ANSWER_MAX_AGE_S)
    except (OverflowError, ValueError, TypeError):
        return False


def _archived_after_expiry(entry: Mapping[str, Any]) -> bool:
    """Whether *entry* left the window after its own answer window had ended."""
    archived_at = _safe_timestamp(entry.get("archived_at"))
    expires_at = _safe_timestamp(entry.get("expires_at"))
    if archived_at is None or expires_at is None:
        return False
    try:
        return archived_at > expires_at
    except TypeError:
        return False


def holds_idle_compaction(
    ledger: Mapping[str, Any] | None,
    *,
    now: datetime | None = None,
) -> bool:
    """Whether idle compaction must leave the session alone for now (MIT-2403).

    True while the session has an open question a reply would answer (the
    ledger's ``pending_call_id``) that is still inside its own 24-hour answer
    window. Compaction would move it out of the replay window, after which a
    reply no longer answers it. ``answer_held`` does not matter: the question
    is still open and becomes ``waiting`` again once the hold ends. Older
    parked questions are not the pending call and never hold compaction.

    Nothing may hold a chat without bound, so the hold needs a finite age
    between ``-IDLE_HOLD_CLOCK_SKEW_S`` and 24 hours. A question with no
    usable ``asked_at``, with an expiry past the calendar, or stamped further
    in the future than the clock-skew tolerance (a wrong stamp, or the clock
    was corrected backwards since) does not hold compaction.
    """
    if ledger is None:
        return False
    try:
        pending = ledger.get("pending_call_id")
        if not isinstance(pending, str):
            return False
        entries = cast(list[dict[str, Any]], ledger.get("asks") or [])
        entry = next((e for e in entries if e.get("call_id") == pending), None)
        asked_at = _safe_timestamp(entry.get("asked_at")) if entry is not None else None
        if asked_at is None or _expires_at(asked_at) is None:
            return False
        age_s = ((now if now is not None else _utcnow()) - asked_at).total_seconds()
        return -IDLE_HOLD_CLOCK_SKEW_S <= age_s <= ASK_USER_ANSWER_MAX_AGE_S
    except Exception as exc:
        # Derived data: a malformed ledger leaves compaction as it was.
        logger.warning("Could not read the ask ledger for idle compaction: {}", type(exc).__name__)
        return False


def ask_state(
    ledger: Mapping[str, Any] | None,
    *,
    session_key: str | None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Project ledger facts onto the ``ask_state`` wire blob at ``now``.

    ``None`` when there is no ledger, or when the projection fails: a reader
    then reports nothing rather than something false.
    """
    if ledger is None:
        return None
    try:
        return _project_ask_state(ledger, now=now)
    except Exception as exc:
        logger.warning(
            "Could not project the ask state for session {}: {}",
            session_key,
            type(exc).__name__,
        )
        return None


def _project_ask_state(
    ledger: Mapping[str, Any],
    *,
    now: datetime | None,
) -> dict[str, Any]:
    current = now if now is not None else _utcnow()
    blob: dict[str, Any] = {
        "version": ASK_STATE_WIRE_VERSION,
        "rev": ledger.get("rev", 0),
        "as_of": current.isoformat(),
        "waiting": None,
        "asks": [],
    }
    entries = cast(list[dict[str, Any]], ledger.get("asks") or [])
    pending = ledger.get("pending_call_id")
    pending_entry = next((e for e in entries if e.get("call_id") == pending), None)
    if pending_entry is not None and _entry_expired(pending_entry, current):
        pending_mode = "expired"
    elif isinstance(pending, str) and ledger.get("answer_held") is True:
        # A turn or a recovery decision is pending (``answer_held``): a reply
        # now is not an answer, so the call it would answer is parked.
        pending_mode = "held"
    elif isinstance(pending, str):
        pending_mode = "waiting"
    else:
        pending_mode = "none"

    out: list[dict[str, Any]] = []
    for entry in entries:
        call_id = entry.get("call_id")
        item: dict[str, Any] = {
            "call_id": call_id,
            "turn_id": entry.get("turn_id"),
            "asked_at": entry.get("asked_at"),
        }
        status = entry.get("status")
        if status == "answered":
            item["state"] = "answered"
            item["answered_turn_id"] = entry.get("answered_turn_id")
            item["answered_at"] = entry.get("answered_at")
        elif status == "not_asked":
            item["state"] = "not_asked"
            item["reason"] = entry.get("reason")
        elif call_id == pending and pending_mode == "waiting":
            item["state"] = "waiting"
            item["expires_at"] = entry.get("expires_at")
            blob["waiting"] = {
                "call_id": call_id,
                "turn_id": entry.get("turn_id"),
                "question": entry.get("question", ""),
                "options": list(entry.get("options") or []),
                "asked_at": entry.get("asked_at"),
                "expires_at": entry.get("expires_at"),
            }
        elif call_id == pending and pending_mode == "expired":
            item["state"] = "expired"
            item["reason"] = "age"
        elif not entry.get("in_window"):
            # Out of the replay window: compaction archived it, or it had
            # already expired by age when compaction ran (MIT-2403: idle
            # compaction waits for a waiting question to be answered or to
            # expire, so that is how such a question leaves the window).
            item["state"] = "expired"
            item["reason"] = "age" if _archived_after_expiry(entry) else "archived"
        elif pending_mode == "expired":
            item["state"] = "expired"
            item["reason"] = "superseded"
        elif _entry_expired(entry, current):
            item["state"] = "expired"
            item["reason"] = "age"
        else:
            item["state"] = "parked"
            item["expires_at"] = entry.get("expires_at")
        out.append(item)
    blob["asks"] = out
    return blob


def pending_ask_summary(
    ledger: Mapping[str, Any] | None,
    *,
    session_key: str | None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """The ``waiting`` object of :func:`ask_state`, or ``None``."""
    blob = ask_state(ledger, session_key=session_key, now=now)
    return cast(dict[str, Any] | None, blob["waiting"]) if blob is not None else None


def ask_ledger_for_read(
    stored: object,
    load_session: Callable[[], Any | None],
) -> dict[str, Any] | None:
    """The ledger a read path serves: the stored copy, or one computed now.

    A session last written by a runtime without the ledger has no stored copy;
    it is computed from the transcript (``load_session`` loads it) without
    writing anything. The next save stores it.
    """
    ledger = stored_ask_ledger(stored)
    if ledger is not None:
        return ledger
    try:
        session = load_session()
        if session is None:
            return None
        facts = compute_ask_facts(session) or build_ask_ledger([], [])
        return {**facts, "rev": 0, "digest": _digest(facts)}
    except Exception as exc:
        # Reports nothing (the reader omits ask_state) rather than fail.
        logger.warning("Could not compute the ask ledger on read: {}", type(exc).__name__)
        return None


def pending_only_ledger(ledger: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The part of a ledger that decides ``waiting``: kept by the list index.

    :func:`ask_state` over this returns the same ``waiting`` as over the full
    ledger (the other asks never affect it), at a fraction of the size.
    """
    if ledger is None:
        return None
    pending = ledger.get("pending_call_id")
    entries = cast(list[dict[str, Any]], ledger.get("asks") or [])
    kept: dict[str, Any] = {
        "v": ledger.get("v"),
        "rev": ledger.get("rev", 0),
        "pending_call_id": pending,
        "asks": [entry for entry in entries if entry.get("call_id") == pending],
    }
    if ledger.get("answer_held") is True:
        kept["answer_held"] = True
    return kept
