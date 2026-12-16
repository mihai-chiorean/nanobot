"""The ``ask_user`` ledger: which parked question a plain reply answers (MIT-2368).

``ask_user`` parks a turn until the user answers. Which parked call the next
plain reply answers is decided here, once, for two consumers:

* the runtime (``AgentLoop._detect_ask_user_resume``), which routes the reply
  into that call's tool result, and
* clients, which are told the same answer (``ask_state``) instead of guessing
  it from transcript rows.

Both read the same facts through the same functions, so what a client shows
("waiting for your answer") and what the runtime does cannot disagree.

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

import hashlib
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, cast

ASK_USER_TOOL_NAME = "ask_user"

# A parked ``ask_user`` is only answerable while it is the live tail of the
# conversation. MIT-1029 asks "what happens when the user never answers": an
# abandoned question must not be silently resolved by whichever unrelated
# message happens to arrive days later -- that message is a fresh request, and
# the stale question is left for the history/compaction path to expire. A
# question parked longer than this is treated as abandoned and the next plain
# message starts a new turn instead of becoming the tool result.
ASK_USER_ANSWER_MAX_AGE_S = 24 * 60 * 60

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

# Outbound-message metadata naming the parked call a question frame belongs to
# (the WebSocket channel projects it as ``ask_call_id`` on the ``message``).
ASK_USER_CALL_ID_OUTBOUND_META = "_ask_user_call_id"

_RECOVERY_INTERRUPTED_KEY = "_recovery_interrupted"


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
            return True, _parse_timestamp(message.get("timestamp"))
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


def _past_age(asked_at: datetime, *, now: datetime | None, max_age_s: float) -> bool:
    base = now if now is not None else datetime.now(timezone.utc)
    return (base - asked_at).total_seconds() > max_age_s


# -- in-flight resumes ---------------------------------------------------------
#
# Between the moment a reply is accepted as an answer (turn build) and the save
# that writes its tool row (turn end), the transcript still shows the call
# open. The runtime records the accepted answer here, in this process only:
# after a crash nothing is in flight, so a stale entry can never outlive the
# turn that made it.

_active_resumes: dict[str, dict[str, str]] = {}
_active_resumes_lock = threading.Lock()


def mark_resume_active(session_key: str, call_id: str, turn_id: str) -> None:
    accepted_at = _utcnow().isoformat()
    with _active_resumes_lock:
        _active_resumes[session_key] = {
            "call_id": call_id,
            "turn_id": turn_id,
            "accepted_at": accepted_at,
        }


def clear_resume_active(session_key: str) -> bool:
    with _active_resumes_lock:
        return _active_resumes.pop(session_key, None) is not None


def active_resume(session_key: str) -> dict[str, str] | None:
    with _active_resumes_lock:
        entry = _active_resumes.get(session_key)
        return dict(entry) if entry is not None else None


# -- facts -------------------------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _expires_at(asked_at: datetime | None) -> datetime | None:
    if asked_at is None:
        return None
    return asked_at + timedelta(seconds=ASK_USER_ANSWER_MAX_AGE_S)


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
    resuming: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Scan the transcript into ask facts.

    ``messages`` is the whole stored transcript (``Session.messages``);
    ``history`` is the replay window the runtime answers from
    (``Session.get_history()``), exactly what ``_detect_ask_user_resume``
    reads. ``resuming`` is the in-flight resume for this session, if any.
    """
    tool_rows: dict[str, dict[str, Any]] = {}
    for message in messages:
        if message.get("role") != "tool":
            continue
        call_id = message.get("tool_call_id")
        if isinstance(call_id, str) and call_id not in tool_rows:
            tool_rows[call_id] = message

    in_window: set[str] = set()
    for message in history:
        if message.get("role") != "assistant":
            continue
        for tool_call in _assistant_tool_calls(message):
            call_id = tool_call.get("id")
            if isinstance(call_id, str) and _tool_call_name(tool_call) == ASK_USER_TOOL_NAME:
                in_window.add(call_id)

    pending_call_id = pending_ask_user_id(history)

    asks: dict[str, dict[str, Any]] = {}
    for message in messages:
        if message.get("role") != "assistant":
            continue
        for tool_call in _assistant_tool_calls(message):
            call_id = tool_call.get("id")
            if not isinstance(call_id, str) or _tool_call_name(tool_call) != ASK_USER_TOOL_NAME:
                continue
            turn_id = message.get("turn_id")
            asked_at = _parse_timestamp(message.get("timestamp"))
            entry: dict[str, Any] = {
                "call_id": call_id,
                "turn_id": turn_id if isinstance(turn_id, str) and turn_id else None,
                "asked_at": _iso(asked_at),
                "expires_at": _iso(_expires_at(asked_at)),
                "in_window": call_id in in_window,
            }
            row = tool_rows.get(call_id)
            if row is None:
                entry["status"] = "open"
                arguments = _tool_call_arguments(tool_call)
                question = arguments.get("question")
                options = arguments.get("options")
                entry["question"] = question if isinstance(question, str) else ""
                entry["options"] = (
                    [option for option in cast(list[object], options) if isinstance(option, str)]
                    if isinstance(options, list)
                    else []
                )
            elif row.get(_RECOVERY_INTERRUPTED_KEY) is True:
                entry["status"] = "not_asked"
                entry["reason"] = "interrupted"
            elif isinstance(row.get(ASK_ANSWER_TURN_ID_KEY), str):
                entry["status"] = "answered"
                entry["answered_turn_id"] = row[ASK_ANSWER_TURN_ID_KEY]
                entry["answered_at"] = _iso(_parse_timestamp(row.get("timestamp")))
            elif isinstance(row.get("content"), str) and row["content"].startswith("Error:"):
                # Legacy rows (no answer stamp): an error result was written by
                # the registry or argument validation in the asking turn; the
                # resume path never prefixes the user's reply.
                entry["status"] = "not_asked"
                entry["reason"] = "error"
            else:
                entry["status"] = "answered"
                entry["answered_turn_id"] = None
                entry["answered_at"] = _iso(_parse_timestamp(row.get("timestamp")))
            # The resume path reads the newest parking row for an id; so does this.
            asks.pop(call_id, None)
            asks[call_id] = entry

    ordered = list(asks.values())
    if len(ordered) > ASK_LEDGER_MAX_ASKS:
        kept = ordered[-ASK_LEDGER_MAX_ASKS:]
        if pending_call_id is not None and all(a["call_id"] != pending_call_id for a in kept):
            pending_entry = asks.get(pending_call_id)
            if pending_entry is not None:
                kept = [pending_entry, *kept[1:]]
        ordered = kept

    resuming_fact: dict[str, str] | None = None
    if (
        resuming is not None
        and pending_call_id is not None
        and resuming.get("call_id") == pending_call_id
    ):
        resuming_fact = {
            "call_id": str(resuming["call_id"]),
            "turn_id": str(resuming.get("turn_id") or ""),
            "accepted_at": str(resuming.get("accepted_at") or ""),
        }

    return {
        "v": ASK_LEDGER_VERSION,
        "pending_call_id": pending_call_id,
        "resuming": resuming_fact,
        "asks": ordered,
    }


