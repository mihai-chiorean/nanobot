"""Recorded table: which parked ``ask_user`` call a plain reply answers (MIT-2368).

``AgentLoop._detect_ask_user_resume`` decides which parked question a user
message answers. MIT-2368 moves the session-level half of that decision into
the ask ledger (``nanobot/session/ask_ledger.py``) so that what the app is told
("this question is waiting") and what the runtime does cannot disagree.

The expected values below were RECORDED by running this table against the
code before that refactor (base commit f3ec8ce8): they describe the
behaviour as it was, bugs included (the cron row: MIT-2368 B1). The refactor
must keep every row. Do not edit an expected value to make a change pass.

All sessions, ids and texts are invented.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from nanobot.agent.loop import AgentLoop, TurnKind
from nanobot.bus.events import InboundMessage
from nanobot.session.manager import Session, SessionPolicy
from nanobot.session.summary import SUMMARY_CONTINUATION_TEXT
from nanobot.session.history_visibility import HIDDEN_HISTORY_META


def _ts(hours_ago: float) -> str:
    # The session writer stamps naive local time (``Session.add_message``).
    return (datetime.now() - timedelta(hours=hours_ago)).isoformat()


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
        # MIT-2368 B1: a session-bound cron turn is USER kind and consumes the
        # parked question. Recorded as-is; the fix will change this row.
        "cron_turn_consumes_b1",
        [_user("go", 2), _ask_row(1, _call("call_a"))],
        "call_a",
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
]


class _LoopStub:
    _shared_room_turn = staticmethod(AgentLoop._shared_room_turn)


def _context(row: Row) -> SimpleNamespace:
    session = Session(
        key="websocket:table",
        messages=[dict(m) for m in row.messages],
        policy=SessionPolicy(persist=row.persist),
    )
    session.last_archived = row.last_archived
    msg = InboundMessage(
        channel="websocket",
        sender_id="user",
        chat_id="table",
        content=row.content,
        metadata=dict(row.metadata),
    )
    return SimpleNamespace(
        kind=row.kind,
        ephemeral=row.ephemeral,
        session=session,
        msg=msg,
        history=session.get_history(),
    )


def detect(row: Row) -> str | None:
    return AgentLoop._detect_ask_user_resume(_LoopStub(), _context(row))  # type: ignore[arg-type]


@pytest.mark.parametrize("row", ROWS, ids=[row.name for row in ROWS])
def test_resume_detection_recorded_table(row: Row) -> None:
    assert detect(row) == row.expected
