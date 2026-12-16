import json
import random

import pytest

from nanobot.agent.context_governance import ASK_USER_WAITING_CONTENT, ContextGovernor
from nanobot.session.ask_ledger import open_ask_call


def _assistant_tool_call(call_id: str) -> dict:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [{
            "id": call_id,
            "type": "function",
            "function": {"name": "exec", "arguments": "{}"},
        }],
    }


def test_drop_orphan_tool_results_drops_missing_tool_call_id() -> None:
    messages = [
        _assistant_tool_call("call_1"),
        {"role": "tool", "name": "exec", "content": "missing id"},
        {"role": "tool", "tool_call_id": "call_1", "name": "exec", "content": "ok"},
    ]

    result = ContextGovernor.drop_orphan_tool_results(messages)

    assert [m.get("tool_call_id") for m in result if m.get("role") == "tool"] == ["call_1"]


def test_drop_orphan_tool_results_drops_duplicate_tool_result() -> None:
    messages = [
        _assistant_tool_call("call_1"),
        {"role": "tool", "tool_call_id": "call_1", "name": "exec", "content": "first"},
        {"role": "tool", "tool_call_id": "call_1", "name": "exec", "content": "duplicate"},
    ]

    result = ContextGovernor.drop_orphan_tool_results(messages)

    tool_results = [m for m in result if m.get("role") == "tool"]
    assert len(tool_results) == 1
    assert tool_results[0]["content"] == "first"


# -- strict tool pairing (MIT-2369) ------------------------------------------


def assert_strict_tool_pairing(messages: list[dict]) -> None:
    """What a strict provider accepts.

    Every assistant message with tool calls is immediately followed by
    exactly one result per call id, and nothing else is a tool message.
    """
    index = 0
    while index < len(messages):
        message = messages[index]
        assert message.get("role") != "tool", f"result without its call at {index}"
        calls = [tc["id"] for tc in message.get("tool_calls") or []] if message.get("role") == "assistant" else []
        index += 1
        if not calls:
            continue
        assert len(calls) == len(set(calls)), "call id twice in one message"
        results = []
        while index < len(messages) and messages[index].get("role") == "tool":
            results.append(messages[index].get("tool_call_id"))
            index += 1
        assert sorted(results) == sorted(calls), f"results {results} for calls {calls}"


def _ask_call(call_id: str) -> dict:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [{
            "id": call_id,
            "type": "function",
            "function": {"name": "ask_user", "arguments": '{"question": "Which colour?"}'},
        }],
    }


def _answer(call_id: str, text: str) -> dict:
    return {"role": "tool", "tool_call_id": call_id, "name": "ask_user", "content": text}


def model_request_copy(messages: list[dict], *, open_ask_call_id: str | None = None) -> list[dict]:
    # The two repairs ``prepare_for_model`` applies, in its order.
    return ContextGovernor.backfill_missing_tool_results(
        ContextGovernor.drop_orphan_tool_results(messages),
        open_ask_call_id=open_ask_call_id,
    )


def _open_request(stored: list[dict]) -> tuple[list[dict], str | None]:
    """The request a turn builds over ``stored``, with the open call carried in.

    The loop decides the open call with ``open_ask_call`` from the stored
    rows (``AgentLoop._build_turn``); rows here have no timestamps, so no
    ask is expired.
    """
    open_call_id = open_ask_call(stored, stored, {})
    return model_request_copy(stored, open_ask_call_id=open_call_id), open_call_id


_GAPS = {
    "plain_answer": [],
    "reminder_between": [
        {"role": "user", "content": "Scheduled cron job triggered: invented reminder"},
        {"role": "assistant", "content": "Reminder handled."},
    ],
    "captionless_image_between": [
        {"role": "user", "content": "", "media": ["/invented/picture.png"]},
        {"role": "assistant", "content": "Nice picture."},
    ],
}



