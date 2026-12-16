"""Exercise credential authority from real loopback handshakes through file tools.

Ported from the upstream advisory fix, with one stricter rule: when the operator
enables ``restrict_to_workspace``, the configured workspace is a ceiling that
no connection (owner or client) can raise, through any entry path.
"""

import asyncio
from contextlib import asynccontextmanager

import pytest

from nanobot.agent.tools.filesystem import EditFileTool, ReadFileTool, WriteFileTool
from nanobot.bus.queue import MessageBus
from nanobot.channels.websocket.runtime import WebSocketChannel, WebSocketConfig
from nanobot.security.workspace_access import (
    WORKSPACE_SCOPE_METADATA_KEY,
    WorkspaceScopeResolver,
    bind_workspace_scope,
    reset_workspace_scope,
)
from nanobot.session.manager import SessionManager
from nanobot.webui.gateway_services import build_gateway_services
from nanobot.webui.workspaces import write_webui_default_access_mode

from .ws_test_client import WsTestClient

_SELECTION_UNAVAILABLE = "project selection is unavailable for this connection"
_OUTSIDE_CEILING = "project_path must be inside the configured workspace"
_FULL_DISABLED = "full workspace access is disabled by the operator configuration"


@asynccontextmanager
async def _running_gateway(tmp_path, *, restricted=True, surface="browser"):
    workspace = tmp_path / "workspace"
    project = tmp_path / "project"
    inner = workspace / "inner"
    workspace.mkdir()
    project.mkdir()
    inner.mkdir()
    (workspace / "canary.txt").write_text("ordinary-workspace")
    (inner / "canary.txt").write_text("ordinary-workspace")
    (project / "canary.txt").write_text("owner-project")
    bus = MessageBus()
    cfg = WebSocketConfig.model_validate({
        "enabled": True, "allowFrom": ["*"], "host": "127.0.0.1", "port": 0,
        "path": "/ws", "websocketRequiresToken": True,
    })
    gateway = build_gateway_services(
        config=cfg, bus=bus, config_path=tmp_path / "config.json",
        session_manager=SessionManager(tmp_path / "sessions"),
        static_dist_path=None, workspace_path=workspace, default_restrict_to_workspace=restricted,
        runtime_model_name=None, runtime_surface=surface, runtime_capabilities_overrides=None,
    )
    channel = WebSocketChannel(cfg.model_dump(by_alias=True), bus, gateway=gateway)
    task = asyncio.create_task(channel.start())
    try:
        async with asyncio.timeout(5):
            while channel._server is None:
                if task.done():
                    await task
                await asyncio.sleep(0.01)
        port = channel._server.sockets[0].getsockname()[1]
        yield channel, f"ws://127.0.0.1:{port}/ws", workspace, project, bus
    finally:
        await channel.stop()
        await task


async def _result(client, event):
    """Ignore hydration/broadcast events, but never ignore a command rejection."""
    async with asyncio.timeout(5):
        while True:
            result = await client.recv_raw()
            if result["event"] in (event, "error"):
                return result


async def _check_file_authority(msg, workspace, project, *, allowed, restricted=True):
    """Bind the turn scope the agent loop would bind and drive the file tools."""
    scope = WorkspaceScopeResolver(workspace, default_restrict_to_workspace=restricted).for_turn(
        channel="websocket", message_metadata=msg.metadata, session_metadata=None,
    )
    bound = bind_workspace_scope(scope)
    try:
        read = ReadFileTool(workspace=workspace, restrict_to_workspace=restricted)
        write = WriteFileTool(workspace=workspace, restrict_to_workspace=restricted)
        edit = EditFileTool(workspace=workspace, restrict_to_workspace=restricted)
        outside = project / "canary.txt"
        results = [
            await read.execute(path=str(outside)),
            await write.execute(path=str(project / "written.txt"), content="owner-write"),
            await edit.execute(path=str(outside), old_text="owner-project", new_text="owner-edited"),
        ]
        if allowed:
            assert "owner-project" in results[0]
            assert (project / "written.txt").read_text() == "owner-write"
            assert outside.read_text() == "owner-edited"
        else:
            assert all("outside allowed directory" in result for result in results)
            assert "owner-project" not in results[0]
            assert not (project / "written.txt").exists()
            assert outside.read_text() == "owner-project"
            assert "ordinary-workspace" in await read.execute(path=str(scope.project_path / "canary.txt"))
    finally:
        reset_workspace_scope(bound)


