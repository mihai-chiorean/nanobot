"""A shared-room guest can never choose or inherit a workspace scope.

A guest connection is not an owner WebUI connection, so it gets the operator's
configured workspace and nothing else: it may not select a project (inside or
outside the workspace), and a stale stored scope on the room session is
clamped to the operator default rather than trusted.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from nanobot.bus.queue import MessageBus
from nanobot.channels.websocket.runtime import WebSocketChannel, WebSocketConfig
from nanobot.channels.websocket.transport import TransportRequest
from nanobot.security.workspace_access import WORKSPACE_SCOPE_METADATA_KEY
from nanobot.session.manager import SessionManager
from nanobot.webui.gateway_services import build_gateway_services

SECRET = "tenant-issue-secret"
OWNER_CHAT = "chat_owner"
ROOM_CHAT = "11111111-2222-3333-4444-555555555555"
ROOM_ID = "room_" + "b" * 32


class _Headers(dict):
    def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
        for name, value in self.items():
            if name.lower() == key.lower():
                return value
        return default


class _Connection:
    remote_address = ("127.0.0.1", 41000)

    def respond(self, status: int, text: str) -> Any:
        return (status, text)


@pytest.fixture
def layout(tmp_path: Path) -> dict[str, Path]:
    workspace = tmp_path / "workspace"
    paths = {"workspace": workspace, "inner": workspace / "inner", "outside": tmp_path / "outside"}
    for path in paths.values():
        path.mkdir(parents=True)
    return paths


def _channel(layout: dict[str, Path], *, restricted: bool) -> WebSocketChannel:
    sessions = SessionManager(layout["workspace"])
    session = sessions.get_or_create(f"websocket:{OWNER_CHAT}")
    session.add_message("user", "question")
    session.add_message("assistant", "answer")
    sessions.save(session, fsync=True)
    config = WebSocketConfig.model_validate({
        "enabled": True, "allowFrom": ["*"], "host": "127.0.0.1", "port": 18998,
        "path": "/ws", "websocketRequiresToken": False, "tokenIssueSecret": SECRET,
        "sharedRoomsEnabled": True,
    })
    bus = MessageBus()
    gateway = build_gateway_services(
        config=config, bus=bus, session_manager=sessions, static_dist_path=None,
        workspace_path=layout["workspace"], default_restrict_to_workspace=restricted,
        runtime_model_name=None, runtime_surface="browser", runtime_capabilities_overrides=None,
    )
    return WebSocketChannel(config, bus, gateway=gateway)


async def _guest(channel: WebSocketChannel) -> tuple[Any, list[dict[str, Any]]]:
    path = "/auth/shared-rooms"
    await channel._dispatch_http(_Connection(), TransportRequest(
        method="POST", path=path, raw_path=path,
        headers=_Headers({"Authorization": f"Bearer {SECRET}"}),
        body=json.dumps({
            "source_session_key": f"websocket:{OWNER_CHAT}", "chat_id": ROOM_CHAT,
            "room_id": ROOM_ID, "title": "Room", "owner_display_name": "Owner",
        }).encode(),
    ))
    assert channel.rooms is not None
    token, _ = channel.rooms.mint(
        room_id=ROOM_ID, chat_id=ROOM_CHAT, participant_id="participant_" + "f" * 32,
        display_name="Guest", role="contributor",
    )
    connection = _Connection()
    assert channel.gateway.endpoint.authorize_websocket_handshake(
        connection, {"token": [token]}, None,
    ) is None
    assert connection not in channel.gateway.endpoint.webui_connections
    sent: list[dict[str, Any]] = []

    async def _capture(conn: Any, event: str, **fields: Any) -> None:
        sent.append({"event": event, **fields})

    channel.webui_send_event = _capture  # type: ignore[assignment]
    return connection, sent


@pytest.mark.asyncio
@pytest.mark.parametrize("restricted", [True, False])
@pytest.mark.parametrize("target", ["inner", "outside"])
@pytest.mark.parametrize("access_mode", ["restricted", "full"])
async def test_room_guest_cannot_select_a_project(
    layout: dict[str, Path], restricted: bool, target: str, access_mode: str,
) -> None:
    channel = _channel(layout, restricted=restricted)
    connection, sent = await _guest(channel)

    await channel._commands.dispatch(connection, "guest", {
        "type": "message", "chat_id": ROOM_CHAT, "content": "read files",
        WORKSPACE_SCOPE_METADATA_KEY: {"project_path": str(layout[target]), "access_mode": access_mode},
    })

    errors = [e for e in sent if e["event"] == "error"]
    assert errors and errors[0]["detail"] == "workspace_scope_rejected", sent
    assert channel.bus.inbound_size == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("access_mode", ["restricted", "full"])
async def test_room_guest_stale_stored_scope_is_clamped(
    layout: dict[str, Path], access_mode: str,
) -> None:
    channel = _channel(layout, restricted=True)
    connection, sent = await _guest(channel)
    sessions = channel.gateway.session_manager
    room = sessions.get_or_create(f"websocket:{ROOM_CHAT}")
    room.metadata[WORKSPACE_SCOPE_METADATA_KEY] = {
        "project_path": str(layout["outside"]), "access_mode": access_mode,
    }
    sessions.save(room)

    await channel._commands.dispatch(connection, "guest", {
        "type": "message", "chat_id": ROOM_CHAT, "content": "read files",
    })

    assert not [e for e in sent if e["event"] == "error"], sent
    msg = await channel.bus.consume_inbound()
    assert msg.metadata.get("shared_room") is True
    assert msg.metadata[WORKSPACE_SCOPE_METADATA_KEY] == {
        "project_path": str(layout["workspace"].resolve()), "access_mode": "restricted",
    }


class _OwnerConnection(_Connection):
    pass


async def _owner_sets_room_scope(channel: WebSocketChannel, scope: dict[str, str]) -> None:
    """The owner picks the room's project through the real WebUI command."""
    owner = _OwnerConnection()
    channel.gateway.endpoint.webui_connections.add(owner)  # type: ignore[arg-type]
    owner_events: list[dict[str, Any]] = []
    capture = channel.webui_send_event

    async def _owner_capture(conn: Any, event: str, **fields: Any) -> None:
        if conn is owner:
            owner_events.append({"event": event, **fields})
        else:
            await capture(conn, event, **fields)

    channel.webui_send_event = _owner_capture  # type: ignore[assignment]
    await channel._commands.dispatch(owner, "owner", {
        "type": "set_workspace_scope", "chat_id": ROOM_CHAT, WORKSPACE_SCOPE_METADATA_KEY: scope,
    })
    channel.webui_send_event = capture  # type: ignore[assignment]
    assert not [e for e in owner_events if e["event"] == "error"], owner_events