def _digest(facts: Mapping[str, Any]) -> str:
    body = {key: facts.get(key) for key in ("v", "pending_call_id", "resuming", "asks")}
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
        resuming=active_resume(session.key),
    )


def refresh_ask_ledger(session: Any) -> bool:
    """Recompute the session's stored ledger from its messages; True when it changed.

    Called by the session store before every full write and by the runtime
    when an in-flight resume starts or ends. ``rev`` only moves forward: it is
    at least the stored ``rev`` + 1 and at least the current epoch milliseconds,
    so it keeps increasing across restarts and even if the key was lost.
    """
    old = stored_ask_ledger(session.ask_ledger)
    facts = compute_ask_facts(session)
    if facts is None:
        # Stored even when empty: a missing key then means "written by a
        # runtime without the ledger", which readers compute on demand.
        facts = build_ask_ledger([], [])
    digest = _digest(facts)
    if old is not None and old.get("digest") == digest:
        return False
    old_rev = cast(int, old["rev"]) if old is not None else 0
    rev = max(old_rev + 1, _now_ms())
    session.ask_ledger = {**facts, "rev": rev, "digest": digest}
    return True


def ask_ledger_rev(value: object) -> int | None:
    ledger = stored_ask_ledger(value)
    return cast(int, ledger["rev"]) if ledger is not None else None