def _requested_scope(selection, workspace, project):
    return {
        "outside": {"project_path": str(project), "access_mode": "restricted"},
        "full": {"project_path": str(workspace), "access_mode": "full"},
        "inside": {"project_path": str(workspace / "inner"), "access_mode": "restricted"},
    }[selection]


@pytest.mark.parametrize("entrypoint", ["new_chat", "set_workspace_scope", "message"])
@pytest.mark.parametrize("audience", ["client", "webui"])
@pytest.mark.parametrize("selection", ["outside", "full", "inside"])
async def test_workspace_selection_requires_owner_and_stays_under_ceiling(
    tmp_path, entrypoint, audience, selection,
):
    async with _running_gateway(tmp_path) as (channel, uri, workspace, project, bus):
        gateway = channel.gateway
        token = gateway.tokens.issue_token(60, audience=audience)
        async with WsTestClient(uri, token=token) as client:
            await client.recv_ready()
            chat_id = f"selected-{tmp_path.name}"
            await client.send_json({
                "type": entrypoint, "chat_id": chat_id, "content": "read canary", "webui": True,
                "workspace_scope": _requested_scope(selection, workspace, project),
            })
            # Only an owner connection may select a project, and only one
            # inside the configured workspace in restricted mode.
            allowed = audience == "webui" and selection == "inside"
            if not allowed:
                result = await _result(client, {
                    "new_chat": "attached", "set_workspace_scope": "session_updated", "message": "error",
                }[entrypoint])
                assert result["event"] == "error", result
                assert result["detail"] == "workspace_scope_rejected"
                assert result["reason"] == {
                    "outside": _OUTSIDE_CEILING,
                    "full": _FULL_DISABLED,
                    "inside": _SELECTION_UNAVAILABLE,
                }[selection]
                # Rejection precedes staging as well as persistence/agent dispatch.
                assert not gateway.workspaces._draft_scopes
                assert gateway.session_manager.list_sessions() == []
                chat_id = "ordinary-topic"
            elif entrypoint != "message":
                result = await _result(client, "attached" if entrypoint == "new_chat" else "session_updated")
                assert result["event"] != "error"
                chat_id = result["chat_id"]
            if not allowed or entrypoint != "message":
                await client.send_json({"type": "message", "chat_id": chat_id, "content": "read canary"})
            msg = await asyncio.wait_for(bus.consume_inbound(), timeout=5)
            assert msg.chat_id == chat_id  # No rejected message preceded the safe one.
            expected_path = workspace / "inner" if allowed else workspace
            assert msg.metadata[WORKSPACE_SCOPE_METADATA_KEY] == {
                "project_path": str(expected_path.resolve()), "access_mode": "restricted",
            }
            await _check_file_authority(msg, workspace, project, allowed=False)


@pytest.mark.parametrize("audience", ["client", "webui"])
async def test_unrestricted_operator_keeps_owner_project_selection(tmp_path, audience):
    """Without the operator restriction, upstream's owner boundary still applies."""
    async with _running_gateway(tmp_path, restricted=False) as (channel, uri, workspace, project, bus):
        token = channel.gateway.tokens.issue_token(60, audience=audience)
        async with WsTestClient(uri, token=token) as client:
            await client.recv_ready()
            await client.send_json({
                "type": "message", "chat_id": "pick", "content": "hi", "webui": True,
                "workspace_scope": {"project_path": str(project), "access_mode": "restricted"},
            })
            if audience == "client":
                result = await _result(client, "error")
                assert result["reason"] == _SELECTION_UNAVAILABLE
                assert bus.inbound_size == 0
            else:
                msg = await asyncio.wait_for(bus.consume_inbound(), timeout=5)
                assert msg.metadata[WORKSPACE_SCOPE_METADATA_KEY]["project_path"] == str(project.resolve())