@pytest.mark.parametrize("shape", sorted(_GAPS))
def test_the_real_answer_is_carried_at_its_call(shape: str) -> None:
    """MIT-2369: no filler and no stray result; the answer stays the newest input."""
    stored = [
        {"role": "user", "content": "go"},
        _ask_call("call_a"),
        *_GAPS[shape],
        _answer("call_a", "Blue"),
    ]
    snapshot = [dict(m) for m in stored]
    request = model_request_copy(stored)
    assert_strict_tool_pairing(request)
    results = [m for m in request if m.get("role") == "tool"]
    assert results == [_answer("call_a", "Blue")]
    assert request[-2:] == [_ask_call("call_a"), _answer("call_a", "Blue")]
    assert stored == snapshot  # the stored transcript is never reordered


@pytest.mark.parametrize("shape", sorted(_GAPS))
def test_the_real_answer_is_carried_in_later_turns(shape: str) -> None:
    stored = [
        {"role": "user", "content": "go"},
        _ask_call("call_a"),
        *_GAPS[shape],
        _answer("call_a", "Blue"),
        {"role": "assistant", "content": "Blue it is."},
        {"role": "user", "content": "thanks"},
    ]
    request = model_request_copy(stored)
    assert_strict_tool_pairing(request)
    assert [m.get("content") for m in request if m.get("role") == "tool"] == ["Blue"]
    assert request[-1] == {"role": "user", "content": "thanks"}


def test_an_open_call_still_gets_the_filler_once() -> None:
    from nanobot.agent.context_governance import BACKFILL_CONTENT

    request = model_request_copy([
        {"role": "user", "content": "go"},
        _ask_call("call_a"),
        {"role": "user", "content": "Scheduled cron job triggered: invented reminder"},
    ])
    assert_strict_tool_pairing(request)
    # Nothing carried in (a run without a session): the base filler.
    assert [m.get("content") for m in request if m.get("role") == "tool"] == [BACKFILL_CONTENT]


def test_the_open_question_is_shown_as_waiting_for_the_user() -> None:
    """MIT-2370 bug 3: not as lost; the next plain reply answers it."""
    from nanobot.agent.context_governance import ASK_USER_WAITING_CONTENT, BACKFILL_CONTENT

    exec_call = {"id": "call_exec", "type": "function", "function": {"name": "exec", "arguments": "{}"}}
    request, _ = _open_request([
        {"role": "user", "content": "go"},
        _ask_call("call_old"),
        {"role": "user", "content": "something else"},
        {"role": "assistant", "content": "", "tool_calls": [exec_call, *_ask_call("call_a")["tool_calls"]]},
        {"role": "user", "content": "Scheduled cron job triggered: invented reminder"},
    ])
    assert_strict_tool_pairing(request)
    results = {m["tool_call_id"]: m["content"] for m in request if m.get("role") == "tool"}
    # Only the question a reply would answer is waiting; the superseded ask
    # and the other tool call in its batch keep the lost-result filler.
    assert results == {
        "call_old": BACKFILL_CONTENT,
        "call_exec": BACKFILL_CONTENT,
        "call_a": ASK_USER_WAITING_CONTENT,
    }
    wording = ASK_USER_WAITING_CONTENT.lower()
    assert "waiting for the user" in wording and "not replied" in wording
    assert "lost" not in wording and "interrupted" not in wording


def test_only_the_newest_ask_reusing_an_open_id_is_waiting() -> None:
    from nanobot.agent.context_governance import ASK_USER_WAITING_CONTENT, BACKFILL_CONTENT

    request, _ = _open_request([
        {"role": "user", "content": "go"},
        _ask_call("call_q"),
        {"role": "user", "content": "more"},
        _ask_call("call_q"),
    ])
    assert_strict_tool_pairing(request)
    assert [m.get("content") for m in request if m.get("role") == "tool"] == [
        BACKFILL_CONTENT,
        ASK_USER_WAITING_CONTENT,
    ]


