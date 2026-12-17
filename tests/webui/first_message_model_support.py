"""Shared setup for the first-message model choice tests (MIT-2407).

``Process`` is one gateway process over a workspace: the real ``MessageBus``,
``SessionManager``, ``ChatInboxStore`` (inside the WebSocket channel),
``RecoveryCoordinator``, WebSocket channel and ``AgentLoop``. Its provider is
an inference gateway (``GatewayProvider``) whose model-list client is the one
the channel checks choices against, filled from the gateway's own fixture
file. Frames go through ``WebSocketChannel._dispatch_envelope`` and every
frame the socket would get is read back from the connection mock.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

from nanobot.agent.loop import AgentLoop
from nanobot.bus.queue import MessageBus
from nanobot.channels.websocket.runtime import WebSocketChannel, WebSocketConfig
from nanobot.channels.websocket.transport import TransportRequest
from nanobot.providers.gateway_models import GatewayModelsClient
from nanobot.session.chat_model import CHAT_MODEL_METADATA_KEY
from nanobot.session.manager import SessionManager
from nanobot.session.recovery import RecoveryCoordinator
from nanobot.webui.gateway_services import build_gateway_services

# The turn fakes live in ``tests/agent``; make them importable from here.
TESTS_DIR = str(Path(__file__).resolve().parents[1])
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from agent.chat_model_support import (  # noqa: E402
    GATEWAY_FIXTURES,
    GatewayProvider,
    loaded_models_client,
    models_client,
    unavailable_models_client,
)

__all__ = [
    "GATEWAY_FIXTURES",
    "GatewayProvider",
    "loaded_models_client",
    "models_client",
    "unavailable_models_client",
]

# ``nanobot.bus.events.INBOUND_META_FIRST_MESSAGE_CHAT_MODEL``, spelled out so
# the tests also import on revisions without it (failing-first runs).
CARRIED_KEY = "_ziggy_first_message_chat_model"
CHAT = "chat_new_1"
SESSION_KEY = f"websocket:{CHAT}"
CLIENT_MESSAGE_ID = "6cbeadb5-2fa4-4992-8eb6-36a5df57b9c9"
CHAT_MODEL_PATH = "/api/webui/chat-model"
ABSENT = "absent"


class Headers(dict):
    def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
        for name, value in self.items():
            if name.lower() == key.lower():
                return value
        return default


class HttpConnection:
    remote_address = ("127.0.0.1", 41000)

    def respond(self, status: int, text: str) -> Any:
        return (status, text)


def frame(
    content: str = "hello",
    *,
    chat_id: str = CHAT,
    client_message_id: str | None = CLIENT_MESSAGE_ID,
    **fields: Any,
) -> dict[str, Any]:
    envelope: dict[str, Any] = {"type": "message", "chat_id": chat_id, "content": content}
    if client_message_id is not None:
        envelope["client_message_id"] = client_message_id
    envelope.update(fields)
    return envelope


def events(connection: AsyncMock) -> list[dict[str, Any]]:
    return [json.loads(call.args[0]) for call in connection.send.await_args_list]


def acks(connection: AsyncMock) -> list[dict[str, Any]]:
    return [event for event in events(connection) if event["event"] == "message.ack"]


class HoldingProvider(GatewayProvider):
    """``GatewayProvider`` whose first ``hold`` requests never answer (a kill mid-turn)."""

    def __init__(self, models: GatewayModelsClient | None, *, hold: int = 0) -> None:
        super().__init__(models)
        self.hold = hold
        self.holding = asyncio.Event()

    async def chat(self, messages, tools=None, model=None, **kwargs: Any) -> Any:
        if self.hold > 0:
            self.hold -= 1
            self.calls.append({"model": model, "messages": list(messages), **kwargs})
            self.holding.set()
            await asyncio.Event().wait()
        return await super().chat(messages, tools=tools, model=model, **kwargs)


class GatedModels:
    """A model-list client whose ``get`` waits for ``gate`` (a slow catalog)."""

    def __init__(self, client: GatewayModelsClient) -> None:
        self.client = client
        self.gate = asyncio.Event()
        self.waiting = asyncio.Event()

    async def get(self) -> Any:
        self.waiting.set()
        await self.gate.wait()
        return await self.client.get()

    def snapshot(self) -> Any:
        return self.client.snapshot()


class Process:
    """One gateway process: bus, sessions, recovery, agent loop, WebSocket channel."""

    def __init__(
        self,
        workspace: Path,
        models: GatewayModelsClient | None,
        *,
        unified: bool = False,
        hold: int = 0,
    ) -> None:
        self.workspace = workspace
        self.models: Any = models
        self.bus = MessageBus()
        self.sessions = SessionManager(workspace)
        # The suite redirects session storage next to the test's tmp dir.
        assert self.sessions.sessions_dir.is_relative_to(workspace.parent.parent)
        self.recovery = RecoveryCoordinator(self.sessions, self.bus, unified_session=unified)
        self.provider = HoldingProvider(models, hold=hold)
        self.loop = AgentLoop(
            bus=self.bus,
            provider=self.provider,
            workspace=workspace,
            model="configured-model",
            session_manager=self.sessions,
            recovery_admission=self.recovery,
            memory_index_enabled=False,
            context_window_tokens=200_000,
            unified_session=unified,
        )
        self.loop.schedule_background = lambda coro: coro.close()  # type: ignore[method-assign]
        cfg = {
            "enabled": True,
            "allowFrom": ["*"],
            "websocketRequiresToken": False,
            "port": 0,
        }
        gateway = build_gateway_services(
            config=WebSocketConfig.model_validate(cfg),
            bus=self.bus,
            session_manager=self.sessions,
            static_dist_path=None,
            workspace_path=workspace,
            default_restrict_to_workspace=False,
            runtime_model_name=lambda: "configured-model",
            runtime_surface="browser",
            runtime_capabilities_overrides=None,
            gateway_models=lambda: self.models,
        )
        self.channel = WebSocketChannel(cfg, self.bus, gateway=gateway)
        self.run_task: asyncio.Task[None] | None = None

    async def send(self, envelope: dict[str, Any]) -> AsyncMock:
        connection = AsyncMock()
        await self.channel._dispatch_envelope(  # pyright: ignore[reportPrivateUsage]
            connection, "client-1", envelope
        )
        return connection

    async def run_queued(self) -> None:
        """Run every published message through the agent loop, one by one."""
        while self.bus.inbound.qsize():
            msg = await self.bus.consume_inbound()
            await self.loop._process_message(msg)  # pyright: ignore[reportPrivateUsage]

    def start_loop(self) -> None:
        self.run_task = asyncio.create_task(self.loop.run())

    async def reap(self) -> None:
        """Retire a "killed" process's hanging turn without any shutdown path."""
        self.loop.preserve_inflight_turns_on_shutdown()
        await self.stop()

    def session_files_text(self) -> str:
        root = self.sessions.sessions_dir
        return "".join(
            path.read_text(encoding="utf-8", errors="replace")
            for path in sorted(root.rglob("*"))
            if path.is_file() and path.suffix in {".jsonl", ".json"}
        )

    def outbound(self) -> list[Any]:
        items: list[Any] = []
        while not self.bus.outbound.empty():
            items.append(self.bus.outbound.get_nowait())
        return items

    async def start_up(self) -> None:
        """Gateway start-up order: recovery scan, inbox sweep, then the loop."""
        await self.recovery.scan()
        await self.channel._recover_chat_inbox()  # pyright: ignore[reportPrivateUsage]
        self.run_task = asyncio.create_task(self.loop.run())

    async def settle(self) -> None:
        quiet = 0
        for _ in range(500):
            busy = (
                self.bus.inbound.qsize() > 0
                or bool(self.loop._pending_queues)  # pyright: ignore[reportPrivateUsage]
                or any(
                    not task.done()
                    for tasks in self.loop._active_tasks.values()  # pyright: ignore[reportPrivateUsage]
                    for task in tasks
                )
            )
            quiet = 0 if busy else quiet + 1
            if quiet >= 5:
                return
            await asyncio.sleep(0.02)
        raise AssertionError("the loop never went idle")

    async def stop(self) -> None:
        self.loop._running = False  # pyright: ignore[reportPrivateUsage]
        for tasks in list(self.loop._active_tasks.values()):  # pyright: ignore[reportPrivateUsage]
            for task in list(tasks):
                task.cancel()
        if self.run_task is not None:
            self.run_task.cancel()
            with contextlib.suppress(BaseException):
                await self.run_task

    def models_sent(self) -> list[str | None]:
        return [call["model"] for call in self.provider.calls]

    def user_texts(self) -> list[list[str]]:
        rows: list[list[str]] = []
        for call in self.provider.calls:
            texts = []
            for message in call["messages"]:
                if message.get("role") != "user":
                    continue
                content = message.get("content")
                if isinstance(content, list):
                    content = "".join(
                        part.get("text", "") for part in content if isinstance(part, dict)
                    )
                texts.append(content)
            rows.append(texts)
        return rows

    def session_record(self, key: str = SESSION_KEY) -> dict[str, Any] | None:
        return self.sessions.read_session_metadata(key)

    def stored_choice(self, key: str = SESSION_KEY) -> Any:
        record = self.session_record(key)
        assert record is not None, "no session"
        return record["metadata"].get(CHAT_MODEL_METADATA_KEY, ABSENT)

    def receipts(self) -> list[dict[str, Any]]:
        db = self.workspace / "chat" / "inbox.sqlite3"
        if not db.exists():
            return []
        with contextlib.closing(sqlite3.connect(db)) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT client_message_id, state, metadata_json FROM chat_inbox"
            ).fetchall()
        return [
            {
                "client_message_id": row["client_message_id"],
                "state": row["state"],
                "metadata": json.loads(row["metadata_json"]),
            }
            for row in rows
        ]

    async def get_chat_model(self, chat_id: str = CHAT) -> tuple[int, dict[str, Any]]:
        token = self.channel.gateway.http.tokens.issue_api_token(60)
        path = f"{CHAT_MODEL_PATH}?chat_id={chat_id}"
        request = TransportRequest(
            method="GET",
            path=path,
            headers=Headers({"Authorization": f"Bearer {token}"}),
            body=b"",
            raw_path=path,
        )
        response = await self.channel._dispatch_http(  # pyright: ignore[reportPrivateUsage]
            HttpConnection(), request
        )
        return response.status_code, json.loads(bytes(response.body))