@pytest.mark.parametrize("stored", ["draft", "persisted"])
@pytest.mark.parametrize("restricted", [True, False])
async def test_client_works_in_owner_scope_but_cannot_move_it(tmp_path, stored, restricted):
    """A client on an owner's topic uses the topic's ceiling-bounded scope.

    It is never rejected only because of what the owner saved, and it can
    never move the project or raise access.
    """
    async with _running_gateway(tmp_path, restricted=restricted) as (channel, uri, workspace, project, bus):
        gateway = channel.gateway
        owner_project = workspace / "inner" if restricted else project
        owner_scope = {"project_path": str(owner_project.resolve()), "access_mode": "restricted"}
        token = gateway.tokens.issue_token(60, audience="webui")
        async with WsTestClient(uri, token=token) as owner:
            await owner.recv_ready()
            await owner.send_json({"type": "new_chat", "workspace_scope": owner_scope})
            attached = await _result(owner, "attached")
            assert attached["event"] == "attached"
            chat_id = attached["chat_id"]
            if stored == "persisted":
                await owner.send_json({"type": "message", "chat_id": chat_id, "content": "hello"})
                assert (await asyncio.wait_for(bus.consume_inbound(), timeout=5)).chat_id == chat_id
        saved = gateway.workspaces.scope_for_session_key(f"websocket:{chat_id}")
        assert saved.metadata() == owner_scope
        token = gateway.tokens.issue_token(60)
        async with WsTestClient(uri, token=token) as client:
            await client.recv_ready()
            for moved in (
                {"project_path": str(workspace), "access_mode": "restricted"},
                {"project_path": str(owner_project), "access_mode": "full"},
            ):
                for entrypoint in ("set_workspace_scope", "message"):
                    await client.send_json({
                        "type": entrypoint, "chat_id": chat_id, "content": "x",
                        "workspace_scope": moved,
                    })
                    result = await _result(client, "error")
                    assert result["detail"] == "workspace_scope_rejected"
            assert bus.inbound_size == 0
            assert gateway.workspaces.scope_for_session_key(f"websocket:{chat_id}") == saved
            await client.send_json({"type": "message", "chat_id": chat_id, "content": "read canary"})
            msg = await asyncio.wait_for(bus.consume_inbound(), timeout=5)
            assert msg.chat_id == chat_id
            assert msg.metadata[WORKSPACE_SCOPE_METADATA_KEY] == owner_scope
            if restricted:
                await _check_file_authority(msg, workspace, project, allowed=False)
            assert gateway.workspaces.scope_for_session_key(f"websocket:{chat_id}") == saved


async def test_legacy_frames_use_owner_scope_within_ceiling(tmp_path):
    async with _running_gateway(tmp_path) as (channel, uri, workspace, project, bus):
        gateway = channel.gateway
        token = gateway.tokens.issue_token(60)
        async with WsTestClient(uri, token=token) as client:
            ready = await client.recv_ready()
            chat_id = ready.chat_id
            await client.send_text("ordinary legacy message")
            msg = await asyncio.wait_for(bus.consume_inbound(), timeout=5)
            # Legacy frames carry the operator default explicitly now.
            assert msg.metadata[WORKSPACE_SCOPE_METADATA_KEY] == {
                "project_path": str(workspace.resolve()), "access_mode": "restricted",
            }
            # An owner may update a still-connected client's default chat.
            inner = {"project_path": str((workspace / "inner").resolve()), "access_mode": "restricted"}
            owner_token = gateway.tokens.issue_token(60, audience="webui")
            async with WsTestClient(uri, token=owner_token) as owner:
                await owner.recv_ready()
                await owner.send_json({
                    "type": "set_workspace_scope", "chat_id": chat_id, "workspace_scope": inner,
                })
                assert (await _result(owner, "session_updated"))["event"] == "session_updated"
            for frame in ("read canary", '{"content":"read canary"}'):
                await client.ws.send(frame)
                msg = await asyncio.wait_for(bus.consume_inbound(), timeout=5)
                assert msg.chat_id == chat_id
                assert msg.metadata[WORKSPACE_SCOPE_METADATA_KEY] == inner
                await _check_file_authority(msg, workspace, project, allowed=False)