def test_an_answered_reused_id_is_never_shown_waiting() -> None:
    """MIT-2370 review: ``ask(q), answer(q), ask(q), answer(q)``: nothing is open.

    Orphan cleanup drops the second answer (results are unique by id there),
    so the second ask gets a filler; it is the lost filler, not "waiting".
    """
    from nanobot.agent.context_governance import BACKFILL_CONTENT

    stored = [
        {"role": "user", "content": "go"},
        _ask_call("call_q"),
        _answer("call_q", "Blue"),
        {"role": "user", "content": "more"},
        _ask_call("call_q"),
        _answer("call_q", "Green"),
        {"role": "user", "content": "thanks"},
    ]
    request, open_call_id = _open_request(stored)
    assert open_call_id is None
    assert_strict_tool_pairing(request)
    assert [m.get("content") for m in request if m.get("role") == "tool"] == ["Blue", BACKFILL_CONTENT]


def test_a_reused_call_id_pairs_each_call_with_its_own_result() -> None:
    from nanobot.agent.context_governance import BACKFILL_CONTENT

    request = model_request_copy([
        {"role": "user", "content": "go"},
        _ask_call("call_q"),
        {"role": "user", "content": "[captionless image]"},
        _ask_call("call_q"),
        _answer("call_q", "Blue"),
    ])
    assert_strict_tool_pairing(request)
    # The answer belongs to the newer ask; the older one gets the filler.
    assert [m.get("content") for m in request if m.get("role") == "tool"] == [BACKFILL_CONTENT, "Blue"]


def test_a_batch_with_an_answered_exec_moves_as_one() -> None:
    batch = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": "call_exec", "type": "function", "function": {"name": "exec", "arguments": "{}"}},
            *_ask_call("call_a")["tool_calls"],
        ],
    }
    exec_result = {"role": "tool", "tool_call_id": "call_exec", "name": "exec", "content": "listing"}
    request = model_request_copy([
        {"role": "user", "content": "go"},
        batch,
        exec_result,
        *_GAPS["reminder_between"],
        _answer("call_a", "Blue"),
    ])
    assert_strict_tool_pairing(request)
    assert request[-3:] == [batch, exec_result, _answer("call_a", "Blue")]


def test_a_newer_reused_call_is_not_skipped_when_an_older_block_moves() -> None:
    """MIT-2369 review: ``ask(a), ask(b), ask(a reused), result(b)``."""
    stored = [
        {"role": "user", "content": "go"},
        _ask_call("call_a"),
        _ask_call("call_b"),
        _ask_call("call_a"),
        _answer("call_b", "Blue"),
    ]
    request = model_request_copy(stored)
    assert_strict_tool_pairing(request)
    assert [m.get("content") for m in request if m.get("tool_call_id") == "call_b"] == ["Blue"]


# -- generated histories (MIT-2369) ------------------------------------------
#
# A small grammar of stored transcripts: asks with reused ids, results that
# are present, missing or late, reminders and captionless images in between,
# several parked calls, other tool calls in the same assistant message, and a
# compaction boundary (the history starts mid-transcript). Seeded, so every
# run checks the same histories.

_BASE_BACKFILL_CONTENT = "[Tool result unavailable — call was interrupted or lost]"


def _base_backfill(messages: list[dict]) -> list[dict]:
    """``backfill_missing_tool_results`` as on ``ziggy-main`` before MIT-2369."""
    declared: list[tuple[int, str, str]] = []
    fulfilled: set[str] = set()
    for idx, msg in enumerate(messages):
        role = msg.get("role")
        if role == "assistant":
            for tc in msg.get("tool_calls") or []:
                if isinstance(tc, dict) and tc.get("id"):
                    func = tc.get("function")
                    name = ""
                    if isinstance(func, dict):
                        raw_name = func.get("name", "")
                        name = raw_name if isinstance(raw_name, str) else str(raw_name)
                    declared.append((idx, str(tc["id"]), name))
        elif role == "tool":
            tid = msg.get("tool_call_id")
            if tid:
                fulfilled.add(str(tid))
    missing = [(ai, cid, name) for ai, cid, name in declared if cid not in fulfilled]
    if not missing:
        return messages
    updated = list(messages)
    offset = 0
    for assistant_idx, call_id, name in missing:
        insert_at = assistant_idx + 1 + offset
        while insert_at < len(updated) and updated[insert_at].get("role") == "tool":
            insert_at += 1
        updated.insert(insert_at, {"role": "tool", "tool_call_id": call_id, "name": name, "content": _BASE_BACKFILL_CONTENT})
        offset += 1
    return updated