@pytest.mark.asyncio
@pytest.mark.parametrize("restricted", [True, False])
async def test_room_guest_message_runs_in_owner_selected_room_project(
    layout: dict[str, Path], restricted: bool,
) -> None:
    """A plain guest message is never rejected because of the owner's choice.

    It runs in the room's saved project (inside the operator ceiling) and does
    not change it.
    """
    channel = _channel(layout, restricted=restricted)
    connection, sent = await _guest(channel)
    room_scope = {"project_path": str(layout["inner"]), "access_mode": "restricted"}
    await _owner_sets_room_scope(channel, room_scope)
    saved_key = f"websocket:{ROOM_CHAT}"
    saved = channel.gateway.workspaces.scope_for_session_key(saved_key)
    assert saved.project_path == layout["inner"].resolve()

    for content in ("first", "second"):
        await channel._commands.dispatch(connection, "guest", {
            "type": "message", "chat_id": ROOM_CHAT, "content": content,
        })
        assert not [e for e in sent if e["event"] == "error"], sent
        msg = await channel.bus.consume_inbound()
        assert msg.metadata.get("shared_room") is True
        assert msg.metadata[WORKSPACE_SCOPE_METADATA_KEY] == {
            "project_path": str(layout["inner"].resolve()), "access_mode": "restricted",
        }
    assert channel.gateway.workspaces.scope_for_session_key(saved_key) == saved


@pytest.mark.asyncio
@pytest.mark.parametrize("requested", ["workspace", "inner-full", "outside", "same"])
async def test_room_guest_cannot_change_owner_selected_room_project(
    layout: dict[str, Path], requested: str,
) -> None:
    channel = _channel(layout, restricted=False)
    connection, sent = await _guest(channel)
    await _owner_sets_room_scope(
        channel, {"project_path": str(layout["inner"]), "access_mode": "restricted"},
    )
    saved_key = f"websocket:{ROOM_CHAT}"
    saved = channel.gateway.workspaces.scope_for_session_key(saved_key)
    scope = {
        "workspace": {"project_path": str(layout["workspace"]), "access_mode": "full"},
        "inner-full": {"project_path": str(layout["inner"]), "access_mode": "full"},
        "outside": {"project_path": str(layout["outside"]), "access_mode": "restricted"},
        # Even restating the room's own scope is refused: guests never send one.
        "same": {"project_path": str(layout["inner"]), "access_mode": "restricted"},
    }[requested]

    await channel._commands.dispatch(connection, "guest", {
        "type": "message", "chat_id": ROOM_CHAT, "content": "x", WORKSPACE_SCOPE_METADATA_KEY: scope,
    })

    errors = [e for e in sent if e["event"] == "error"]
    assert errors and errors[0]["detail"] == "workspace_scope_rejected", sent
    assert channel.bus.inbound_size == 0
    assert channel.gateway.workspaces.scope_for_session_key(saved_key) == saved
