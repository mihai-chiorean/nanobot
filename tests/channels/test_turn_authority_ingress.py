"""Clients can never set a turn's authority (MIT-1827 step 3).

``turn_grant``, ``turn_authority`` and the legacy ``read_only`` key are
dropped at every client-facing channel entry point, in the same place the
start-up redelivery stamp is dropped. Only internal senders (Work hub, the
scheduled Work runner, minting sites) can narrow a turn; a stripped key
narrows nothing once the message reaches admission.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from nanobot.agent.loop import AgentLoop
from nanobot.bus.events import InboundMessage, OutboundMessage
from nanobot.bus.queue import MessageBus
from nanobot.channels.base import BaseChannel
from nanobot.channels.signal.runtime import (
    SignalChannel,
    SignalConfig,
    SignalDMConfig,
    SignalGroupConfig,
)
from nanobot.channels.websocket.runtime import WebSocketChannel, WebSocketConfig
from nanobot.providers.base import GenerationSettings, LLMResponse, LLMUsage
from nanobot.session.manager import SessionManager
from nanobot.webui.gateway_services import build_gateway_services

CLIENT_AUTHORITY = {
    "turn_grant": {"allowed_tools": "read_file", "read_only": True},
    "turn_authority": {
        "v": 1,
        "skill": None,
        "tools": [],
        "read_only": True,
        "origin_task_id": None,
    },
    "read_only": True,
}


class _Dummy(BaseChannel):
    name = "dummy"

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send(self, msg: OutboundMessage) -> None:
        return None


def _capturing_bus() -> tuple[Any, list[InboundMessage]]:
    published: list[InboundMessage] = []
    bus = MagicMock()

    async def publish_inbound(msg: InboundMessage) -> None:
        published.append(msg)

    bus.publish_inbound = publish_inbound
    bus.publish_outbound = AsyncMock()
    return bus, published


def _websocket(workspace: Path, bus: Any) -> WebSocketChannel:
    cfg = {"enabled": True, "allowFrom": ["*"], "websocketRequiresToken": False}
    gateway = build_gateway_services(
        config=WebSocketConfig.model_validate(cfg),
        bus=bus,
        session_manager=SessionManager(workspace),
        static_dist_path=None,
        workspace_path=workspace,
        default_restrict_to_workspace=False,
        runtime_model_name=None,
        runtime_surface="browser",
        runtime_capabilities_overrides=None,
    )
    return WebSocketChannel(cfg, bus, gateway=gateway)


def _signal(bus: Any) -> SignalChannel:
    config = SignalConfig(
        enabled=True,
        phone_number="+10000000000",
        dm=SignalDMConfig(enabled=True, policy="open", allow_from=[]),
        group=SignalGroupConfig(enabled=False, policy="open", allow_from=[], require_mention=True),
    )
    channel = SignalChannel(config, MessageBus())
    channel.bus = bus
    return channel


def _assert_stripped(metadata: dict[str, Any]) -> None:
    for key in CLIENT_AUTHORITY:
        assert key not in metadata, (key, metadata)
    assert metadata.get("kept") == "yes"


def _client_metadata() -> dict[str, Any]:
    return {**CLIENT_AUTHORITY, "kept": "yes"}


@pytest.mark.asyncio
async def test_base_channel_handle_message_strips_client_authority() -> None:
    bus, published = _capturing_bus()
    channel = _Dummy({"allowFrom": ["*"]}, bus)
    await channel._handle_message(
        sender_id="alice", chat_id="c1", content="hi", metadata=_client_metadata()
    )
    assert len(published) == 1
    _assert_stripped(published[0].metadata)


@pytest.mark.asyncio
async def test_base_channel_prepare_message_strips_client_authority() -> None:
    bus, _published = _capturing_bus()
    channel = _Dummy({"allowFrom": ["*"]}, bus)
    msg = await channel._prepare_message(
        sender_id="alice", chat_id="c1", content="hi", metadata=_client_metadata()
    )
    assert msg is not None
    _assert_stripped(msg.metadata)


@pytest.mark.asyncio
async def test_websocket_dispatch_strips_client_authority(tmp_path: Path) -> None:
    bus, published = _capturing_bus()
    channel = _websocket(tmp_path, bus)
    await channel.webui_dispatch_message(
        sender_id="owner",
        chat_id="c1",
        content="hi",
        media=None,
        metadata=_client_metadata(),
        is_dm=True,
        session_key=None,
        require_existing_session=False,
    )
    assert len(published) == 1
    _assert_stripped(published[0].metadata)


@pytest.mark.asyncio
async def test_websocket_prepare_strips_client_authority(tmp_path: Path) -> None:
    bus, _published = _capturing_bus()
    channel = _websocket(tmp_path, bus)
    msg = await channel.webui_prepare_message(
        sender_id="owner",
        chat_id="c1",
        content="hi",
        media=None,
        metadata=_client_metadata(),
        is_dm=True,
        session_key=None,
        require_existing_session=False,
    )
    assert msg is not None
    _assert_stripped(msg.metadata)


@pytest.mark.asyncio
async def test_signal_own_handle_message_strips_client_authority() -> None:
    """Signal publishes without ``_prepare_message``; it strips on its own path."""
    bus, published = _capturing_bus()
    channel = _signal(bus)
    await channel._handle_message(
        sender_id="+15550000001",
        chat_id="+15550000001",
        content="hi",
        metadata=_client_metadata(),
    )
    assert len(published) == 1
    _assert_stripped(published[0].metadata)


def test_no_other_channel_publishes_around_the_strip() -> None:
    """Only Signal overrides the base ingress; any new override must strip too."""
    root = Path(__file__).resolve().parents[2] / "nanobot" / "channels"
    overriding = sorted(
        str(path.relative_to(root))
        for path in root.rglob("*.py")
        if "tests" not in path.parts
        and path.name != "base.py"
        and re.search(r"def _(handle|prepare)_message\(", path.read_text(encoding="utf-8"))
    )
    assert overriding == ["signal/runtime.py"]


@pytest.mark.asyncio
async def test_a_stripped_message_narrows_nothing(tmp_path: Path) -> None:
    """End to end: a client's keys never reach admission."""
    bus, published = _capturing_bus()
    channel = _Dummy({"allowFrom": ["*"]}, bus)
    await channel._handle_message(
        sender_id="alice", chat_id="c1", content="hi", metadata=_client_metadata()
    )
    calls: list[dict[str, Any]] = []

    async def chat(**kwargs: Any) -> LLMResponse:
        calls.append(kwargs)
        return LLMResponse(
            content="done", usage=LLMUsage.reported(input_tokens=1, output_tokens=1)
        )

    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.generation = GenerationSettings()
    provider.chat_stream_with_retry = chat
    sessions = SessionManager(tmp_path)
    loop = AgentLoop(
        bus=MessageBus(),
        provider=provider,
        workspace=tmp_path,
        model="test-model",
        session_manager=sessions,
        memory_index_enabled=False,
    )
    loop.auto_compact.prepare_session = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda session, key: (session, None)
    )
    loop.runner.provider = provider
    msg = published[0]
    await loop.process_direct(
        msg.content,
        session_key="dummy:c1",
        channel="dummy",
        chat_id="c1",
        metadata=msg.metadata,
    )
    offered = {
        schema["function"]["name"] for schema in calls[0].get("tools") or []
    }
    assert "write_file" in offered
    record = sessions.read_session_metadata("dummy:c1")
    assert record is not None
    assert "turn_authority" not in record["metadata"]