def _generated_history(rng: random.Random) -> tuple[list[dict], bool, list[str]]:
    """``(messages, has_late_result, late_contents)``."""
    messages: list[dict] = [{"role": "user", "content": "go"}]
    ask_ids = ["call_a", "call_b", "call_c"]
    late: list[dict] = []
    late_contents: list[str] = []
    serial = 0
    for _ in range(rng.randint(1, 7)):
        kind = rng.choice(["calls", "calls", "calls", "reminder", "image", "user"])
        if kind == "reminder":
            messages += [
                {"role": "user", "content": "Scheduled cron job triggered: invented reminder"},
                {"role": "assistant", "content": "Reminder handled."},
            ]
        elif kind == "image":
            messages += [
                {"role": "user", "content": "", "media": ["/invented/picture.png"]},
                {"role": "assistant", "content": "Nice picture."},
            ]
        elif kind == "user":
            messages.append({"role": "user", "content": "more"})
        else:
            calls = []
            used: set[str] = set()
            for _ in range(rng.randint(1, 3)):
                if rng.random() < 0.6:
                    call_id = rng.choice(ask_ids)
                    name = "ask_user"
                else:
                    serial += 1
                    call_id = f"call_x{serial}"
                    name = "exec"
                if call_id in used:
                    continue
                used.add(call_id)
                calls.append({"id": call_id, "type": "function", "function": {"name": name, "arguments": "{}"}})
            messages.append({"role": "assistant", "content": "", "tool_calls": calls})
            for call in calls:
                outcome = rng.choice(["present", "present", "missing", "late"])
                serial += 1
                result = {"role": "tool", "tool_call_id": call["id"], "name": call["function"]["name"], "content": f"result-{serial}"}
                if outcome == "present":
                    messages.append(result)
                elif outcome == "late":
                    late.append(result)
        # A late result lands after the turns that ran in between.
        while late and rng.random() < 0.5:
            result = late.pop(0)
            messages.append(result)
            late_contents.append(result["content"])
    has_late = bool(late_contents)
    if rng.random() < 0.3:
        # Compaction boundary: the replay window starts mid-transcript.
        messages = messages[rng.randint(1, max(1, len(messages) - 1)):]
    return messages, has_late, late_contents


def test_generated_histories_are_well_formed_and_unchanged_without_late_results() -> None:
    rng = random.Random(2369)
    checked_same = 0
    checked_late = 0
    checked_open = 0
    base_invalid = 0
    for _ in range(3000):
        stored, has_late, late_contents = _generated_history(rng)
        snapshot = json.dumps(stored, sort_keys=True)
        request, open_call_id = _open_request(stored)
        assert json.dumps(stored, sort_keys=True) == snapshot  # never reordered on disk
        assert_strict_tool_pairing(request)
        # MIT-2370: exactly the open call (the rule reply routing uses, over
        # the stored rows) is shown waiting, in every history.
        waiting = [m["tool_call_id"] for m in request if m.get("content") == ASK_USER_WAITING_CONTENT]
        assert waiting == ([open_call_id] if open_call_id is not None else [])
        checked_open += bool(waiting)
        if has_late:
            checked_late += 1
            continue
        base = _base_backfill(ContextGovernor.drop_orphan_tool_results(stored))
        try:
            assert_strict_tool_pairing(base)
        except AssertionError:
            # The base left a reused id's newer call without a result (it
            # counted the older call's result for it). Only that case differs.
            base_invalid += 1
            continue
        # Every other filler is the base's.
        request = [
            {**m, "content": _BASE_BACKFILL_CONTENT} if m.get("content") == ASK_USER_WAITING_CONTENT else m
            for m in request
        ]
        # Prompt-cache stability: what the base already sent well formed is
        # sent byte for byte the same.
        assert json.dumps(request, sort_keys=True, ensure_ascii=False) == json.dumps(
            base, sort_keys=True, ensure_ascii=False
        )
        checked_same += 1
    assert checked_same > 500 and checked_late > 500 and base_invalid > 0 and checked_open > 100