# -- states ------------------------------------------------------------------


def _resume_in_flight(ledger: Mapping[str, Any], session_key: str | None) -> dict[str, str] | None:
    resuming = ledger.get("resuming")
    if not isinstance(resuming, dict) or session_key is None:
        return None
    live = active_resume(session_key)
    resuming_data = cast(dict[str, Any], resuming)
    if (
        live is None
        or live.get("call_id") != resuming_data.get("call_id")
        or live.get("turn_id") != resuming_data.get("turn_id")
    ):
        return None
    return cast(dict[str, str], resuming_data)


def _entry_expired(entry: Mapping[str, Any], now: datetime) -> bool:
    asked_at = _parse_timestamp(entry.get("asked_at"))
    if asked_at is None:
        return False
    return _past_age(asked_at, now=now, max_age_s=ASK_USER_ANSWER_MAX_AGE_S)


def resumable_ask_user_id(ledger: Mapping[str, Any], *, now: datetime | None = None) -> str | None:
    """The parked call a plain reply answers now: the resume path's decision."""
    current = now if now is not None else _utcnow()
    pending = ledger.get("pending_call_id")
    if not isinstance(pending, str):
        return None
    for entry in cast(list[dict[str, Any]], ledger.get("asks") or []):
        if entry.get("call_id") == pending:
            return None if _entry_expired(entry, current) else pending
    # Not in the (bounded) list: only possible for a ledger built from an
    # unusual transcript; fall back to "never expires", as a missing
    # timestamp does.
    return pending


def ask_state(
    ledger: Mapping[str, Any] | None,
    *,
    session_key: str | None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Project ledger facts onto the ``ask_state`` wire blob at ``now``."""
    current = now if now is not None else _utcnow()
    blob: dict[str, Any] = {
        "version": ASK_STATE_WIRE_VERSION,
        "rev": 0,
        "as_of": current.isoformat(),
        "waiting": None,
        "asks": [],
    }
    if ledger is None:
        return blob
    blob["rev"] = ledger.get("rev", 0)
    entries = cast(list[dict[str, Any]], ledger.get("asks") or [])
    pending = ledger.get("pending_call_id")
    resuming = _resume_in_flight(ledger, session_key)
    pending_entry = next((e for e in entries if e.get("call_id") == pending), None)
    if resuming is not None:
        pending_mode = "answering"
    elif pending_entry is not None and _entry_expired(pending_entry, current):
        pending_mode = "expired"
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
        elif call_id == pending and pending_mode == "answering":
            assert resuming is not None
            item["state"] = "answered"
            item["answered_turn_id"] = resuming.get("turn_id") or None
            item["answered_at"] = resuming.get("accepted_at") or None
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
        elif call_id == pending:
            item["state"] = "expired"
            item["reason"] = "age"
        elif not entry.get("in_window"):
            # Out of the replay window: compaction archived it.
            item["state"] = "expired"
            item["reason"] = "archived"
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
    return cast(dict[str, Any] | None, ask_state(ledger, session_key=session_key, now=now)["waiting"])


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
    session = load_session()
    if session is None:
        return None
    facts = compute_ask_facts(session) or build_ask_ledger([], [])
    return {**facts, "rev": 0, "digest": _digest(facts)}


def pending_only_ledger(ledger: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The part of a ledger that decides ``waiting``: kept by the list index.

    :func:`ask_state` over this returns the same ``waiting`` as over the full
    ledger (the other asks never affect it), at a fraction of the size.
    """
    if ledger is None:
        return None
    pending = ledger.get("pending_call_id")
    entries = cast(list[dict[str, Any]], ledger.get("asks") or [])
    return {
        "v": ledger.get("v"),
        "rev": ledger.get("rev", 0),
        "pending_call_id": pending,
        "resuming": ledger.get("resuming"),
        "asks": [entry for entry in entries if entry.get("call_id") == pending],
    }
