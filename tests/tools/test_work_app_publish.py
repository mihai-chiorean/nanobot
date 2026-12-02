"""MIT-2192: ``work_app_publish`` publishes a Work App from workspace files.

The model cannot emit ~50 KB of source plus ~9 KB of data as one
``work_app_update`` call, so this tool reads the payload from workspace files
and hands it to the ziggy-connectors MCP tools directly. Cover:

1. file contents reach the MCP call; ``data`` is a dict;
2. a path outside the workspace is rejected with no MCP call;
3. same bytes -> same idempotency key; changed bytes -> different key;
4. MCP tool not registered -> clear error;
5. oversize data/source rejected before any call.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp import types as mcp_types

from nanobot.agent.tools.base import ToolResult
from nanobot.agent.tools.context import ToolContext
from nanobot.agent.tools.mcp import MCPToolWrapper
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.agent.tools.work_app_publish import (
    MAX_DATA_BYTES,
    MAX_SOURCE_BYTES,
    WORK_APP_CREATE_TOOL,
    WORK_APP_POLL_TOOL,
    WORK_APP_UPDATE_TOOL,
    WorkAppPublishTool,
    idempotency_key_for,
)

UPDATE_REGISTERED_NAME = "mcp_ziggy_connectors_work_app_update"
CREATE_REGISTERED_NAME = "mcp_ziggy_connectors_work_app_create"
POLL_REGISTERED_NAME = "mcp_ziggy_connectors_work_app_poll"

#: The connector's real ``work_app_update`` input schema, mirroring
#: services/ziggy-connectors/internal/httpapi/mcp_workapps.go so the registry
#: validates every call exactly as it would against the live connector.
_WORK_APP_VERSION_PROPERTIES: dict[str, Any] = {
    "idempotency_key": {"type": "string"},
    "title": {"type": "string"},
    "source": {
        "type": "object",
        "additionalProperties": {"type": "string"},
    },
    "data": {"type": "object"},
    "actions": {"type": "array"},
}

WORK_APP_UPDATE_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"app_id": {"type": "string"}, **_WORK_APP_VERSION_PROPERTIES},
    "required": ["app_id", "idempotency_key", "title", "source", "data"],
}

WORK_APP_CREATE_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "workflow_ref": {"type": "string"},
        "name": {"type": "string"},
        **_WORK_APP_VERSION_PROPERTIES,
    },
    "required": ["workflow_ref", "name", "idempotency_key", "title", "source", "data"],
}


class _RecordingSession:
    """Fake MCP ClientSession recording how call_tool was invoked."""

    def __init__(
        self,
        *,
        poll_result: dict[str, Any] | None = None,
        fail: bool = False,
        error_text: str = "data should be object",
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self._poll_result = poll_result or {
            "version": {"version_id": "appv_" + "a" * 32, "status": "ready"}
        }
        self._fail = fail
        self._error_text = error_text

    async def call_tool(self, name: str, arguments=None, **kwargs: Any):
        self.calls.append({"name": name, "arguments": dict(arguments or {}), **kwargs})
        is_poll = name == WORK_APP_POLL_TOOL
        if self._fail and not is_poll:
            return SimpleNamespace(
                content=[mcp_types.TextContent(type="text", text=self._error_text)],
                isError=True,
            )
        if is_poll:
            text = json.dumps(self._poll_result)
        else:
            text = json.dumps(
                {
                    "app": {"app_id": "app_" + "b" * 32},
                    "version": {
                        "version_id": "appv_" + "a" * 32,
                        "status": "queued",
                    },
                }
            )
        return SimpleNamespace(
            content=[mcp_types.TextContent(type="text", text=text)],
            isError=False,
        )


def _connector_registry(
    session: _RecordingSession,
    *,
    with_poll: bool = True,
) -> ToolRegistry:
    """A registry holding real ``MCPToolWrapper``s for the Work App tools."""
    registry = ToolRegistry()
    schemas = {
        WORK_APP_UPDATE_TOOL: WORK_APP_UPDATE_INPUT_SCHEMA,
        WORK_APP_CREATE_TOOL: WORK_APP_CREATE_INPUT_SCHEMA,
    }
    for original_name, registered_name in (
        (WORK_APP_UPDATE_TOOL, UPDATE_REGISTERED_NAME),
        (WORK_APP_CREATE_TOOL, CREATE_REGISTERED_NAME),
    ):
        tool_def = SimpleNamespace(
            name=original_name,
            description=f"Connector {original_name}.",
            inputSchema=schemas[original_name],
        )
        wrapper = MCPToolWrapper(session, "ziggy_connectors", tool_def, tool_timeout=5)
        wrapper._original_name = original_name
        registry.register(wrapper)
    if with_poll:
        tool_def = SimpleNamespace(
            name=WORK_APP_POLL_TOOL,
            description="Connector poll.",
            inputSchema={"type": "object", "properties": {"app_id": {"type": "string"}}},
        )
        wrapper = MCPToolWrapper(session, "ziggy_connectors", tool_def, tool_timeout=5)
        registry.register(wrapper)
    return registry


def _make_tool(
    tmp_path: Path,
    *,
    registry: ToolRegistry | None = None,
) -> WorkAppPublishTool:
    return WorkAppPublishTool(tmp_path / "workspace", tool_registry=registry)


def _workspace(
    tmp_path: Path,
    *,
    source: bytes = b"export default function App(){return <div>deals</div>}",
    data: bytes = b'{"deals": [{"url": "https://example.com/a"}]}',
) -> Path:
    workspace = tmp_path / "workspace"
    app_dir = workspace / "acquire-app"
    (app_dir / "src").mkdir(parents=True)
    (app_dir / "src" / "App.tsx").write_bytes(source)
    (app_dir / "src" / "styles.css").write_bytes(b".card{color:red}")
    (workspace / "deals.json").write_bytes(data)
    return workspace


def _publish_args(**overrides: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "app_id": "app_" + "c" * 32,
        "title": "Acquire deals today",
        "source_dir": "acquire-app",
        "data_path": "deals.json",
    }
    args.update(overrides)
    return args


def _poll_result(status: str = "ready") -> dict[str, Any]:
    return {
        "version": {
            "version_id": "appv_" + "a" * 32,
            "status": status,
            "diagnostics": "typecheck failed" if status == "failed" else "",
        }
    }


# ---------------------------------------------------------------------------
# 1. File contents reach the MCP call; data is a dict
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_file_contents_reach_the_connector_and_data_is_a_dict(
    tmp_path: Path,
) -> None:
    session = _RecordingSession(poll_result=_poll_result("ready"))
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    _workspace(tmp_path)

    result = await tool.execute(**_publish_args())

    payload = json.loads(str(result))
    assert payload["status"] == "ready"
    assert payload["app_id"] == "app_" + "c" * 32
    update_calls = [
        call for call in session.calls if call["name"] == WORK_APP_UPDATE_TOOL
    ]
    poll_calls = [call for call in session.calls if call["name"] == WORK_APP_POLL_TOOL]
    assert len(update_calls) == 1
    assert len(poll_calls) == 1
    arguments = update_calls[0]["arguments"]
    # File contents never passed through the model, but they do reach MCP:
    assert arguments["source"] == {
        "src/App.tsx": "export default function App(){return <div>deals</div>}",
        "src/styles.css": ".card{color:red}",
    }
    # "data should be object" regression: a parsed dict, not a JSON string.
    assert isinstance(arguments["data"], dict)
    assert arguments["data"] == {
        "deals": [{"url": "https://example.com/a"}]
    }
    assert arguments["app_id"] == "app_" + "c" * 32
    assert arguments["title"] == "Acquire deals today"
    assert arguments["idempotency_key"].startswith("wap-")


@pytest.mark.asyncio
async def test_create_path_calls_work_app_create_with_workflow_ref(tmp_path: Path) -> None:
    session = _RecordingSession(poll_result=_poll_result("ready"))
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    _workspace(tmp_path)

    result = await tool.execute(**_publish_args(app_id=None, workflow_ref="acquire-daily", name="Acquire Deals"))

    payload = json.loads(str(result))
    assert payload["status"] == "ready"
    create_calls = [
        call for call in session.calls if call["name"] == WORK_APP_CREATE_TOOL
    ]
    assert len(create_calls) == 1
    arguments = create_calls[0]["arguments"]
    assert arguments["workflow_ref"] == "acquire-daily"
    assert arguments["name"] == "Acquire Deals"
    assert isinstance(arguments["data"], dict)
    assert "app_id" not in arguments


@pytest.mark.asyncio
async def test_actions_are_forwarded_to_the_connector(tmp_path: Path) -> None:
    session = _RecordingSession(poll_result=_poll_result("ready"))
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    _workspace(tmp_path)

    await tool.execute(
        **_publish_args(
            feedback_action_id="deal-feedback",
            feedback_allow_comment=True,
            open_url_action_id="open-deal",
            open_url_field="deals.*.url",
        )
    )

    (update_call,) = [
        call for call in session.calls if call["name"] == WORK_APP_UPDATE_TOOL
    ]
    assert update_call["arguments"]["actions"] == [
        {"id": "deal-feedback", "kind": "feedback", "allow_comment": True},
        {"id": "open-deal", "kind": "open_url", "allowed_url_fields": ["deals.*.url"]},
    ]


# ---------------------------------------------------------------------------
# 2. Path outside the workspace rejected, no MCP call
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_source_dir_outside_workspace_is_rejected_without_mcp_call(
    tmp_path: Path,
) -> None:
    session = _RecordingSession()
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    _workspace(tmp_path)
    outside = tmp_path / "outside-app"
    (outside / "src").mkdir(parents=True)
    (outside / "src" / "App.tsx").write_bytes(b"export default function App(){return null}")

    result = await tool.execute(**_publish_args(source_dir="../outside-app"))

    assert str(result).startswith("Error:")
    assert "outside the workspace" in str(result)
    assert session.calls == []


@pytest.mark.asyncio
async def test_data_path_outside_workspace_is_rejected_without_mcp_call(
    tmp_path: Path,
) -> None:
    session = _RecordingSession()
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    _workspace(tmp_path)
    (tmp_path / "outside-data.json").write_bytes(b"{}")

    result = await tool.execute(**_publish_args(data_path="../outside-data.json"))

    assert str(result).startswith("Error:")
    assert "outside the workspace" in str(result)
    assert session.calls == []


# ---------------------------------------------------------------------------
# 3. Same bytes -> same key; changed bytes -> different key
# ---------------------------------------------------------------------------


def test_same_bytes_produce_the_same_idempotency_key(tmp_path: Path) -> None:
    first = idempotency_key_for(b"source-a", b'{"x":1}')
    second = idempotency_key_for(b"source-a", b'{"x":1}')
    assert first == second
    assert first.startswith("wap-")
    # 16-128 restricted characters (connector validation.go).
    assert len(first) == 36
    assert all(ch.isalnum() or ch in "._:-" for ch in first)


def test_changed_bytes_produce_a_different_idempotency_key(tmp_path: Path) -> None:
    source = b"export default function App(){return null}"
    data = b'{"x":1}'
    assert idempotency_key_for(source, data) != idempotency_key_for(b"source-changed", data)
    assert idempotency_key_for(source, data) != idempotency_key_for(source, b'{"x":2}')


@pytest.mark.asyncio
async def test_key_is_stable_across_calls_and_changes_with_file_bytes(
    tmp_path: Path,
) -> None:
    session = _RecordingSession(poll_result=_poll_result("ready"))
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    workspace = _workspace(tmp_path)

    await tool.execute(**_publish_args())
    await tool.execute(**_publish_args())

    keys = [
        call["arguments"]["idempotency_key"]
        for call in session.calls
        if call["name"] == WORK_APP_UPDATE_TOOL
    ]
    assert keys[0] == keys[1]

    (workspace / "acquire-app" / "src" / "App.tsx").write_bytes(
        b"export default function App(){return <div>changed</div>}"
    )
    await tool.execute(**_publish_args())
    keys = [
        call["arguments"]["idempotency_key"]
        for call in session.calls
        if call["name"] == WORK_APP_UPDATE_TOOL
    ]
    assert keys[1] != keys[2]


# ---------------------------------------------------------------------------
# 4. MCP tool not registered -> clear error
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_update_tool_is_a_clear_error(tmp_path: Path) -> None:
    session = _RecordingSession()
    registry = ToolRegistry()  # nothing registered
    tool = _make_tool(tmp_path, registry=registry)
    _workspace(tmp_path)

    result = await tool.execute(**_publish_args())

    assert str(result).startswith("Error:")
    assert WORK_APP_UPDATE_TOOL in str(result)
    assert "Nothing was published" in str(result)
    assert session.calls == []


@pytest.mark.asyncio
async def test_missing_create_tool_is_a_clear_error(tmp_path: Path) -> None:
    session = _RecordingSession()
    registry = ToolRegistry()
    tool = _make_tool(tmp_path, registry=registry)
    _workspace(tmp_path)

    result = await tool.execute(**_publish_args(app_id=None, workflow_ref="w", name="N"))

    assert str(result).startswith("Error:")
    assert WORK_APP_CREATE_TOOL in str(result)
    assert "Nothing was published" in str(result)
    assert session.calls == []


@pytest.mark.asyncio
async def test_missing_poll_tool_still_reports_publication(tmp_path: Path) -> None:
    session = _RecordingSession(poll_result=_poll_result("ready"))
    registry = _connector_registry(session, with_poll=False)
    tool = _make_tool(tmp_path, registry=registry)
    _workspace(tmp_path)

    result = await tool.execute(**_publish_args())

    assert not str(result).startswith("Error:")
    assert WORK_APP_POLL_TOOL in str(result)
    assert "app_" in str(result)


# ---------------------------------------------------------------------------
# 5. Oversize data/source rejected before any call
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oversize_data_is_rejected_before_any_call(tmp_path: Path) -> None:
    session = _RecordingSession()
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    workspace = _workspace(tmp_path)
    (workspace / "deals.json").write_bytes(b'{"pad":"' + b"x" * (MAX_DATA_BYTES + 1) + b'"}')

    result = await tool.execute(**_publish_args())

    assert str(result).startswith("Error:")
    assert "2 MiB" in str(result)
    assert session.calls == []


@pytest.mark.asyncio
async def test_oversize_source_is_rejected_before_any_call(tmp_path: Path) -> None:
    session = _RecordingSession()
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    workspace = _workspace(tmp_path)
    (workspace / "acquire-app" / "src" / "big.ts").write_bytes(b"x" * (MAX_SOURCE_BYTES + 1))

    result = await tool.execute(**_publish_args())

    assert str(result).startswith("Error:")
    assert "512 KiB" in str(result)
    assert session.calls == []


@pytest.mark.asyncio
async def test_more_than_32_source_files_is_rejected(tmp_path: Path) -> None:
    session = _RecordingSession()
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    workspace = _workspace(tmp_path)
    src = workspace / "acquire-app" / "src"
    for index in range(33):
        (src / f"mod{index:02}.ts").write_bytes(b"export const x = 1;")

    result = await tool.execute(**_publish_args())

    assert str(result).startswith("Error:")
    assert "32" in str(result)
    assert session.calls == []


@pytest.mark.asyncio
async def test_non_object_data_is_rejected_before_any_call(tmp_path: Path) -> None:
    session = _RecordingSession()
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    workspace = _workspace(tmp_path)
    (workspace / "deals.json").write_bytes(b'["not","an","object"]')

    result = await tool.execute(**_publish_args())

    assert str(result).startswith("Error:")
    assert "JSON object" in str(result)
    assert session.calls == []


# ---------------------------------------------------------------------------
# Polling behaviour and tool surface
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_build_surfaces_diagnostics(tmp_path: Path, monkeypatch) -> None:
    session = _RecordingSession(poll_result=_poll_result("failed"))
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    _workspace(tmp_path)

    result = await tool.execute(**_publish_args())

    assert isinstance(result, ToolResult) and result.is_error
    assert "typecheck failed" in str(result)


@pytest.mark.asyncio
async def test_poll_retries_until_terminal_state(tmp_path: Path, monkeypatch) -> None:
    session = _RecordingSession(poll_result=_poll_result("building"))
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    _workspace(tmp_path)

    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("nanobot.agent.tools.work_app_publish.asyncio.sleep", fake_sleep)
    # Flip to ready after the first poll.
    original_call_tool = session.call_tool

    async def call_tool(name, arguments=None, **kwargs):
        result = await original_call_tool(name, arguments=arguments, **kwargs)
        if name == WORK_APP_POLL_TOOL and len(session.calls) >= 2:
            session._poll_result = _poll_result("ready")
        return result

    monkeypatch.setattr(session, "call_tool", call_tool)
    result = await tool.execute(**_publish_args())

    payload = json.loads(str(result))
    assert payload["status"] == "ready"
    assert len(sleeps) >= 1
    assert all(seconds == 5.0 for seconds in sleeps)


def test_tool_is_discovered_and_gated_on_the_registry(tmp_path: Path) -> None:
    from nanobot.agent.tools.loader import ToolLoader

    assert "WorkAppPublishTool" in {cls.__name__ for cls in ToolLoader().discover()}
    ctx = ToolContext(config=None, workspace=str(tmp_path))
    assert WorkAppPublishTool.enabled(ctx) is False
    registry = ToolRegistry()
    ctx = ToolContext(config=None, workspace=str(tmp_path), tool_registry=registry)
    assert WorkAppPublishTool.enabled(ctx) is True
