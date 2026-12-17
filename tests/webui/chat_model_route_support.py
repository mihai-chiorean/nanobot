"""Shared setup for the ``/api/webui/chat-model`` route tests and fixture."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from models_route_support import Clock, FakeGateway

from nanobot.bus.queue import MessageBus
from nanobot.channels.websocket.runtime import WebSocketChannel, WebSocketConfig
from nanobot.channels.websocket.transport import TransportRequest
from nanobot.providers.gateway_models import GatewayModelsClient, reset_gateway_models_registry
from nanobot.session.chat_model import CHAT_MODEL_METADATA_KEY
from nanobot.session.manager import SessionManager
from nanobot.webui.gateway_services import build_gateway_services

PATH = "/api/webui/chat-model"
PROXY_ASSERTION_HEADER = "X-Ziggy-Proxy-Assertion"
CHAT = "chat_owner_1"
ROOM_CHAT = "00000000-0000-4000-8000-00000000c0de"
ROOM_ID = "room_" + "e" * 32
PARTICIPANT_ID = "participant_" + "f" * 32


class Headers(dict):
    def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
        for name, value in self.items():
            if name.lower() == key.lower():
                return value
        return default


class Connection:
    remote_address = ("127.0.0.1", 41000)

    def respond(self, status: int, text: str) -> Any:
        return (status, text)


class Env:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.clock = Clock()
        self.gateway = FakeGateway()
        self.client: GatewayModelsClient | None = self.gateway.client(self.clock)
        self.sessions = SessionManager(tmp_path / "ws")
        self.channel = self._channel(self.sessions)
        self.token = self.channel.gateway.http.tokens.issue_api_token(60)
        for key, metadata in (
            (f"websocket:{CHAT}", {}),
            (f"websocket:{ROOM_CHAT}", {"shared_room": True, "room_id": ROOM_ID}),
        ):
            session = self.sessions.get_or_create(key)
            session.metadata.update(metadata)
            session.add_message("user", "hello")
            self.sessions.save(session)

    def _channel(self, sessions: SessionManager) -> WebSocketChannel:
        config = WebSocketConfig.model_validate(
            {
                "enabled": True,
                "allowFrom": ["*"],
                "host": "127.0.0.1",
                "port": 18999,
                "path": "/ws",
                "websocketRequiresToken": False,
                "tokenIssueSecret": "tenant-issue-secret",
                "sharedRoomsEnabled": True,
                "trustedProxyAuth": {
                    "trustedPeerCidrs": ["127.0.0.1/32"],
                    "assertionHeader": PROXY_ASSERTION_HEADER,
                },
            }
        )
        gateway = build_gateway_services(
            config=config,
            bus=MessageBus(),
            session_manager=sessions,
            static_dist_path=None,
            workspace_path=self.tmp_path,
            default_restrict_to_workspace=False,
            runtime_model_name=lambda: "configured-model",
            runtime_surface="browser",
            runtime_capabilities_overrides=None,
            gateway_models=lambda: self.client,
        )
        return WebSocketChannel(config, MessageBus(), gateway=gateway)

    def restart(self) -> None:
        self.sessions = SessionManager(self.tmp_path / "ws")
        self.channel = self._channel(self.sessions)
        self.token = self.channel.gateway.http.tokens.issue_api_token(60)


@contextmanager
def isolated_gateway_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr("nanobot.config.paths.get_data_dir", lambda: tmp_path)
    reset_gateway_models_registry()
    try:
        yield
    finally:
        reset_gateway_models_registry()


async def call(
    env: Env,
    *,
    method: str = "GET",
    chat_id: str | None = CHAT,
    body: Any = None,
    raw_body: bytes | None = None,
    token: str | None = "owner",
    proxied: bool = False,
) -> Any:
    headers = Headers()
    if token == "owner":
        token = env.token
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if proxied:
        headers[PROXY_ASSERTION_HEADER] = "vouched"
    path = PATH
    if method == "GET" and chat_id is not None:
        path = f"{PATH}?chat_id={quote(chat_id)}"
    data = (
        raw_body if raw_body is not None else json.dumps(body).encode() if body is not None else b""
    )
    request = TransportRequest(method=method, path=path, headers=headers, body=data, raw_path=path)
    return await env.channel._dispatch_http(Connection(), request)


async def set_choice(env: Env, **fields: Any) -> Any:
    return await call(env, method="POST", body={"chat_id": CHAT, **fields})


def response_json(response: Any) -> dict[str, Any]:
    return json.loads(bytes(response.body))


def stored_choice(env: Env, chat_id: str = CHAT) -> Any:
    record = env.sessions.read_session_metadata(f"websocket:{chat_id}")
    assert record is not None
    return record["metadata"].get(CHAT_MODEL_METADATA_KEY, "absent")
