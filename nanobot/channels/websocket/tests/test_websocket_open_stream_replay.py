"""A subscriber that attaches while a stream segment is open can ask for its text so far.

An assistant turn streams as segments: text on one stream id, tool calls, text
on the next id. A closed segment is one ``stream_end`` record in the transcript,
so history serves it. The segment still open exists only in the channel's
buffer; ``attach`` with ``replay_open_stream`` hands that buffer to the new
subscriber as one ``delta`` marked ``replay``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from nanobot.bus.events import OutboundMessage
from nanobot.bus.outbound_events import TurnEndEvent
from nanobot.bus.queue import MessageBus
from nanobot.channels.websocket import runtime
from nanobot.channels.websocket.runtime import WebSocketChannel, WebSocketConfig
from nanobot.webui.gateway_services import build_gateway_services
from nanobot.webui.metadata import WEBUI_TURN_METADATA_KEY
from nanobot.webui.transcript import build_webui_thread_response

CHAT = "chat-open-segment"
SESSION = f"websocket:{CHAT}"
FIRST = f"{SESSION}:1700000000000000000:0"
SECOND = f"{SESSION}:1700000000000000000:1"
TURN = {WEBUI_TURN_METADATA_KEY: "turn-1"}


class _Subscriber:
    """One client connection: the frames it was sent, in wire order."""

    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []
        self.close_calls: list[tuple[int, str]] = []
        self.transport = MagicMock()

    async def send(self, raw: str) -> None:
        self.frames.append(json.loads(raw))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.close_calls.append((code, reason))

    def events(self) -> list[str]:
        return [frame["event"] for frame in self.frames]

    def deltas(self, stream_id: str | None = None) -> list[dict[str, Any]]:
        return [
            frame
            for frame in self.frames
            if frame["event"] == "delta"
            and (stream_id is None or frame.get("stream_id") == stream_id)
        ]

    def text(self, stream_id: str) -> str:
        """What a client that appends every chunk holds for one stream."""
        return "".join(frame["text"] for frame in self.deltas(stream_id))


def _channel() -> WebSocketChannel:
    bus = MagicMock(spec=MessageBus)
    config = WebSocketConfig(
        enabled=True,
        allow_from=["*"],
        websocket_requires_token=False,
        streaming=True,
    )
    gateway = build_gateway_services(
        config=config,
        bus=bus,
        session_manager=None,
        static_dist_path=None,
        workspace_path=Path.cwd(),
        default_restrict_to_workspace=False,
        runtime_model_name=None,
        runtime_surface="browser",
        runtime_capabilities_overrides=None,
    )
    return WebSocketChannel(config, bus, gateway=gateway)


async def _settle() -> None:
    """Let every connection writer drain its queue."""
    for _ in range(5):
        await asyncio.sleep(0)


async def _attach(
    channel: WebSocketChannel,
    subscriber: _Subscriber,
    *,
    replay: bool = True,
) -> None:
    envelope: dict[str, Any] = {"type": "attach", "chat_id": CHAT}
    if replay:
        envelope["replay_open_stream"] = True
    await channel._dispatch_envelope(cast(Any, subscriber), "client", envelope)
    await _settle()


async def _chunk(channel: WebSocketChannel, stream_id: str, text: str) -> None:
    await channel.send_delta(CHAT, text, dict(TURN), stream_id=stream_id)


async def _close(
    channel: WebSocketChannel,
    stream_id: str,
    *,
    resuming: bool,
    merge_next: bool = False,
) -> None:
    await channel.send_delta(
        CHAT,
        "",
        dict(TURN),
        stream_id=stream_id,
        stream_end=True,
        resuming=resuming,
        merge_next=merge_next,
    )


async def _end_turn(channel: WebSocketChannel, outcome: str) -> None:
    await channel.send(
        OutboundMessage(
            channel="websocket",
            chat_id=CHAT,
            content="",
            metadata=dict(TURN),
            event=TurnEndEvent(outcome=outcome),
        )
    )


async def _first_segment_then_open_second(channel: WebSocketChannel) -> None:
    """Text, a closed segment, then two chunks of a segment that stays open."""
    await _chunk(channel, FIRST, "I will check the dates first.")
    await _close(channel, FIRST, resuming=True)
    await _chunk(channel, SECOND, "The strike runs ")
    await _chunk(channel, SECOND, "Tuesday ")


@pytest.mark.asyncio
async def test_attach_mid_segment_gets_the_text_so_far_exactly_once() -> None:
    channel = _channel()
    early = _Subscriber()
    await _attach(channel, early)
    await _first_segment_then_open_second(channel)

    late = _Subscriber()
    await _attach(channel, late)
    await _chunk(channel, SECOND, "to Thursday.")
    await _close(channel, SECOND, resuming=False)
    await _settle()

    # The open segment so far, in one chunk, ahead of the attach reply and of
    # every chunk that follows; then the stream goes on as for everyone else.
    assert late.events() == ["delta", "attached", "delta", "stream_end"]
    replayed, live = late.deltas()
    assert replayed == {
        "event": "delta",
        "chat_id": CHAT,
        "stream_id": SECOND,
        "text": "The strike runs Tuesday ",
        "replay": True,
        "turn_id": "turn-1",
        "turn_phase": "answer",
        "turn_seq": 4,
    }
    assert "replay" not in live
    assert late.text(SECOND) == "The strike runs Tuesday to Thursday."
    assert late.text(SECOND) == early.text(SECOND)
    # The closed segment is history's to serve, never replayed.
    assert late.deltas(FIRST) == []


@pytest.mark.asyncio
async def test_attach_that_does_not_ask_is_sent_nothing_extra() -> None:
    channel = _channel()
    await _first_segment_then_open_second(channel)

    late = _Subscriber()
    await _attach(channel, late, replay=False)
    await _chunk(channel, SECOND, "to Thursday.")
    await _settle()

    assert late.events() == ["attached", "delta"]
    assert late.text(SECOND) == "to Thursday."


@pytest.mark.asyncio
async def test_subscriber_attached_all_along_gets_no_duplicate() -> None:
    channel = _channel()
    early = _Subscriber()
    await _attach(channel, early)
    await _first_segment_then_open_second(channel)

    # Another client attaches, and the first one sends its attach again on the
    # same connection (clients do: once per known chat on open, once on mount).
    await _attach(channel, _Subscriber())
    await _attach(channel, early)
    await _chunk(channel, SECOND, "to Thursday.")
    await _settle()

    assert [frame["text"] for frame in early.deltas(SECOND)] == [
        "The strike runs ",
        "Tuesday ",
        "to Thursday.",
    ]
    assert all("replay" not in frame for frame in early.deltas())
    assert early.events().count("attached") == 2


@pytest.mark.asyncio
async def test_attach_between_segments_gets_nothing_extra() -> None:
    channel = _channel()
    await _chunk(channel, FIRST, "I will check the dates first.")
    await _close(channel, FIRST, resuming=True)

    late = _Subscriber()
    await _attach(channel, late)
    assert late.events() == ["attached"]

    await _chunk(channel, SECOND, "The strike runs ")
    await _settle()
    assert late.events() == ["attached", "delta"]
    assert "replay" not in late.deltas()[0]


@pytest.mark.asyncio
async def test_segment_closed_before_attach_comes_from_history_only() -> None:
    channel = _channel()
    await _first_segment_then_open_second(channel)
    await _chunk(channel, SECOND, "to Thursday.")
    await _close(channel, SECOND, resuming=True)

    late = _Subscriber()
    await _attach(channel, late)

    assert late.events() == ["attached"]
    body = build_webui_thread_response(SESSION, projection="events")
    assert body is not None
    texts = [event["text"] for event in body["events"] if event["event"] == "stream_end"]
    assert texts == ["I will check the dates first.", "The strike runs Tuesday to Thursday."]


@pytest.mark.asyncio
async def test_open_segment_is_not_in_history_and_not_persisted_by_the_replay() -> None:
    channel = _channel()
    await _first_segment_then_open_second(channel)
    late = _Subscriber()
    await _attach(channel, late)

    # The replay went out on the wire, and only there.
    assert [(frame["text"], frame.get("replay")) for frame in late.deltas()] == [
        ("The strike runs Tuesday ", True),
    ]
    body = build_webui_thread_response(SESSION, projection="events")
    assert body is not None
    assert [(event["event"], event.get("text")) for event in body["events"]] == [
        ("stream_end", "I will check the dates first."),
    ]


@pytest.mark.asyncio
async def test_two_late_subscribers_each_get_the_text_once() -> None:
    channel = _channel()
    await _first_segment_then_open_second(channel)

    first, second = _Subscriber(), _Subscriber()
    await _attach(channel, first)
    await _chunk(channel, SECOND, "to ")
    await _attach(channel, second)
    await _chunk(channel, SECOND, "Thursday.")
    await _settle()

    assert [frame["text"] for frame in first.deltas()] == [
        "The strike runs Tuesday ",
        "to ",
        "Thursday.",
    ]
    assert [frame["text"] for frame in second.deltas()] == [
        "The strike runs Tuesday to ",
        "Thursday.",
    ]
    assert [frame.get("replay") for frame in first.deltas()] == [True, None, None]
    assert [frame.get("replay") for frame in second.deltas()] == [True, None]


@pytest.mark.asyncio
@pytest.mark.parametrize("attach_first", [True, False])
async def test_chunk_published_while_attaching_is_delivered_once(attach_first: bool) -> None:
    channel = _channel()
    early = _Subscriber()
    await _attach(channel, early)
    await _first_segment_then_open_second(channel)

    late = _Subscriber()
    racing = [_attach(channel, late), _chunk(channel, SECOND, "to Thursday.")]
    if not attach_first:
        racing.reverse()
    await asyncio.gather(*racing)
    await _settle()

    assert late.text(SECOND) == "The strike runs Tuesday to Thursday."
    assert early.text(SECOND) == "The strike runs Tuesday to Thursday."
    assert late.deltas()[0]["replay"] is True
    assert all("replay" not in frame for frame in late.deltas()[1:])


@pytest.mark.asyncio
async def test_replay_takes_no_sequence_number_and_keeps_order() -> None:
    channel = _channel()
    early = _Subscriber()
    await _attach(channel, early)
    await _first_segment_then_open_second(channel)

    late = _Subscriber()
    await _attach(channel, late)
    await _chunk(channel, SECOND, "to Thursday.")
    await _close(channel, SECOND, resuming=False)
    await _settle()

    # Chunk, close, chunk, chunk, chunk, close: nothing skipped for the
    # subscriber that was there all along.
    early_seqs = [frame["turn_seq"] for frame in early.frames if "turn_seq" in frame]
    assert early_seqs == [1, 2, 3, 4, 5, 6]
    # The replay carries the number of the newest chunk it holds.
    late_seqs = [frame["turn_seq"] for frame in late.frames if "turn_seq" in frame]
    assert late_seqs == [4, 5, 6]
    assert late.deltas()[0]["turn_seq"] == 4


@pytest.mark.asyncio
async def test_closing_the_segment_frees_its_text() -> None:
    channel = _channel()
    await _first_segment_then_open_second(channel)
    assert list(channel._stream_text_buffers) == [(CHAT, SECOND)]
    assert list(channel._open_stream_frames) == [(CHAT, SECOND)]

    await _close(channel, SECOND, resuming=False)

    assert channel._stream_text_buffers == {}
    assert channel._open_stream_frames == {}


@pytest.mark.asyncio
async def test_stop_frees_the_open_segment() -> None:
    channel = _channel()
    await _first_segment_then_open_second(channel)

    # A stopped turn closes its interrupted stream, then ends cancelled.
    await _close(channel, SECOND, resuming=False)
    await _end_turn(channel, "cancelled")

    assert channel._stream_text_buffers == {}
    assert channel._open_stream_frames == {}
    late = _Subscriber()
    await _attach(channel, late)
    assert late.events() == ["attached"]


@pytest.mark.asyncio
async def test_error_frees_the_open_segment() -> None:
    channel = _channel()
    await _first_segment_then_open_second(channel)

    # A failed turn ends without closing its stream.
    await _end_turn(channel, "failed")

    assert channel._stream_text_buffers == {}
    assert channel._open_stream_frames == {}
    late = _Subscriber()
    await _attach(channel, late)
    assert late.events() == ["attached"]


@pytest.mark.asyncio
@pytest.mark.parametrize("subscriber_connected_at_stop", [True, False])
async def test_channel_stop_frees_the_open_segment(subscriber_connected_at_stop: bool) -> None:
    channel = _channel()
    await _first_segment_then_open_second(channel)
    await channel.send_reasoning_delta(CHAT, "thinking", dict(TURN), stream_id=SECOND)
    # Control: before the stop, a new subscriber is handed the open segment.
    before = _Subscriber()
    await _attach(channel, before)
    assert [frame["text"] for frame in before.deltas()] == ["The strike runs Tuesday "]
    if not subscriber_connected_at_stop:
        await channel._cleanup_connection(cast(Any, before))

    # The channel stops with the segment still open: no stream_end, no turn_end.
    await channel.stop()

    assert channel._stream_text_buffers == {}
    assert channel._open_stream_frames == {}
    assert channel._reasoning_text_buffers == {}
    # The same channel object, used again, has nothing of the stopped turn.
    after = _Subscriber()
    await _attach(channel, after)
    assert after.events() == ["attached"]


@pytest.mark.asyncio
async def test_restart_keeps_nothing_of_the_open_segment() -> None:
    await _first_segment_then_open_second(_channel())

    # A new process: the same transcript on disk, none of the stream state.
    restarted = _channel()
    late = _Subscriber()
    await _attach(restarted, late)

    assert restarted._stream_text_buffers == {}
    assert restarted._open_stream_frames == {}
    assert late.events() == ["attached"]
    body = build_webui_thread_response(SESSION, projection="events")
    assert body is not None
    assert [event.get("text") for event in body["events"]] == ["I will check the dates first."]


@pytest.mark.asyncio
async def test_stream_already_recorded_at_a_merge_boundary_is_not_replayed() -> None:
    channel = _channel()
    await _chunk(channel, FIRST, "first ")
    # The text so far becomes a history row here; the same stream goes on.
    await _close(channel, FIRST, resuming=True, merge_next=True)
    await _chunk(channel, FIRST, "second")

    late = _Subscriber()
    await _attach(channel, late)
    assert late.events() == ["attached"]

    await _close(channel, FIRST, resuming=False)
    assert channel._stream_text_buffers == {}
    assert channel._open_stream_frames == {}


@pytest.mark.asyncio
async def test_replay_too_large_for_the_queue_is_skipped_not_the_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel = _channel()
    await _chunk(channel, SECOND, "x" * 400)

    # Control: with room in the queue, this very text is replayed.
    fits = _Subscriber()
    await _attach(channel, fits)
    assert fits.events() == ["delta", "attached"]
    assert fits.deltas()[0]["text"] == "x" * 400
    assert fits.deltas()[0]["replay"] is True

    monkeypatch.setattr(runtime, "_OUTBOUND_QUEUE_MAX_BYTES", 300)
    late = _Subscriber()
    await _attach(channel, late)
    await _settle()

    assert late.events() == ["attached"]
    assert late.close_calls == []
    assert late in channel._subs[CHAT]
