"""Recorded table: which parked ``ask_user`` call a plain reply answers (MIT-2368).

``AgentLoop._detect_ask_user_resume`` decides which parked question a user
message answers. MIT-2368 moves the session-level half of that decision into
the ask ledger (``nanobot/session/ask_ledger.py``) so that what the app is told
("this question is waiting") and what the runtime does cannot disagree.

The expected values below were RECORDED by running this table against the
code before that refactor (base commit f3ec8ce8): they describe the
behaviour as it was, bugs included (the cron row: MIT-2368 B1, since fixed
by MIT-2369, which changed that row and the non-user producer rows; the naive
edge-of-range timestamps, where the detector itself raises: B5). The rows
under "added in review" were recorded the same way, on the same base commit.
The refactor must keep every row. Do not edit an expected value to make a change pass.

The rows under "producers of USER-kind turns" (MIT-2369) were recorded the
same way, on base commit 9e6c75cc: one row per producer that reaches the
detector as a USER-kind turn, so a fix shows exactly which decisions move.

All sessions, ids and texts are invented.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Literal

import pytest

from nanobot.agent.loop import AgentLoop, TurnKind
from nanobot.bus.events import InboundMessage
from nanobot.session.history_visibility import HIDDEN_HISTORY_META
from nanobot.session.manager import Session, SessionPolicy
from nanobot.session.summary import SUMMARY_CONTINUATION_TEXT

# One instant for the whole table. Row timestamps are built from it at
# import, and ``detect`` (and the ledger parity test) read the clock frozen
# at it, so a row's age never depends on how long the run takes.
TABLE_NOW = datetime.now()
TABLE_NOW_UTC = TABLE_NOW.astimezone(timezone.utc)


def _ts(hours_ago: float) -> str:
    # The session writer stamps naive local time (``Session.add_message``).
    return (TABLE_NOW - timedelta(hours=hours_ago)).isoformat()


@contextmanager
def table_clock() -> Iterator[None]:
    """Freeze the ask-expiry clock (``ask_ledger._utcnow``) at ``TABLE_NOW``."""
    from nanobot.session import ask_ledger

    before = ask_ledger._utcnow
    ask_ledger._utcnow = lambda: TABLE_NOW_UTC  # type: ignore[assignment]
    try:
        yield
    finally:
        ask_ledger._utcnow = before  # type: ignore[assignment]


def _user(text: str, hours_ago: float, **extra: Any) -> dict[str, Any]:
    return {"role": "user", "content": text, "timestamp": _ts(hours_ago), **extra}


def _call(call_id: str, name: str = "ask_user", question: str = "Which one?") -> dict[str, Any]:
    args: dict[str, Any] = (
        {"question": question, "options": ["Left", "Right"]} if name == "ask_user" else {"cmd": "ls"}
    )
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


def _ask_row(hours_ago: float | None, *calls: dict[str, Any], **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {"role": "assistant", "content": "", "tool_calls": list(calls), **extra}
    if hours_ago is not None:
        row["timestamp"] = _ts(hours_ago)
    return row


def _tool(call_id: str, content: str, hours_ago: float, *, name: str = "ask_user", **extra: Any) -> dict[str, Any]:
    return {
        "role": "tool",
        "tool_call_id": call_id,
        "name": name,
        "content": content,
        "timestamp": _ts(hours_ago),
        **extra,
    }


def _reply(text: str, hours_ago: float) -> dict[str, Any]:
    return {"role": "assistant", "content": text, "timestamp": _ts(hours_ago)}


@dataclass
class Row:
    name: str
    messages: list[dict[str, Any]]
    expected: str | None
    content: str = "my answer"
    kind: TurnKind = TurnKind.USER
    metadata: dict[str, Any] = field(default_factory=dict)
    ephemeral: bool = False
    persist: bool = True
    last_archived: int = 0
    # Naive timestamps are read as local time: rows that depend on it pin it.
    tz: str | None = None
    channel: str = "websocket"
    sender_id: str = "user"
    input_role: Literal["user", "system"] | None = None
    # The turn closed an earlier turn still pending on disk (MIT-2369).
    answer_held_at_arrival: bool = False
    # Session metadata at the time the reply is routed (MIT-2369).
    session_metadata: dict[str, Any] = field(default_factory=dict)
    # Image paths sent with the reply (MIT-2377).
    media: list[str] = field(default_factory=list)


# What ``detect`` returns when the detector itself raises (recorded as-is).
# No row records a raise since MIT-2374: an edge-of-range stamp no longer
# makes the resume detector raise (it is read via _safe_timestamp), but the
# sentinel stays for any future detector that can raise.
RAISES_VALUE_ERROR = "<raises ValueError>"

_ANSWERED_THEN_REASKED = [
    _user("go", 4),
    _ask_row(3, _call("call_q")),
    _tool("call_q", "Left", 2.5),
    _reply("ok", 2.5),
    _user("again", 2),
]


def _archive(hours_ago: float) -> dict[str, Any]:
    return {
        "role": "user",
        "content": SUMMARY_CONTINUATION_TEXT,
        HIDDEN_HISTORY_META: True,
        "timestamp": _ts(hours_ago),
    }


ROWS: list[Row] = [
    Row("no_ask", [_user("hi", 2), _reply("hello", 2)], None),
    Row("single_fresh", [_user("go", 2), _ask_row(1, _call("call_a"))], "call_a"),
    Row("single_expired", [_user("go", 26), _ask_row(25, _call("call_a"))], None),
    Row("single_just_under_24h", [_user("go", 24), _ask_row(23.9, _call("call_a"))], "call_a"),
    Row("single_missing_timestamp", [_user("go", 30), _ask_row(None, _call("call_a"))], "call_a"),
    Row(
        "answered",
        [_user("go", 3), _ask_row(2, _call("call_a")), _tool("call_a", "Left", 1), _reply("ok", 1)],
        None,
    ),
    Row(
        "two_open_newest_wins",
        [_user("go", 3), _ask_row(2, _call("call_q1")), _user("sub", 1.5), _ask_row(1, _call("call_q2"))],
        "call_q2",
    ),
    Row(
        "two_open_newest_answered_older_next",
        [
            _user("go", 4),
            _ask_row(3, _call("call_q1")),
            _ask_row(2, _call("call_q2")),
            _tool("call_q2", "x", 1),
            _reply("ok", 1),
        ],
        "call_q1",
    ),
    Row(
        "newest_expired_blocks_older",
        [_user("go", 30), _ask_row(28, _call("call_q1")), _ask_row(26, _call("call_q2"))],
        None,
    ),
    Row(
        "newest_fresh_older_expired",
        [_user("go", 30), _ask_row(28, _call("call_q1")), _user("img", 2), _ask_row(1, _call("call_q2"))],
        "call_q2",
    ),
    Row(
        "older_expired_after_newest_answered",
        [
            _user("go", 30),
            _ask_row(28, _call("call_q1")),
            _user("img", 3),
            _ask_row(2, _call("call_q2")),
            _tool("call_q2", "y", 1),
            _reply("ok", 1),
        ],
        None,
    ),
    Row(
        "archived_before_boundary",
        [
            _user("go", 3),
            _ask_row(2, _call("call_a")),
            {
                "role": "user",
                "content": SUMMARY_CONTINUATION_TEXT,
                HIDDEN_HISTORY_META: True,
                "timestamp": _ts(1),
            },
            _user("later", 0.5),
            _reply("ok", 0.5),
        ],
        None,
        last_archived=2,
    ),
    Row(
        "interrupted_by_stop",
        [
            _user("go", 3),
            _ask_row(2, _call("call_exec", "exec"), _call("call_a")),
            _tool("call_exec", "Error: Task interrupted before this tool finished.", 2, name="exec", _recovery_interrupted=True),
            _tool("call_a", "Error: Task interrupted before this tool finished.", 2, _recovery_interrupted=True),
        ],
        None,
    ),
    Row(
        "registry_error_row",
        [
            _user("go", 3),
            _ask_row(2, _call("call_a")),
            _tool("call_a", "Error: Tool 'ask_user' is unavailable in a scheduled run", 2),
            _reply("assumed", 2),
        ],
        None,
    ),
    Row(
        "ask_after_answered_exec_in_same_batch",
        [
            _user("go", 3),
            _ask_row(2, _call("call_exec", "exec"), _call("call_a")),
            _tool("call_exec", "listing", 2, name="exec"),
        ],
        "call_a",
    ),
    Row(
        "command_rows_between",
        [
            _user("go", 3),
            _ask_row(2, _call("call_a")),
            _user("/help", 1, _command=True),
            {"role": "assistant", "content": "help text", "_command": True, "timestamp": _ts(1)},
        ],
        "call_a",
    ),
    Row(
        "captionless_image_turn_between",
        [
            _user("go", 3),
            _ask_row(2, _call("call_a")),
            _user("", 1, media=["/tmp/x.png"]),
            _reply("nice picture", 1),
        ],
        "call_a",
    ),
    Row("blank_reply", [_user("go", 2), _ask_row(1, _call("call_a"))], None, content="   "),
    Row(
        # MIT-2377: a photo sent without a caption answers the question
        # (recorded None on base 3e454634, when only text could answer).
        "captionless_image_reply",
        [_user("go", 2), _ask_row(1, _call("call_a"))],
        "call_a",
        content="",
        media=["/invented/answer.png"],
    ),
    Row(
        "system_turn",
        [_user("go", 2), _ask_row(1, _call("call_a"))],
        None,
        kind=TurnKind.SYSTEM,
    ),
    Row(
        "shared_room_turn",
        [_user("go", 2), _ask_row(1, _call("call_a"))],
        None,
        metadata={"shared_room": True},
    ),
    Row(
        "internal_continuation",
        [_user("go", 2), _ask_row(1, _call("call_a"))],
        None,
        metadata={"_internal_continuation": True},
    ),
    Row("ephemeral", [_user("go", 2), _ask_row(1, _call("call_a"))], None, ephemeral=True),
    Row("not_persisted", [_user("go", 2), _ask_row(1, _call("call_a"))], None, persist=False),
    Row(
        # MIT-2368 B1: a session-bound cron turn is USER kind and consumed the
        # parked question (recorded "call_a"). Fixed in MIT-2369.
        "cron_turn_consumes_b1",
        [_user("go", 2), _ask_row(1, _call("call_a"))],
        None,
        content="Reminder: water the plants",
        metadata={"_cron_trigger": {"job_id": "job_1", "run_id": "run_1"}},
    ),
    Row(
        "non_ask_open_call_is_ignored",
        [_user("go", 2), _ask_row(1, _call("call_exec", "exec"))],
        None,
    ),
    Row(
        "assistant_after_open_ask_system_delivery",
        [_user("go", 3), _ask_row(2, _call("call_a")), _reply("reminder delivered", 1)],
        "call_a",
    ),
    # -- added in review: a call id the model reuses --------------------------
    Row("reused_id_reasked", [*_ANSWERED_THEN_REASKED, _ask_row(1, _call("call_q"))], "call_q"),
    Row(
        "reused_id_reasked_and_answered",
        [*_ANSWERED_THEN_REASKED, _ask_row(1.5, _call("call_q")), _tool("call_q", "Right", 1), _reply("ok", 1)],
        None,
    ),
    Row(
        "reused_id_three_times",
        [
            *_ANSWERED_THEN_REASKED,
            _ask_row(1.5, _call("call_q")),
            _tool("call_q", "Right", 1.4),
            _user("once more", 1.2),
            _ask_row(1, _call("call_q")),
        ],
        "call_q",
    ),
    Row(
        "reused_id_reasked_then_archived",
        [*_ANSWERED_THEN_REASKED, _ask_row(1.5, _call("call_q")), _archive(1), _user("later", 0.5), _reply("ok", 0.5)],
        None,
        last_archived=6,
    ),
    Row(
        "reused_id_first_ask_old_reask_fresh",
        [
            _user("go", 40),
            _ask_row(30, _call("call_q")),
            _tool("call_q", "Left", 29),
            _user("again", 2),
            _ask_row(1, _call("call_q")),
        ],
        "call_q",
    ),
    Row(
        "reused_id_reask_expired",
        [
            _user("go", 40),
            _ask_row(30, _call("call_q")),
            _tool("call_q", "Left", 29),
            _user("again", 27),
            _ask_row(26, _call("call_q")),
        ],
        None,
    ),
    Row(
        "reused_id_two_open_without_answer",
        [_user("go", 3), _ask_row(2, _call("call_q")), _user("sub", 1.5), _ask_row(1, _call("call_q"))],
        "call_q",
    ),
    # -- added in review: timestamps outside what the writer produces ---------
    Row("ts_far_future_aware", [_user("go", 2), _ask_row(None, _call("call_a"), timestamp="9999-12-31T00:00:00+00:00")], "call_a"),
    Row("ts_far_future_end_aware", [_user("go", 2), _ask_row(None, _call("call_a"), timestamp="9999-12-31T23:59:59+00:00")], "call_a"),
    Row(
        "ts_far_future_naive_utc_host",
        [_user("go", 2), _ask_row(None, _call("call_a"), timestamp="9999-12-31T23:59:59")],
        "call_a",
        tz="UTC",
    ),
    Row(
        "ts_far_future_naive_west_host",
        [_user("go", 2), _ask_row(None, _call("call_a"), timestamp="9999-12-31T23:59:59")],
        "call_a",
        tz="America/Los_Angeles",
    ),
    Row("ts_year_one_aware", [_user("go", 2), _ask_row(None, _call("call_a"), timestamp="0001-01-01T00:00:00+00:00")], None),
    Row(
        "ts_year_one_naive_west_host",
        [_user("go", 2), _ask_row(None, _call("call_a"), timestamp="0001-01-01T00:00:00")],
        "call_a",
        tz="America/Los_Angeles",
    ),
    Row(
        "ts_year_one_naive_east_host",
        [_user("go", 2), _ask_row(None, _call("call_a"), timestamp="0001-01-01T00:00:00")],
        "call_a",
        tz="Asia/Tokyo",
    ),
    Row("ts_garbage_string", [_user("go", 2), _ask_row(None, _call("call_a"), timestamp="not-a-date")], "call_a"),
    Row("ts_empty_string", [_user("go", 2), _ask_row(None, _call("call_a"), timestamp="")], "call_a"),
    Row("ts_integer", [_user("go", 2), _ask_row(None, _call("call_a"), timestamp=1_700_000_000)], "call_a"),
    Row("ts_float", [_user("go", 2), _ask_row(None, _call("call_a"), timestamp=1.5)], "call_a"),
    Row("ts_null", [_user("go", 2), _ask_row(None, _call("call_a"), timestamp=None)], "call_a"),
    Row("ts_list", [_user("go", 2), _ask_row(None, _call("call_a"), timestamp=["x"])], "call_a"),
    Row(
        "ts_far_future_on_an_old_answered_ask",
        [
            _user("go", 4),
            _ask_row(None, _call("call_old"), timestamp="9999-12-31T00:00:00+00:00"),
            _tool("call_old", "Left", 3),
            _user("next", 2),
            _ask_row(1, _call("call_a")),
        ],
        "call_a",
    ),
    # -- producers of USER-kind turns (MIT-2369), recorded on 9e6c75cc -------
    # Typed by the user: these must keep answering.
    Row(
        "producer_chat_channel_adapter",
        [_user("go", 2), _ask_row(1, _call("call_a"))],
        "call_a",
        channel="telegram",
    ),
    Row("producer_cli", [_user("go", 2), _ask_row(1, _call("call_a"))], "call_a", channel="cli"),
    Row("producer_api", [_user("go", 2), _ask_row(1, _call("call_a"))], "call_a", channel="api"),
    Row(
        "producer_followup_requeued_after_restart",
        [_user("go", 2), _ask_row(1, _call("call_a"))],
        "call_a",
        metadata={"_recovery_followup_id": "fu_1"},
    ),
    Row(
        "producer_background_work_reply",
        [_user("go", 2), _ask_row(1, _call("call_a"))],
        "call_a",
        metadata={"work_task_id": "work_1", "work_mode": "background"},
    ),
    # Not typed by the user: recorded "call_a", None since the MIT-2369 fix.
    Row(
        "producer_local_trigger",
        [_user("go", 2), _ask_row(1, _call("call_a"))],
        None,
        content="Invented trigger payload",
        sender_id="trigger-sender",
        metadata={"_local_trigger": {"trigger_id": "trg_1", "delivery_id": "dlv_1"}},
    ),
    Row(
        "producer_scheduled_work",
        [_user("go", 2), _ask_row(1, _call("call_a"))],
        None,
        content="Invented stored instruction",
        metadata={"work_task_id": "work_1", "work_mode": "scheduled", "cron_job_id": "job_1"},
    ),
    Row(
        "producer_session_message",
        [_user("go", 2), _ask_row(1, _call("call_a"))],
        None,
        content="Invented note from another session",
        channel="system",
        sender_id="session",
        input_role="user",
        metadata={
            "_session_message": {
                "message_id": "msg_1",
                "created_at_ms": 1,
                "expect_reply": False,
                "source_handle": "other",
                "source_session_key": "websocket:other",
                "target_session_key": "websocket:table",
            }
        },
    ),
    Row(
        "producer_session_reply_timeout",
        [_user("go", 2), _ask_row(1, _call("call_a"))],
        None,
        content="No reply from @other after 60 seconds.",
        channel="system",
        sender_id="session_timeout",
        input_role="user",
    ),
    Row(
        # The heartbeat job runs in its own ``heartbeat`` session through
        # ``process_direct``; nobody can type into that session. Recorded with
        # the marker the heartbeat producer stamps (``_heartbeat_turn``).
        # Recorded "call_a"; None since the heartbeat fix.
        "producer_heartbeat",
        [_user("go", 2), _ask_row(1, _call("call_a"))],
        None,
        content="You are executing periodic heartbeat tasks.",
        metadata={"_heartbeat_turn": True},
    ),
    Row(
        # MIT-2369: the reply arrived while a turn or a recovery decision was
        # pending (``ask_ledger.answer_held``); by the time its own turn is
        # built, that turn was closed or the recovery superseded. The ledger
        # reported no question waiting when it arrived, so it is no answer.
        "reply_arrived_while_answer_held",
        [_user("go", 2), _ask_row(1, _call("call_a"))],
        None,
        answer_held_at_arrival=True,
    ),
    Row(
        # The session still has a turn pending when the reply is routed.
        "session_turn_pending",
        [_user("go", 2), _ask_row(1, _call("call_a"))],
        None,
        session_metadata={"pending_user_turn": True},
    ),
    Row(
        # A WebUI recovery decision is pending (Continue or Dismiss not chosen).
        "session_recovery_decision_pending",
        [_user("go", 2), _ask_row(1, _call("call_a"))],
        None,
        session_metadata={"webui_recovery": {"status": "awaiting_user", "recovery_id": "rec_1"}},
    ),
    Row(
        # A Continue run is going on.
        "session_recovery_resuming",
        [_user("go", 2), _ask_row(1, _call("call_a"))],
        None,
        session_metadata={"webui_recovery": {"status": "resuming", "recovery_id": "rec_1"}},
    ),
    Row(
        # The decision was taken (Continue finished, Dismiss, or superseded).
        "session_recovery_settled",
        [_user("go", 2), _ask_row(1, _call("call_a"))],
        "call_a",
        session_metadata={"webui_recovery": {"status": "recovered", "recovery_id": "rec_1"}},
    ),
]


class _LoopStub:
    _shared_room_turn = staticmethod(AgentLoop._shared_room_turn)


def _context(row: Row) -> SimpleNamespace:
    session = Session(
        key="websocket:table",
        messages=[dict(m) for m in row.messages],
        policy=SessionPolicy(persist=row.persist),
    )
    session.metadata.update(row.session_metadata)
    session.last_archived = row.last_archived
    msg = InboundMessage(
        channel=row.channel,
        sender_id=row.sender_id,
        chat_id="table",
        content=row.content,
        metadata=dict(row.metadata),
        input_role=row.input_role,
        media=list(row.media),
    )
    return SimpleNamespace(
        kind=row.kind,
        ephemeral=row.ephemeral,
        session=session,
        msg=msg,
        history=session.get_history(),
        answer_held_at_arrival=row.answer_held_at_arrival,
    )


@contextmanager
def local_timezone(tz: str | None) -> Iterator[None]:
    """Pin the process's local timezone (naive timestamps are read in it)."""
    if tz is None:
        yield
        return
    before = os.environ.get("TZ")
    os.environ["TZ"] = tz
    time.tzset()
    try:
        yield
    finally:
        if before is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = before
        time.tzset()


def detect(row: Row) -> str | None:
    with table_clock(), local_timezone(row.tz):
        try:
            return AgentLoop._detect_ask_user_resume(_LoopStub(), _context(row))  # type: ignore[arg-type]
        except ValueError:
            return RAISES_VALUE_ERROR


@pytest.mark.parametrize("row", ROWS, ids=[row.name for row in ROWS])
def test_resume_detection_recorded_table(row: Row) -> None:
    assert detect(row) == row.expected
