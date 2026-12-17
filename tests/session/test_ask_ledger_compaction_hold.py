"""Ask ledger rules behind MIT-2403 (a waiting question survives idle compaction).

Which question holds idle compaction, and the reason a question that left the
replay window reports. All sessions, ids and questions are invented.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from nanobot.session import ask_ledger
from nanobot.session.ask_ledger import ask_state, compute_ask_facts
from nanobot.session.history_visibility import HIDDEN_HISTORY_META
from nanobot.session.manager import Session
from nanobot.session.summary import SUMMARY_CONTINUATION_TEXT

NOW = datetime(2030, 1, 2, 12, 0, tzinfo=timezone.utc)


def _at(hours_ago: float) -> str:
    return (NOW - timedelta(hours=hours_ago)).isoformat()


def _asked_row(call_id: str, hours_ago: float | None) -> dict[str, Any]:
    row: dict[str, Any] = {
        "role": "assistant",
        "content": "",
        "tool_calls": [{
            "id": call_id,
            "type": "function",
            "function": {"name": "ask_user", "arguments": '{"question": "Which one?"}'},
        }],
    }
    if hours_ago is not None:
        row["timestamp"] = _at(hours_ago)
    return row


def _checkpoint(hours_ago: float) -> dict[str, Any]:
    return {
        "role": "user",
        "content": SUMMARY_CONTINUATION_TEXT,
        HIDDEN_HISTORY_META: True,
        "timestamp": _at(hours_ago),
    }


def _ledger(messages: list[dict[str, Any]], *, last_archived: int = 0, **metadata: Any) -> dict[str, Any]:
    session = Session(key="websocket:invented", messages=messages, metadata=dict(metadata))
    session.last_archived = last_archived
    facts = compute_ask_facts(session)
    assert facts is not None
    return facts


@pytest.mark.parametrize(
    ("compacted_hours_ago", "reason"),
    [(1, "age"), (20, "archived")],
    ids=["after-expiry", "before-expiry"],
)
def test_archived_question_reason_says_which_came_first(compacted_hours_ago: float, reason: str) -> None:
    """Asked 30 h ago, so its window ended 6 h ago; compaction before or after."""
    ledger = _ledger(
        [{"role": "user", "content": "go", "timestamp": _at(31)}, _asked_row("call_q", 30), _checkpoint(compacted_hours_ago)],
        last_archived=2,
    )
    blob = ask_state(ledger, session_key="websocket:invented", now=NOW)
    assert blob is not None
    (item,) = blob["asks"]
    assert (item["state"], item["reason"]) == ("expired", reason)


def test_waiting_question_holds_compaction_until_its_window_ends() -> None:
    ledger = _ledger([{"role": "user", "content": "go", "timestamp": _at(2)}, _asked_row("call_q", 1)])
    assert ask_ledger.holds_idle_compaction(ledger, now=NOW)
    assert ask_ledger.holds_idle_compaction(ledger, now=NOW + timedelta(hours=22, minutes=59))
    assert not ask_ledger.holds_idle_compaction(ledger, now=NOW + timedelta(hours=23, minutes=1))


def test_held_answer_still_holds_compaction() -> None:
    """A pending turn or recovery decision only delays the answer (decision a)."""
    ledger = _ledger(
        [{"role": "user", "content": "go", "timestamp": _at(2)}, _asked_row("call_q", 1)],
        pending_user_turn=True,
    )
    assert ledger.get("answer_held") is True
    assert ask_ledger.holds_idle_compaction(ledger, now=NOW)


def test_only_the_pending_question_holds_compaction() -> None:
    """An older parked question is not what a reply answers; once the newest
    is answered the older one becomes pending, still bounded by its own window."""
    parked_and_answered = _ledger([
        {"role": "user", "content": "go", "timestamp": _at(30)},
        _asked_row("call_old", 25),
        {"role": "user", "content": "again", "timestamp": _at(2)},
        _asked_row("call_new", 1),
        {"role": "tool", "tool_call_id": "call_new", "name": "ask_user", "content": "Blue", "timestamp": _at(0.5)},
    ])
    assert parked_and_answered["pending_call_id"] == "call_old"
    assert not ask_ledger.holds_idle_compaction(parked_and_answered, now=NOW)


def test_question_without_a_time_never_holds_compaction() -> None:
    ledger = _ledger([{"role": "user", "content": "go"}, _asked_row("call_q", None)])
    assert ledger["pending_call_id"] == "call_q"
    assert not ask_ledger.holds_idle_compaction(ledger, now=NOW)


def test_shared_room_and_missing_ledger_do_not_hold_compaction() -> None:
    session = Session(
        key="websocket:room",
        messages=[{"role": "user", "content": "go", "timestamp": _at(2)}, _asked_row("call_q", 1)],
        metadata={"shared_room": True},
    )
    assert compute_ask_facts(session) is None
    assert not ask_ledger.holds_idle_compaction(None, now=NOW)