async def test_legacy_frame_on_out_of_ceiling_stored_scope_is_clamped(tmp_path):
    """A legacy chat whose stored scope predates the ceiling runs at the default."""
    async with _running_gateway(tmp_path) as (channel, uri, workspace, project, bus):
        gateway = channel.gateway
        token = gateway.tokens.issue_token(60, audience="webui")
        async with WsTestClient(uri, token=token) as client:
            ready = await client.recv_ready()
            sessions = gateway.session_manager
            session = sessions.get_or_create(f"websocket:{ready.chat_id}")
            session.metadata[WORKSPACE_SCOPE_METADATA_KEY] = {
                "project_path": str(project), "access_mode": "full",
            }
            sessions.save(session)
            await client.send_text("read canary")
            msg = await asyncio.wait_for(bus.consume_inbound(), timeout=5)
            assert msg.metadata[WORKSPACE_SCOPE_METADATA_KEY] == {
                "project_path": str(workspace.resolve()), "access_mode": "restricted",
            }
            await _check_file_authority(msg, workspace, project, allowed=False)


@pytest.mark.parametrize("audience", ["client", "webui"])
@pytest.mark.parametrize("access_mode", ["full", "restricted"])
async def test_out_of_ceiling_stored_scope_is_clamped_on_next_turn(tmp_path, audience, access_mode):
    """A scope saved before the ceiling existed is never trusted."""
    async with _running_gateway(tmp_path) as (channel, uri, workspace, project, bus):
        gateway = channel.gateway
        sessions = gateway.session_manager
        session = sessions.get_or_create("websocket:old-topic")
        session.metadata["webui"] = True
        session.metadata[WORKSPACE_SCOPE_METADATA_KEY] = {
            "project_path": str(project), "access_mode": access_mode,
        }
        sessions.save(session)
        token = gateway.tokens.issue_token(60, audience=audience)
        async with WsTestClient(uri, token=token) as client:
            await client.recv_ready()
            await client.send_json({"type": "message", "chat_id": "old-topic", "content": "read canary"})
            msg = await asyncio.wait_for(bus.consume_inbound(), timeout=5)
            assert msg.chat_id == "old-topic"
            assert msg.metadata[WORKSPACE_SCOPE_METADATA_KEY] == {
                "project_path": str(workspace.resolve()), "access_mode": "restricted",
            }
            await _check_file_authority(msg, workspace, project, allowed=False)
        # Even replaying the raw stale metadata at the turn boundary clamps it.
        stale = {WORKSPACE_SCOPE_METADATA_KEY: {"project_path": str(project), "access_mode": access_mode}}
        scope = WorkspaceScopeResolver(workspace, default_restrict_to_workspace=True).for_turn(
            channel="websocket", message_metadata=None, session_metadata=stale,
        )
        assert scope.project_path == workspace.resolve()
        assert scope.access_mode == "restricted"


@pytest.mark.parametrize("restricted", [True, False])
async def test_client_uses_operator_config_not_owner_full_default(tmp_path, restricted):
    # A native host permits owner Full Access; that capability is not client authority.
    async with _running_gateway(tmp_path, restricted=restricted, surface="native") as (
        channel, uri, workspace, project, bus,
    ):
        write_webui_default_access_mode("full")
        for audience in ("client", "webui"):
            token = channel.gateway.tokens.issue_token(60, audience=audience)
            async with WsTestClient(uri, token=token) as client:
                await client.recv_ready()
                await client.send_json({"type": "new_chat"})
                result = await _result(client, "attached")
                assert result["event"] == "attached"
                await client.send_json({"type": "message", "chat_id": result["chat_id"], "content": "hello"})
                msg = await asyncio.wait_for(bus.consume_inbound(), timeout=5)
                # Under a restricted operator, the owner's "full" UI preference
                # does not raise the ceiling either.
                assert msg.metadata["workspace_scope"]["access_mode"] == (
                    "restricted" if restricted else "full"
                )
                await _check_file_authority(
                    msg, workspace, project, allowed=not restricted, restricted=restricted,
                )
                if not restricted:
                    (project / "canary.txt").write_text("owner-project")
                    (project / "written.txt").unlink()
