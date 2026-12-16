"""MIT-2377: images sent with the answer to an ``ask_user`` question.

The tool result carries the reply text and a note; the images follow as a
user message right after it, in the same turn, so the model sees them and
the stored conversation shows them. All ids, texts and pictures are invented.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from session.test_ask_ledger import (
    HOLD,
    _ask,
    _ask_then,
    _by_id,
    _HeldTool,
    _Model,
    _model_loop,
    _tool_step,
)

from agent.test_context_governance import assert_strict_tool_pairing, model_request_copy
from nanobot.bus.events import InboundMessage
from nanobot.providers.base import LLMResponse
from nanobot.session.ask_ledger import ask_state
from nanobot.session.manager import Session

# A 1x1 PNG.
_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000001e221bc330000000049454e44ae426082"
)


def _picture(tmp_path: Path, name: str) -> str:
    path = tmp_path / name
    path.write_bytes(_PNG)
    return str(path)


def _answer(chat_id: str, content: str, media: list[str]) -> InboundMessage:
    return InboundMessage(channel="cli", sender_id="user", chat_id=chat_id, content=content, media=media)


def _image_paths(message: dict[str, Any]) -> list[str]:
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [
        block["_meta"]["path"]
        for block in content
        if isinstance(block, dict) and block.get("type") == "image_url"
    ]


def _after_answer(messages: list[dict[str, Any]], call_id: str = "call_a") -> list[dict[str, Any]]:
    at = next(i for i, m in enumerate(messages) if m.get("role") == "tool" and m.get("tool_call_id") == call_id)
    return messages[at:]


def _reloaded(loop: Any, key: str) -> Session:
    loop.sessions.invalidate(key)
    return loop.sessions.get_or_create(key)


@pytest.mark.asyncio
async def test_an_answer_with_text_and_an_image_reaches_the_model(tmp_path: Path) -> None:
    model = _Model([_ask("call_a"), LLMResponse(content="Blue it is.", finish_reason="stop"), LLMResponse(content="ok", finish_reason="stop")])
    loop = _model_loop(tmp_path, model)
    picture = _picture(tmp_path, "swatch.png")
    await _ask_then(loop, "photo")

    out = await loop._process_message(_answer("photo", "This blue", [picture]))

    assert out is not None and out.content == "Blue it is."
    request = model.requests[1]
    assert_strict_tool_pairing(request[1:])
    result, attached = _after_answer(request)
    assert result["content"].startswith("This blue\n\n")
    assert "image" in result["content"] and "next message" in result["content"]
    assert attached["role"] == "user"
    assert _image_paths(attached) == [picture]
    assert attached is request[-1]  # the answer stays the newest input

    # The conversation shows the attachment, after a restart too.
    session = _reloaded(loop, "cli:photo")
    result_row, user_row, reply_row = _after_answer(session.messages)
    assert result_row["content"] == result["content"]
    assert user_row["role"] == "user" and user_row["media"] == [picture]
    assert reply_row == {**reply_row, "role": "assistant", "content": "Blue it is."}
    assert _by_id(ask_state(session.ask_ledger, session_key=session.key))["call_a"]["state"] == "answered"
    assert "pending_user_turn" not in session.metadata
    history = session.get_history()
    assert_strict_tool_pairing(model_request_copy(history))
    assert f"[image: {picture}]" in _after_answer(history)[1]["content"]

    # The next turn reads it from history, as a breadcrumb.
    await loop._process_message(InboundMessage(channel="cli", sender_id="user", chat_id="photo", content="and then?"))
    _, replayed, *_ = _after_answer(model.requests[2])
    assert replayed["role"] == "user" and f"[image: {picture}]" in replayed["content"]


@pytest.mark.asyncio
async def test_a_photo_without_text_is_the_answer(tmp_path: Path) -> None:
    model = _Model([_ask("call_a"), LLMResponse(content="Got the photo.", finish_reason="stop")])
    loop = _model_loop(tmp_path, model)
    picture = _picture(tmp_path, "only.png")
    await _ask_then(loop, "bare")

    await loop._process_message(_answer("bare", "", [picture]))

    result, attached = _after_answer(model.requests[1])
    assert result["content"] == "[The user attached an image to this answer; it is in the next message.]"
    assert _image_paths(attached) == [picture]
    session = _reloaded(loop, "cli:bare")
    assert ask_state(session.ask_ledger, session_key=session.key)["waiting"] is None


@pytest.mark.asyncio
async def test_several_images_follow_the_answer_in_one_message(tmp_path: Path) -> None:
    model = _Model([_ask("call_a"), LLMResponse(content="Both seen.", finish_reason="stop")])
    loop = _model_loop(tmp_path, model)
    pictures = [_picture(tmp_path, "one.png"), _picture(tmp_path, "two.png")]
    await _ask_then(loop, "two")

    await loop._process_message(_answer("two", "These", pictures))

    result, attached = _after_answer(model.requests[1])
    assert result["content"].endswith("[The user attached 2 images to this answer; they are in the next message.]")
    assert _image_paths(attached) == pictures
    session = _reloaded(loop, "cli:two")
    assert [m.get("media") for m in _after_answer(session.messages)[1:2]] == [pictures]


@pytest.mark.asyncio
async def test_a_text_answer_adds_no_message(tmp_path: Path) -> None:
    model = _Model([_ask("call_a"), LLMResponse(content="Green.", finish_reason="stop")])
    loop = _model_loop(tmp_path, model)
    await _ask_then(loop, "plain")

    await loop._process_message(_answer("plain", "Green", []))

    assert model.requests[1][-1] == {**model.requests[1][-1], "role": "tool", "content": "Green"}
    session = _reloaded(loop, "cli:plain")
    assert [m["role"] for m in _after_answer(session.messages)] == ["tool", "assistant"]


@pytest.mark.asyncio
async def test_stop_after_an_answer_with_an_image_keeps_both(tmp_path: Path) -> None:
    model = _Model([_ask("call_a"), HOLD, LLMResponse(content="later", finish_reason="stop")])
    loop = _model_loop(tmp_path, model)
    picture = _picture(tmp_path, "stop.png")
    await _ask_then(loop, "stop")
    task = asyncio.create_task(loop._dispatch_one(_answer("stop", "This one", [picture]), asyncio.Queue()))
    await asyncio.wait_for(model.started.wait(), timeout=5)
    loop._stopping_sessions.add("cli:stop")  # pyright: ignore[reportPrivateUsage]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    loop._stopping_sessions.discard("cli:stop")  # pyright: ignore[reportPrivateUsage]
    model.release.set()

    session = _reloaded(loop, "cli:stop")
    rows = _after_answer(session.messages)
    assert rows[0]["content"].startswith("This one")
    assert rows[1]["role"] == "user" and rows[1]["media"] == [picture]
    assert _by_id(ask_state(session.ask_ledger, session_key=session.key))["call_a"]["state"] == "answered"
    assert "pending_user_turn" not in session.metadata
    assert_strict_tool_pairing(model_request_copy(session.get_history()))


@pytest.mark.asyncio
async def test_stop_after_a_tool_ran_keeps_the_image_before_the_restored_step(tmp_path: Path) -> None:
    held = _HeldTool()
    model = _Model([_ask("call_a"), _tool_step("call_q", "quick"), _tool_step("call_held", "held")])
    loop = _model_loop(tmp_path, model)
    loop.tools.register(held)
    picture = _picture(tmp_path, "tool.png")
    await _ask_then(loop, "tool")
    task = asyncio.create_task(loop._dispatch_one(_answer("tool", "This one", [picture]), asyncio.Queue()))
    await asyncio.wait_for(held.started.wait(), timeout=5)
    loop._stopping_sessions.add("cli:tool")  # pyright: ignore[reportPrivateUsage]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    loop._stopping_sessions.discard("cli:tool")  # pyright: ignore[reportPrivateUsage]
    held.release.set()

    session = _reloaded(loop, "cli:tool")
    rows = [(m.get("role"), m.get("tool_call_id"), tuple(m.get("media") or ())) for m in _after_answer(session.messages)]
    assert rows[:2] == [("tool", "call_a", ()), ("user", None, (picture,))]
    assert ("tool", "call_held", ()) in rows[2:]
    assert sum(1 for m in session.messages if m.get("media")) == 1
    assert_strict_tool_pairing(model_request_copy(session.get_history()))


@pytest.mark.asyncio
async def test_a_failed_model_call_keeps_the_image(tmp_path: Path) -> None:
    model = _Model([_ask("call_a"), RuntimeError("invented provider failure")])
    loop = _model_loop(tmp_path, model)
    picture = _picture(tmp_path, "fail.png")
    await _ask_then(loop, "fail")

    await loop._dispatch_one(_answer("fail", "This one", [picture]), asyncio.Queue())

    session = _reloaded(loop, "cli:fail")
    assert [m.get("media") for m in _after_answer(session.messages)[1:2]] == [[picture]]
    assert ask_state(session.ask_ledger, session_key=session.key)["waiting"] is None


@pytest.mark.asyncio
async def test_a_failed_answer_save_takes_back_the_image_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    model = _Model([_ask("call_a"), LLMResponse(content="done", finish_reason="stop")])
    loop = _model_loop(tmp_path, model)
    picture = _picture(tmp_path, "disk.png")
    key = "cli:disk"
    await _ask_then(loop, "disk")
    real_save = loop.sessions.save
    failed: list[tuple[Session, list[tuple[Any, Any]]]] = []

    def save(session: Session, **kwargs: Any) -> None:
        if any(m.get("tool_call_id") == "call_a" for m in session.messages) and not failed:
            # The session object the turn holds, and the rows it tried to store.
            failed.append((session, [(m.get("role"), m.get("tool_call_id") or m.get("media")) for m in session.messages[-2:]]))
            raise OSError("invented disk full")
        real_save(session, **kwargs)

    monkeypatch.setattr(loop.sessions, "save", save)
    await loop._dispatch_one(_answer("disk", "This one", [picture]), asyncio.Queue())

    assert len(failed) == 1
    original, tried = failed[0]
    assert tried == [("tool", "call_a"), ("user", [picture])]
    # Both rows are taken back from that same object, not only from disk.
    assert not any(m.get("tool_call_id") == "call_a" or m.get("media") for m in original.messages)
    assert original.messages[-1]["role"] == "assistant"  # the asking turn's tail
    for session in (loop.sessions.get_or_create(key), _reloaded(loop, key)):
        assert not any(m.get("media") for m in session.messages)
        assert ask_state(session.ask_ledger, session_key=key)["waiting"]["call_id"] == "call_a"


@pytest.mark.asyncio
async def test_an_image_sent_while_the_answering_turn_runs_is_no_second_answer(tmp_path: Path) -> None:
    model = _Model(
        [
            _ask("call_a"),
            LLMResponse(content="ok", finish_reason="stop"),
            LLMResponse(content="seen", finish_reason="stop"),
        ]
    )
    loop = _model_loop(tmp_path, model)
    picture = _picture(tmp_path, "late.png")
    await _ask_then(loop, "late")
    pending: asyncio.Queue[InboundMessage] = asyncio.Queue()
    pending.put_nowait(_answer("late", "", [picture]))

    await loop._dispatch_one(_answer("late", "Blue", []), pending)
    while not pending.empty():
        await loop._dispatch_one(pending.get_nowait(), asyncio.Queue())

    session = _reloaded(loop, "cli:late")
    results = [m.get("content") for m in session.messages if m.get("tool_call_id") == "call_a"]
    assert results == ["Blue"]
    # It joined the answering turn as a follow-up: an ordinary user message.
    assert any(_image_paths(m) == [picture] for request in model.requests[1:] for m in request)
    assert not any(m.get("media") for m in session.messages)
    assert_strict_tool_pairing(model_request_copy(session.get_history()))


# -- context trimming keeps the answer with its image (MIT-2377 review) ------

_SIZES = {"Earlier invented question": 200, "go": 300, "Do not deploy; use the image": 300}
_IMAGE_TOKENS = 500
_CHAIN_SLACK = 150


def _tokens(message: dict[str, Any]) -> int:
    content = message.get("content")
    if message.get("role") == "system":
        return 0
    if isinstance(content, list):
        return _IMAGE_TOKENS if any(b.get("type") == "image_url" for b in content if isinstance(b, dict)) else 0
    text = content if isinstance(content, str) else ""
    return next((size for key, size in _SIZES.items() if text.startswith(key)), 0)


def _near_budget(monkeypatch: pytest.MonkeyPatch, budget: int = 1000) -> None:
    """Budget 1000; per-message estimates run a little higher than the request's.

    The image row and the answer fit the trimming budget, the user message
    that asked for the work does not; the whole group still fits the request.
    """
    from nanobot.agent import context_governance

    monkeypatch.setattr(context_governance.ContextGovernor, "input_budget", staticmethod(lambda _config: budget))
    monkeypatch.setattr(context_governance, "estimate_message_tokens", _tokens)
    monkeypatch.setattr(
        context_governance,
        "estimate_prompt_tokens_chain",
        lambda _provider, _model, messages, _tools: (max(0, sum(_tokens(m) for m in messages) - _CHAIN_SLACK), None),
    )


def _asked_and_answered(image: dict[str, Any]) -> list[dict[str, Any]]:
    ask = {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "call_a", "type": "function", "function": {"name": "ask_user", "arguments": "{}"}}],
    }
    return [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "Earlier invented question"},
        {"role": "assistant", "content": "Earlier reply"},
        {"role": "user", "content": "go"},
        ask,
        {"role": "tool", "tool_call_id": "call_a", "name": "ask_user", "content": "Do not deploy; use the image"},
        image,
    ]


def _image_row() -> dict[str, Any]:
    return {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}]}


def _config() -> Any:
    from unittest.mock import MagicMock

    from nanobot.agent.context_governance import ContextGovernanceConfig

    return ContextGovernanceConfig(
        provider=MagicMock(),
        model="test-model",
        tools=MagicMock(),
        workspace=None,
        session_key="cli:trim",
        max_tool_result_chars=1000,
        context_window_tokens=100_000,
    )


def test_fit_to_budget_keeps_the_answer_with_its_image(monkeypatch: pytest.MonkeyPatch) -> None:
    from nanobot.agent.context_governance import ContextGovernor

    _near_budget(monkeypatch)
    image = _image_row()
    fitted = ContextGovernor().fit_to_budget(_config(), _asked_and_answered(image), tool_definitions=[])

    # The older turn goes; the question, its answer and the image stay together.
    assert [m.get("content") if isinstance(m.get("content"), str) else "<image>" for m in fitted] == [
        "system",
        "go",
        "",
        "Do not deploy; use the image",
        "<image>",
    ]
    assert_strict_tool_pairing(fitted[1:])


def test_fit_to_budget_never_sends_the_image_without_its_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    from nanobot.agent.context_governance import ContextGovernor, ContextWindowExceededError

    _near_budget(monkeypatch, budget=900)  # the whole group no longer fits
    with pytest.raises(ContextWindowExceededError):
        ContextGovernor().fit_to_budget(_config(), _asked_and_answered(_image_row()), tool_definitions=[])


def test_a_cut_just_before_the_image_does_not_start_history_at_the_image() -> None:
    from nanobot.agent.context_governance import ContextGovernor

    image = _image_row()
    non_system = _asked_and_answered(image)[1:]

    # Only the image fitted: its predecessor (the answer) is outside ``kept``.
    tail = ContextGovernor()._legal_history_tail([image], non_system)

    assert tail[0].get("content") == "go"
    assert tail[-1] is image
    assert_strict_tool_pairing(tail)


@pytest.mark.asyncio
async def test_a_tight_budget_keeps_the_answer_with_its_image_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = _Model(
        [
            LLMResponse(content="Earlier reply", finish_reason="stop"),
            _ask("call_a"),
            LLMResponse(content="Understood.", finish_reason="stop"),
        ]
    )
    loop = _model_loop(tmp_path, model)
    picture = _picture(tmp_path, "trim.png")
    await loop._process_message(
        InboundMessage(channel="cli", sender_id="user", chat_id="trim", content="Earlier invented question")
    )
    await _ask_then(loop, "trim")
    _near_budget(monkeypatch)
    assert loop.context_window_tokens  # the default window: trimming is on

    out = await loop._process_message(_answer("trim", "Do not deploy; use the image", [picture]))

    assert out is not None and out.content == "Understood."
    request = model.requests[-1]
    texts = [m.get("content") for m in request if isinstance(m.get("content"), str)]
    assert "Earlier invented question" not in texts  # the request was trimmed
    assert "go" in texts
    result, attached = _after_answer(request)
    assert result["content"].startswith("Do not deploy; use the image")
    assert _image_paths(attached) == [picture]
    assert_strict_tool_pairing(request[1:])
