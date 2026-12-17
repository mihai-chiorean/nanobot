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


# -- review fixes: bounded hold, linear archived_at ---------------------------


def _ledger_asked_at(stamp: str) -> dict[str, Any]:
    row = _asked_row("call_q", None)
    row["timestamp"] = stamp
    return _ledger([{"role": "user", "content": "go", "timestamp": _at(1)}, row])


@pytest.mark.parametrize(
    "stamp",
    [
        "9999-12-31T00:00:00+00:00",  # far future: a negative age is never "expired"
        "9999-12-31T23:59:59+00:00",  # expiry overflows the calendar
        (NOW + timedelta(minutes=10)).isoformat(),  # beyond the clock-skew tolerance
    ],
    ids=["far-future", "expiry-overflow", "beyond-skew"],
)
def test_future_stamped_question_does_not_hold_compaction(stamp: str) -> None:
    ledger = _ledger_asked_at(stamp)
    assert ledger["pending_call_id"] == "call_q"
    assert not ask_ledger.holds_idle_compaction(ledger, now=NOW)


def test_question_stamped_slightly_in_the_future_still_holds() -> None:
    """Within the clock-skew tolerance a fresh question still holds compaction."""
    ledger = _ledger_asked_at((NOW + timedelta(minutes=2)).isoformat())
    assert ask_ledger.holds_idle_compaction(ledger, now=NOW)


def test_clock_moved_back_after_the_ask_does_not_hold_forever() -> None:
    """Asked at NOW, then the clock is corrected an hour back: no hold."""
    ledger = _ledger_asked_at(NOW.isoformat())
    assert not ask_ledger.holds_idle_compaction(ledger, now=NOW - timedelta(hours=1))


def test_each_archived_question_gets_the_first_checkpoint_after_it() -> None:
    messages = [
        {"role": "user", "content": "go", "timestamp": _at(50)},
        _asked_row("call_a", 49),
        _asked_row("call_b", 48),
        _checkpoint(40),
        _asked_row("call_c", 39),
        {"role": "tool", "tool_call_id": "call_c", "name": "ask_user", "content": "Blue", "timestamp": _at(38)},
        _asked_row("call_d", 37),
        _checkpoint(30),
        _checkpoint(20),
        _asked_row("call_e", 19),
        _checkpoint(10),
        {"role": "user", "content": "later", "timestamp": _at(2)},
        _asked_row("call_f", 1),
    ]
    ledger = _ledger(messages, last_archived=10)
    entries = {entry["call_id"]: entry for entry in ledger["asks"]}
    assert entries["call_a"]["archived_at"] == _at(40)
    assert entries["call_b"]["archived_at"] == _at(40)
    assert "archived_at" not in entries["call_c"]  # answered
    assert entries["call_d"]["archived_at"] == _at(30)
    assert entries["call_e"]["archived_at"] == _at(10)
    assert "archived_at" not in entries["call_f"]  # still in the window


def _ledger_line_events(pairs: int) -> int:
    """Lines executed in the ledger module building facts for *pairs* archived asks."""
    import sys

    messages: list[dict[str, Any]] = [{"role": "user", "content": "go", "timestamp": _at(500)}]
    for index in range(pairs):
        messages.append(_asked_row(f"call_{index}", 400 - index * 0.1))
        messages.append(_checkpoint(400 - index * 0.1 - 0.05))
    history: list[dict[str, Any]] = []
    filename = ask_ledger.__file__
    count = 0

    def tracer(frame, event, arg):  # noqa: ANN001
        nonlocal count
        if frame.f_code.co_filename != filename:
            return None
        if event == "line":
            count += 1
        return tracer

    sys.settrace(tracer)
    try:
        ask_ledger.build_ask_ledger(messages, history)
    finally:
        sys.settrace(None)
    return count


def test_archived_at_work_grows_linearly_with_history() -> None:
    """Deterministic work count (executed lines), not wall time."""
    small = _ledger_line_events(100)
    large = _ledger_line_events(400)
    # Linear work quadruples; the old nested search grew about 16-fold here.
    assert large <= small * 5, (small, large)
