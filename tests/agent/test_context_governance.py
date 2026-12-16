import pytest

from nanobot.agent.context_governance import ContextGovernor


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


def model_request_copy(messages: list[dict]) -> list[dict]:
    # The two repairs ``prepare_for_model`` applies, in its order.
    return ContextGovernor.backfill_missing_tool_results(
        ContextGovernor.drop_orphan_tool_results(messages)
    )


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
    assert [m.get("content") for m in request if m.get("role") == "tool"] == [BACKFILL_CONTENT]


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
