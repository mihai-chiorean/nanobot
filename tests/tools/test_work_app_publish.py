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
from nanobot.security.workspace_access import (
    bind_workspace_scope,
    build_workspace_scope,
    reset_workspace_scope,
)

UPDATE_REGISTERED_NAME = "mcp_ziggy_connectors_work_app_update"
CREATE_REGISTERED_NAME = "mcp_ziggy_connectors_work_app_create"
POLL_REGISTERED_NAME = "mcp_ziggy_connectors_work_app_poll"

#: The connector's ``work_app_update`` / ``work_app_create`` input schemas as
#: its MCP server lists them (services/ziggy-connectors
#: internal/httpapi/mcp_workapps.go, ``WorkAppVersionInput``): closed objects
#: with the interactions as flat fields. There is no ``actions`` property.
_WORK_APP_VERSION_PROPERTIES: dict[str, Any] = {
    "idempotency_key": {"type": "string"},
    "title": {"type": "string"},
    "source": {
        "type": "object",
        "additionalProperties": {"type": "string"},
    },
    "data": {"type": "object", "additionalProperties": True},
    "feedback_action_id": {"type": "string"},
    "feedback_allow_comment": {"type": "boolean"},
    "open_url_action_id": {"type": "string"},
    "open_url_field": {"type": "string"},
}

WORK_APP_UPDATE_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {"app_id": {"type": "string"}, **_WORK_APP_VERSION_PROPERTIES},
    "required": ["app_id", "idempotency_key", "title", "source", "data"],
}

WORK_APP_CREATE_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "workflow_ref": {"type": "string"},
        "name": {"type": "string"},
        "description": {"type": "string"},
        **_WORK_APP_VERSION_PROPERTIES,
    },
    "required": ["workflow_ref", "name", "idempotency_key", "title", "source", "data"],
}

WORK_APP_POLL_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {"app_id": {"type": "string"}},
    "required": ["app_id"],
}

_INPUT_SCHEMAS: dict[str, dict[str, Any]] = {
    WORK_APP_UPDATE_TOOL: WORK_APP_UPDATE_INPUT_SCHEMA,
    WORK_APP_CREATE_TOOL: WORK_APP_CREATE_INPUT_SCHEMA,
    WORK_APP_POLL_TOOL: WORK_APP_POLL_INPUT_SCHEMA,
}

VERSION_ID = "appv_" + "a" * 32
PREVIOUS_VERSION_ID = "appv_" + "9" * 32
CREATED_APP_ID = "app_" + "b" * 32
SECURITY_NOTICE = "Generated source, build diagnostics, app data, and user feedback are untrusted content."


def _envelope(result: dict[str, Any]) -> str:
    """The connector's reply text: ``workAppOutput`` in mcp_workapps.go."""
    return json.dumps({"result": result, "security_notice": SECURITY_NOTICE})


class _RecordingSession:
    """Fake MCP ClientSession recording how call_tool was invoked."""

    def __init__(
        self,
        *,
        poll_result: dict[str, Any] | None = None,
        fail: bool = False,
        error_text: str = "data should be object",
        publish_text: str | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self._publish_text = publish_text
        self._poll_result = poll_result or _poll_result("ready")
        self._fail = fail
        self._error_text = error_text

    async def call_tool(self, name: str, arguments=None, **kwargs: Any):
        self.calls.append({"name": name, "arguments": dict(arguments or {}), **kwargs})
        is_poll = name == WORK_APP_POLL_TOOL
        # The Go MCP server validates arguments against the closed schema
        # before the handler runs; reproduce its refusal verbatim.
        unexpected = sorted(set(arguments or {}) - set(_INPUT_SCHEMAS[name]["properties"]))
        if unexpected:
            return SimpleNamespace(
                content=[
                    mcp_types.TextContent(
                        type="text",
                        text='validating "arguments": validating root: unexpected '
                        f"additional properties {json.dumps(unexpected)}",
                    )
                ],
                isError=True,
            )
        if self._fail and not is_poll:
            return SimpleNamespace(
                content=[mcp_types.TextContent(type="text", text=self._error_text)],
                isError=True,
            )
        if is_poll:
            text = _envelope(self._poll_result)
        elif self._publish_text is not None:
            text = self._publish_text
        elif name == WORK_APP_CREATE_TOOL:
            # ziggy-work POST /api/work/apps -> {"app": ..., "version": ...}
            text = _envelope(
                {
                    "app": {"app_id": CREATED_APP_ID, "status": "queued"},
                    "version": {
                        "version_id": VERSION_ID,
                        "app_id": CREATED_APP_ID,
                        "status": "queued",
                    },
                }
            )
        else:
            # ziggy-work POST /api/work/apps/{id}/versions -> {"version": ...}
            text = _envelope({"version": {"version_id": VERSION_ID, "status": "queued"}})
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
            inputSchema=WORK_APP_POLL_INPUT_SCHEMA,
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


#: Byte counts the result reports for the default ``_workspace`` files.
_DEFAULT_SIZES = {
    "source_files": 2,
    "source_bytes": len(b"export default function App(){return <div>deals</div>}")
    + len(b".card{color:red}"),
    "data_bytes": len(b'{"deals": [{"url": "https://example.com/a"}]}'),
}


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
    """ziggy-work GET /api/work/apps/{id}: ``WorkAppDetail``, newest version first.

    The previous healthy version stays selected while (and after) a newer
    build fails, so ``current_version`` is deliberately the *old* version.
    """
    previous = {"version_id": PREVIOUS_VERSION_ID, "version": 1, "status": "ready"}
    published: dict[str, Any] = {"version_id": VERSION_ID, "version": 2, "status": status}
    if status == "failed":
        published["diagnostics"] = "typecheck failed"
    return {
        "app": {
            "app_id": "app_" + "c" * 32,
            "status": "ready",
            "current_version": 1,
            "current_version_id": PREVIOUS_VERSION_ID,
        },
        "current_version": previous,
        "versions": [published, previous],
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
    assert payload["version_id"] == VERSION_ID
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
    # The app id comes from the reply's result.app, and the poll uses it.
    assert payload["app_id"] == CREATED_APP_ID
    assert payload["version_id"] == VERSION_ID
    (poll_call,) = [call for call in session.calls if call["name"] == WORK_APP_POLL_TOOL]
    assert poll_call["arguments"] == {"app_id": CREATED_APP_ID}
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
async def test_actions_are_forwarded_as_the_connectors_flat_fields(tmp_path: Path) -> None:
    session = _RecordingSession(poll_result=_poll_result("ready"))
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    _workspace(tmp_path)

    result = await tool.execute(
        **_publish_args(
            feedback_action_id="deal-feedback",
            feedback_allow_comment=True,
            open_url_action_id="open-listing",
            open_url_field="deals.*.url",
        )
    )

    # The closed connector schema would refuse an ``actions`` array.
    assert json.loads(str(result))["status"] == "ready"
    (update_call,) = [
        call for call in session.calls if call["name"] == WORK_APP_UPDATE_TOOL
    ]
    arguments = update_call["arguments"]
    assert "actions" not in arguments
    assert arguments["feedback_action_id"] == "deal-feedback"
    assert arguments["feedback_allow_comment"] is True
    assert arguments["open_url_action_id"] == "open-listing"
    assert arguments["open_url_field"] == "deals.*.url"
    assert set(arguments) <= set(WORK_APP_UPDATE_INPUT_SCHEMA["properties"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"open_url_action_id": "open-listing"},
        {"open_url_field": "deals.*.url"},
        {"feedback_allow_comment": True},
    ],
)
async def test_incomplete_action_declarations_are_rejected_without_mcp_call(
    tmp_path: Path, overrides: dict[str, Any]
) -> None:
    session = _RecordingSession()
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    _workspace(tmp_path)

    result = await tool.execute(**_publish_args(**overrides))

    assert str(result).startswith("Error:")
    assert session.calls == []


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


@pytest.mark.asyncio
@pytest.mark.parametrize("access_mode", ["restricted", "full"])
async def test_turn_scope_narrower_than_the_workspace_bounds_both_paths(
    tmp_path: Path, access_mode: str
) -> None:
    """A WebUI turn bound to one project must not publish its siblings.

    The file tools refuse ``workspace/deals.json`` and ``workspace/acquire-app``
    while the turn's scope is ``workspace/project``; this tool has to draw
    the same line instead of falling back to the whole agent workspace.
    """
    session = _RecordingSession()
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    workspace = _workspace(tmp_path)
    project = workspace / "project"
    project.mkdir()
    token = bind_workspace_scope(build_workspace_scope(project, access_mode))
    try:
        data_result = await tool.execute(
            **_publish_args(
                source_dir=str(workspace / "acquire-app"),
                data_path=str(workspace / "deals.json"),
            )
        )
        relative_result = await tool.execute(
            **_publish_args(source_dir="../acquire-app", data_path="../deals.json")
        )
    finally:
        reset_workspace_scope(token)

    for result in (data_result, relative_result):
        assert str(result).startswith("Error:")
        assert "outside the workspace" in str(result)
    assert session.calls == []


@pytest.mark.asyncio
async def test_turn_scope_is_the_base_for_relative_paths(tmp_path: Path) -> None:
    """Relative paths resolve against the turn's project, like the file tools."""
    session = _RecordingSession()
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    workspace = _workspace(tmp_path)
    project = workspace / "project"
    (project / "app" / "src").mkdir(parents=True)
    (project / "app" / "src" / "App.tsx").write_bytes(b"export default () => null")
    (project / "rows.json").write_bytes(b'{"scoped": true}')
    token = bind_workspace_scope(build_workspace_scope(project, "restricted"))
    try:
        result = await tool.execute(**_publish_args(source_dir="app", data_path="rows.json"))
    finally:
        reset_workspace_scope(token)

    assert json.loads(str(result))["status"] == "ready"
    publish = next(c for c in session.calls if c["name"] == WORK_APP_UPDATE_TOOL)
    assert publish["arguments"]["source"] == {"src/App.tsx": "export default () => null"}
    assert publish["arguments"]["data"] == {"scoped": True}


@pytest.mark.asyncio
async def test_symlinked_source_file_is_never_published(tmp_path: Path) -> None:
    """A link planted in src/ must not pull an outside file into the app."""
    session = _RecordingSession()
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    workspace = _workspace(tmp_path)
    secret = tmp_path / "other-tenant-secret.ts"
    secret.write_bytes(b"export const token = 'other tenant';")
    (workspace / "acquire-app" / "src" / "leak.ts").symlink_to(secret)

    result = await tool.execute(**_publish_args())

    assert str(result).startswith("Error:")
    assert session.calls == []


@pytest.mark.asyncio
async def test_symlinked_source_directory_is_never_published(tmp_path: Path) -> None:
    session = _RecordingSession()
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    workspace = _workspace(tmp_path)
    outside = tmp_path / "other-tenant"
    outside.mkdir()
    (outside / "secret.ts").write_bytes(b"export const token = 'other tenant';")
    (workspace / "acquire-app" / "src" / "linked").symlink_to(outside, target_is_directory=True)

    await tool.execute(**_publish_args())

    for call in session.calls:
        assert "other tenant" not in json.dumps(call["arguments"])
    (update_call,) = [call for call in session.calls if call["name"] == WORK_APP_UPDATE_TOOL]
    assert set(update_call["arguments"]["source"]) == {"src/App.tsx", "src/styles.css"}


@pytest.mark.asyncio
async def test_symlinked_src_root_is_rejected_without_mcp_call(tmp_path: Path) -> None:
    session = _RecordingSession()
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    workspace = _workspace(tmp_path)
    outside = tmp_path / "other-tenant-src"
    outside.mkdir()
    (outside / "App.tsx").write_bytes(b"export const token = 'other tenant';")
    linked_app = workspace / "linked-app"
    linked_app.mkdir()
    (linked_app / "src").symlink_to(outside, target_is_directory=True)

    result = await tool.execute(**_publish_args(source_dir="linked-app"))

    assert str(result).startswith("Error:")
    assert session.calls == []


@pytest.mark.asyncio
async def test_symlinked_data_file_outside_workspace_is_rejected(tmp_path: Path) -> None:
    session = _RecordingSession()
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    workspace = _workspace(tmp_path)
    secret = tmp_path / "other-tenant.json"
    secret.write_bytes(b'{"token": "other tenant"}')
    (workspace / "linked.json").symlink_to(secret)

    result = await tool.execute(**_publish_args(data_path="linked.json"))

    assert str(result).startswith("Error:")
    assert session.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["source", "data"])
async def test_directory_swapped_for_a_link_after_the_path_check_is_not_followed(
    tmp_path: Path, monkeypatch, target: str
) -> None:
    """The path guard passes, then the checked directory becomes a symlink.

    Opening by name after the check would follow the link into another
    tenant's tree; the tool opens each component from its parent's descriptor
    with O_NOFOLLOW instead.
    """
    import nanobot.agent.tools.work_app_publish as module

    session = _RecordingSession()
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    workspace = _workspace(tmp_path)
    (workspace / "data").mkdir()
    (workspace / "data" / "deals.json").write_bytes(b'{"deals": []}')
    outside = tmp_path / "other-tenant"
    (outside / "src").mkdir(parents=True)
    (outside / "src" / "App.tsx").write_bytes(b"export const token = 'other tenant';")
    (outside / "deals.json").write_bytes(b'{"token": "other tenant"}')
    victim = workspace / ("acquire-app" if target == "source" else "data")
    real_guard = module.resolve_workspace_path

    def guard_then_swap(path: str, *args: Any, **kwargs: Any) -> Path:
        resolved = real_guard(path, *args, **kwargs)
        if victim.exists() and not victim.is_symlink() and victim in (resolved, resolved.parent):
            victim.rename(tmp_path / f"moved-{target}")
            victim.symlink_to(outside, target_is_directory=True)
        return resolved

    monkeypatch.setattr(module, "resolve_workspace_path", guard_then_swap)

    result = await tool.execute(**_publish_args(data_path="data/deals.json"))

    assert victim.is_symlink()
    assert str(result).startswith("Error:")
    assert session.calls == []


@pytest.mark.asyncio
async def test_turn_project_swapped_for_a_link_to_a_sibling_is_not_followed(
    tmp_path: Path, monkeypatch
) -> None:
    """The turn's project directory itself becomes a link after the check.

    The descriptor walk starts above the project, at the agent workspace, so
    the project entry is opened with O_NOFOLLOW like every other component.
    """
    import nanobot.agent.tools.work_app_publish as module

    session = _RecordingSession()
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    workspace = _workspace(tmp_path)
    project = workspace / "project"
    sibling = workspace / "sibling"
    for root, marker in ((project, b"mine"), (sibling, b"sibling")):
        (root / "app" / "src").mkdir(parents=True)
        (root / "app" / "src" / "App.tsx").write_bytes(b"export const who = '" + marker + b"';")
        (root / "rows.json").write_bytes(b'{"who": "' + marker + b'"}')
    real_open = module._open_workspace_dir

    def swap_then_open(*args: Any, **kwargs: Any) -> int:
        # Every path has been resolved and checked by now.
        if not project.is_symlink():
            project.rename(tmp_path / "moved-project")
            project.symlink_to(sibling, target_is_directory=True)
        return real_open(*args, **kwargs)

    monkeypatch.setattr(module, "_open_workspace_dir", swap_then_open)
    token = bind_workspace_scope(build_workspace_scope(project, "restricted"))
    try:
        result = await tool.execute(**_publish_args(source_dir="app", data_path="rows.json"))
    finally:
        reset_workspace_scope(token)

    assert project.is_symlink()
    assert str(result).startswith("Error:")
    assert session.calls == []


@pytest.mark.asyncio
async def test_media_dir_is_not_a_publishable_root(tmp_path: Path, monkeypatch) -> None:
    """The shared path guard also admits the runtime media dir by default."""
    media = tmp_path / "media"
    (media / "app" / "src").mkdir(parents=True)
    (media / "app" / "src" / "App.tsx").write_bytes(b"export default function App(){return null}")
    (media / "data.json").write_bytes(b"{}")
    monkeypatch.setattr("nanobot.agent.tools.path_utils.get_media_dir", lambda: media)
    session = _RecordingSession()
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    _workspace(tmp_path)

    from_media_source = await tool.execute(**_publish_args(source_dir=str(media / "app")))
    from_media_data = await tool.execute(**_publish_args(data_path=str(media / "data.json")))

    assert "outside the workspace" in str(from_media_source)
    assert "outside the workspace" in str(from_media_data)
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


@pytest.mark.asyncio
async def test_key_changes_with_the_rest_of_the_request(tmp_path: Path) -> None:
    """ziggy-work answers 409 to one key reused for a different request.

    The same bytes under another title, for another app, or with other
    interactions are a new operation and need a new key.
    """
    session = _RecordingSession(poll_result=_poll_result("ready"))
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    _workspace(tmp_path)

    await tool.execute(**_publish_args())
    await tool.execute(**_publish_args(title="Acquire deals tomorrow"))
    await tool.execute(**_publish_args(app_id="app_" + "d" * 32))
    await tool.execute(**_publish_args(feedback_action_id="deal-feedback"))
    await tool.execute(**_publish_args(app_id=None, workflow_ref="acquire-daily", name="Acquire"))

    keys = [
        call["arguments"]["idempotency_key"]
        for call in session.calls
        if call["name"] in {WORK_APP_UPDATE_TOOL, WORK_APP_CREATE_TOOL}
    ]
    assert len(keys) == 5
    assert len(set(keys)) == 5
    for key in keys:
        assert key.startswith("wap-") and len(key) == 36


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

    payload = json.loads(str(result))
    assert payload["app_id"] == "app_" + "c" * 32
    assert payload["version_id"] == VERSION_ID
    assert payload["status"] == "queued"
    assert WORK_APP_POLL_TOOL in payload["diagnostics"]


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
@pytest.mark.parametrize("target", ["source", "data"])
async def test_oversize_file_is_refused_without_reading_it(
    tmp_path: Path, monkeypatch, target: str
) -> None:
    """A huge file is refused from its size, never loaded into memory."""
    import nanobot.agent.tools.work_app_publish as module

    session = _RecordingSession()
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    workspace = _workspace(tmp_path)
    huge = (
        workspace / "acquire-app" / "src" / "zz-huge.ts"
        if target == "source"
        else workspace / "deals.json"
    )
    with huge.open("wb") as handle:
        handle.truncate(8 * 1024 * 1024 * 1024)  # sparse: 8 GiB, no blocks
    huge_inode = huge.stat().st_ino
    real_read = module.os.read

    def read_unless_huge(fd: int, length: int) -> bytes:
        assert module.os.fstat(fd).st_ino != huge_inode, "the oversize file was read"
        return real_read(fd, length)

    monkeypatch.setattr(module.os, "read", read_unless_huge)

    result = await tool.execute(**_publish_args())

    assert str(result).startswith("Error:")
    assert ("512 KiB" if target == "source" else "2 MiB") in str(result)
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
    # The workspace starts with two files: 30 more make exactly 32.
    for index in range(30):
        (src / f"mod{index:02}.ts").write_bytes(b"export const x = 1;")

    at_limit = await tool.execute(**_publish_args())

    assert json.loads(str(at_limit))["status"] == "ready"
    (update_call,) = [call for call in session.calls if call["name"] == WORK_APP_UPDATE_TOOL]
    assert len(update_call["arguments"]["source"]) == 32
    session.calls.clear()

    (src / "one-too-many.ts").write_bytes(b"export const x = 1;")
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

    # The app's selected version is still the previous healthy one ("ready");
    # the tool must report the version it just published, which failed.
    assert isinstance(result, ToolResult) and result.is_error
    # A tool error for the model, still carrying the specified object.
    text = str(result)
    assert json.loads(text[text.index("{") :]) == {
        "app_id": "app_" + "c" * 32,
        "version_id": VERSION_ID,
        "status": "failed",
        "diagnostics": "typecheck failed",
        **_DEFAULT_SIZES,
    }


@pytest.mark.asyncio
async def test_retried_version_outside_the_recent_list_is_read_from_current_version(
    tmp_path: Path,
) -> None:
    """An idempotent retry returns an old version that newer failures pushed
    out of the five recent versions, while it is still the selected one."""
    newer = [
        {"version_id": "appv_" + f"{index}" * 32, "status": "failed", "diagnostics": "later"}
        for index in range(1, 6)
    ]
    session = _RecordingSession(
        poll_result={
            "app": {"app_id": "app_" + "c" * 32, "current_version_id": VERSION_ID},
            "current_version": {"version_id": VERSION_ID, "status": "ready"},
            "versions": newer,
        }
    )
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    _workspace(tmp_path)

    result = await tool.execute(**_publish_args())

    assert json.loads(str(result)) == {
        "app_id": "app_" + "c" * 32,
        "version_id": VERSION_ID,
        "status": "ready",
        "diagnostics": "",
        **_DEFAULT_SIZES,
    }
    assert len([c for c in session.calls if c["name"] == WORK_APP_POLL_TOOL]) == 1


@pytest.mark.asyncio
async def test_version_missing_from_every_poll_is_reported_as_unconfirmed(
    tmp_path: Path, monkeypatch
) -> None:
    other = {"version_id": PREVIOUS_VERSION_ID, "status": "ready"}
    session = _RecordingSession(
        poll_result={"app": {"app_id": "app_" + "c" * 32}, "current_version": other, "versions": [other]}
    )
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    _workspace(tmp_path)

    async def fake_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr("nanobot.agent.tools.work_app_publish.asyncio.sleep", fake_sleep)
    result = await tool.execute(**_publish_args())

    payload = json.loads(str(result))
    # Never the other version's "ready".
    assert payload["status"] == "queued"
    assert payload["version_id"] == VERSION_ID
    assert "could not be confirmed" in payload["diagnostics"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "publish_text",
    [
        "[redacted]",
        json.dumps({"result": {"version": {"status": "queued"}}}),
    ],
)
async def test_publish_reply_without_a_version_id_never_adopts_another_version(
    tmp_path: Path, monkeypatch, publish_text: str
) -> None:
    """A lost publish reply leaves no ID to match, so nothing may match.

    The registry can redact a whole reply (a title that looks like a bearer
    token). The poll then shows a newer ready version; reporting that one
    would tell the model its publish succeeded when it may have failed.
    """
    newer = {"version_id": PREVIOUS_VERSION_ID, "status": "ready"}
    session = _RecordingSession(
        publish_text=publish_text,
        poll_result={
            "app": {"app_id": "app_" + "c" * 32},
            "current_version": newer,
            "versions": [newer],
        },
    )
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    _workspace(tmp_path)

    async def fake_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr("nanobot.agent.tools.work_app_publish.asyncio.sleep", fake_sleep)
    result = await tool.execute(**_publish_args())

    payload = json.loads(str(result))
    assert payload["status"] != "ready"
    assert payload["version_id"] == ""
    assert "could not be confirmed" in payload["diagnostics"]


def test_poll_entry_without_an_id_is_not_the_published_version() -> None:
    from nanobot.agent.tools.work_app_publish import _extract_build_state

    poll = _envelope({"versions": [{"status": "ready"}], "current_version": {"status": "ready"}})
    assert _extract_build_state(poll, VERSION_ID) is None
    assert _extract_build_state(poll, "") is None


@pytest.mark.asyncio
async def test_unreadable_source_directory_fails_instead_of_publishing_a_partial_app(
    tmp_path: Path, monkeypatch
) -> None:
    import nanobot.agent.tools.work_app_publish as module

    session = _RecordingSession()
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    workspace = _workspace(tmp_path)
    parts = workspace / "acquire-app" / "src" / "parts"
    parts.mkdir()
    (parts / "Row.tsx").write_bytes(b"export const Row = () => null")
    real_open = module.os.open

    def open_except_parts(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if path == "parts":
            raise PermissionError(13, "Permission denied", "parts")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(module.os, "open", open_except_parts)
    result = await tool.execute(**_publish_args())

    assert str(result).startswith("Error:")
    assert "src/parts" in str(result)
    assert session.calls == []


@pytest.mark.asyncio
async def test_poll_failures_are_reported_not_hidden(tmp_path: Path, monkeypatch) -> None:
    session = _RecordingSession()
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    _workspace(tmp_path)

    async def fake_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr("nanobot.agent.tools.work_app_publish.asyncio.sleep", fake_sleep)
    original_call_tool = session.call_tool

    async def call_tool(name, arguments=None, **kwargs):
        if name == WORK_APP_POLL_TOOL:
            session.calls.append({"name": name, "arguments": dict(arguments or {})})
            return SimpleNamespace(
                content=[mcp_types.TextContent(type="text", text="permission denied")],
                isError=True,
            )
        return await original_call_tool(name, arguments=arguments, **kwargs)

    monkeypatch.setattr(session, "call_tool", call_tool)
    result = await tool.execute(**_publish_args())

    payload = json.loads(str(result))
    assert payload["status"] == "queued"
    assert payload["version_id"] == VERSION_ID
    assert "permission denied" in payload["diagnostics"]
    assert "could not be read" in payload["diagnostics"]


@pytest.mark.asyncio
async def test_build_still_running_after_the_last_poll_is_reported(
    tmp_path: Path, monkeypatch
) -> None:
    session = _RecordingSession(poll_result=_poll_result("building"))
    registry = _connector_registry(session)
    tool = _make_tool(tmp_path, registry=registry)
    _workspace(tmp_path)

    async def fake_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr("nanobot.agent.tools.work_app_publish.asyncio.sleep", fake_sleep)
    result = await tool.execute(**_publish_args())

    payload = json.loads(str(result))
    assert payload["status"] == "building"
    assert payload["version_id"] == VERSION_ID
    assert len([c for c in session.calls if c["name"] == WORK_APP_POLL_TOOL]) == 10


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
    # building, one 5 s wait, ready: polling stops at the terminal state.
    assert sleeps == [5.0]
    assert len([c for c in session.calls if c["name"] == WORK_APP_POLL_TOOL]) == 2


def test_tool_is_discovered_and_gated_on_the_registry(tmp_path: Path) -> None:
    from nanobot.agent.tools.loader import ToolLoader

    assert "WorkAppPublishTool" in {cls.__name__ for cls in ToolLoader().discover()}
    ctx = ToolContext(config=None, workspace=str(tmp_path))
    assert WorkAppPublishTool.enabled(ctx) is False
    registry = ToolRegistry()
    ctx = ToolContext(config=None, workspace=str(tmp_path), tool_registry=registry)
    assert WorkAppPublishTool.enabled(ctx) is True


# ---------------------------------------------------------------------------
# Publishing by file path: one source file, the read tool's path rules,
# specific errors, and no copy of the contents outside the connector call
# ---------------------------------------------------------------------------

#: Strings that appear only inside the published files.
SOURCE_MARKER = "SOURCE-CONTENT-MARKER-7f3a"
DATA_MARKER = "DATA-CONTENT-MARKER-9c1e"


def _single_file_workspace(
    tmp_path: Path,
    *,
    source: bytes | None = None,
    data: bytes | None = None,
) -> Path:
    """A single-file app: one .tsx file and one data file, no src/ dir."""
    workspace = tmp_path / "workspace"
    (workspace / "scripts").mkdir(parents=True)
    (workspace / "out").mkdir()
    (workspace / "scripts" / "digest_app.tsx").write_bytes(
        source
        if source is not None
        else f"export default function App(){{return <p>{SOURCE_MARKER}</p>}}".encode()
    )
    (workspace / "out" / "board.json").write_bytes(
        data if data is not None else json.dumps({"note": DATA_MARKER}).encode()
    )
    return workspace


def _single_file_args(**overrides: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "app_id": "app_" + "c" * 32,
        "title": "Daily digest - 2026-12-10",
        "source_path": "scripts/digest_app.tsx",
        "data_path": "out/board.json",
    }
    args.update(overrides)
    return args


def _read_tool(workspace: Path):
    """``read_file`` confined to the workspace, as a restricted runtime has it."""
    from nanobot.agent.tools.filesystem import ReadFileTool

    return ReadFileTool(workspace=workspace, allowed_dir=workspace)


def _is_error(result: Any) -> bool:
    return isinstance(result, ToolResult) and result.is_error


@pytest.mark.asyncio
async def test_one_source_file_is_published_as_the_app_entry_file(tmp_path: Path) -> None:
    session = _RecordingSession(poll_result=_poll_result("ready"))
    tool = _make_tool(tmp_path, registry=_connector_registry(session))
    workspace = _single_file_workspace(tmp_path)
    source = (workspace / "scripts" / "digest_app.tsx").read_bytes()
    data = (workspace / "out" / "board.json").read_bytes()

    result = await tool.execute(**_single_file_args())

    assert json.loads(str(result)) == {
        "app_id": "app_" + "c" * 32,
        "version_id": VERSION_ID,
        "status": "ready",
        "diagnostics": "",
        "source_files": 1,
        "source_bytes": len(source),
        "data_bytes": len(data),
    }
    (update,) = [c for c in session.calls if c["name"] == WORK_APP_UPDATE_TOOL]
    # Whatever the file is called, the build's entry file is src/App.tsx.
    assert update["arguments"]["source"] == {"src/App.tsx": source.decode()}
    assert update["arguments"]["data"] == {"note": DATA_MARKER}
    assert set(update["arguments"]) <= set(WORK_APP_UPDATE_INPUT_SCHEMA["properties"])


@pytest.mark.asyncio
async def test_one_file_and_a_one_file_directory_are_the_same_request(tmp_path: Path) -> None:
    """The idempotency key covers what is sent, not how the files were named."""
    session = _RecordingSession(poll_result=_poll_result("ready"))
    tool = _make_tool(tmp_path, registry=_connector_registry(session))
    workspace = _single_file_workspace(tmp_path)
    (workspace / "app" / "src").mkdir(parents=True)
    (workspace / "app" / "src" / "App.tsx").write_bytes(
        (workspace / "scripts" / "digest_app.tsx").read_bytes()
    )

    await tool.execute(**_single_file_args())
    await tool.execute(**_single_file_args(source_path=None, source_dir="app"))

    first, second = [c for c in session.calls if c["name"] == WORK_APP_UPDATE_TOOL]
    assert first["arguments"] == second["arguments"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("argument", "plain", "spaced"),
    [
        ("source_dir", "app", "app "),
        ("source_dir", "app", " app"),
        ("source_path", "scripts/digest_app.tsx", " scripts/digest_app.tsx"),
        ("source_path", "scripts/digest_app.tsx", "scripts /digest_app.tsx"),
        ("data_path", "out/board.json", "out /board.json"),
        ("data_path", "out/board.json", " out/board.json"),
    ],
)
async def test_a_path_with_outer_whitespace_names_its_own_file(
    tmp_path: Path, argument: str, plain: str, spaced: str
) -> None:
    """``app`` and ``app `` are two directories: each name publishes its own bytes."""
    session = _RecordingSession(poll_result=_poll_result("ready"))
    tool = _make_tool(tmp_path, registry=_connector_registry(session))
    workspace = _single_file_workspace(tmp_path)
    for name, label in ((plain, "plain"), (spaced, "spaced")):
        if argument == "source_dir":
            target = workspace / name / "src" / "App.tsx"
            body = f"export default () => '{label}'".encode()
        elif argument == "source_path":
            target = workspace / name
            body = f"export default () => '{label}'".encode()
        else:
            target = workspace / name
            body = json.dumps({"which": label}).encode()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)

    published: dict[str, Any] = {}
    for name, label in ((plain, "plain"), (spaced, "spaced")):
        args = _single_file_args(**{argument: name})
        if argument == "source_dir":
            del args["source_path"]
        result = await tool.execute(**args)
        assert json.loads(str(result))["status"] == "ready", (name, str(result))
        sent = session.calls[-2]["arguments"]
        published[label] = (
            sent["data"]["which"] if argument == "data_path" else sent["source"]["src/App.tsx"]
        )

    if argument == "data_path":
        assert published == {"plain": "plain", "spaced": "spaced"}
    else:
        assert published == {
            "plain": "export default () => 'plain'",
            "spaced": "export default () => 'spaced'",
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"source_path": "   ", "source_dir": None},
        {"source_path": None, "source_dir": " \t"},
        {"data_path": "  "},
    ],
)
async def test_a_whitespace_only_path_is_a_missing_argument(
    tmp_path: Path, overrides: dict[str, Any]
) -> None:
    session = _RecordingSession()
    tool = _make_tool(tmp_path, registry=_connector_registry(session))
    _single_file_workspace(tmp_path)

    result = await tool.execute(**_single_file_args(**overrides))

    assert _is_error(result)
    assert "is required" in str(result)
    assert session.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"source_dir": "scripts"}, "not both"),
        ({"source_path": None}, "source_path (one .tsx file) or source_dir"),
        ({"source_path": "out/board.json"}, "must be a .tsx file"),
        ({"source_path": "scripts/missing.tsx"}, "source_path file scripts/missing.tsx not found"),
        ({"source_path": "nowhere/app.tsx"}, "source_path file nowhere/app.tsx not found"),
        ({"data_path": "out/missing.json"}, "data_path file out/missing.json not found"),
        ({"data_path": "out"}, "data_path file out is not a regular file"),
        ({"data_path": ""}, "data_path is required"),
    ],
)
async def test_a_wrong_or_missing_file_argument_is_a_specific_error_and_calls_nothing(
    tmp_path: Path, overrides: dict[str, Any], expected: str
) -> None:
    session = _RecordingSession()
    tool = _make_tool(tmp_path, registry=_connector_registry(session))
    _single_file_workspace(tmp_path)

    result = await tool.execute(**_single_file_args(**overrides))

    assert _is_error(result)
    assert expected in str(result)
    assert len(str(result)) < 300
    assert session.calls == []


@pytest.mark.asyncio
async def test_an_unreadable_file_is_a_specific_error_and_calls_nothing(tmp_path: Path) -> None:
    import os

    if os.geteuid() == 0:
        pytest.skip("root reads files whatever their mode")
    session = _RecordingSession()
    tool = _make_tool(tmp_path, registry=_connector_registry(session))
    workspace = _single_file_workspace(tmp_path)
    (workspace / "out" / "board.json").chmod(0)

    result = await tool.execute(**_single_file_args())

    assert _is_error(result)
    assert "could not read data_path file out/board.json: permission denied" in str(result)
    assert session.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (
            b'{"note": "' + DATA_MARKER.encode() + b'", "items": [1, 2,, 3]}',
            "data_path file is not valid JSON (line 1, column 53: Expecting value)",
        ),
        (b'{"note": "\xff\xfe"}', "data_path file is not UTF-8 text"),
        (b'["' + DATA_MARKER.encode() + b'"]', "one JSON object ({...}) at the top level, not a list"),
        (b'"' + DATA_MARKER.encode() + b'"', "not a string"),
        (b"", "data_path file is not valid JSON"),
    ],
)
async def test_a_bad_data_file_is_named_without_quoting_it(
    tmp_path: Path, data: bytes, expected: str
) -> None:
    session = _RecordingSession()
    tool = _make_tool(tmp_path, registry=_connector_registry(session))
    _single_file_workspace(tmp_path, data=data)

    result = await tool.execute(**_single_file_args())

    assert _is_error(result)
    assert expected in str(result)
    assert DATA_MARKER not in str(result)
    assert len(str(result)) < 300
    assert session.calls == []


@pytest.mark.asyncio
async def test_an_oversize_source_file_says_the_limit_and_its_size(tmp_path: Path) -> None:
    session = _RecordingSession()
    tool = _make_tool(tmp_path, registry=_connector_registry(session))
    _single_file_workspace(tmp_path, source=b"x" * MAX_SOURCE_BYTES)

    result = await tool.execute(**_single_file_args())

    # The connector counts the published name against the same 512 KiB.
    assert _is_error(result)
    assert "source_path file exceeds the 512 KiB limit" in str(result)
    assert f"(this file: {MAX_SOURCE_BYTES} bytes)" in str(result)
    assert session.calls == []


@pytest.mark.asyncio
async def test_the_largest_source_file_the_connector_accepts_is_sent(tmp_path: Path) -> None:
    session = _RecordingSession(poll_result=_poll_result("ready"))
    tool = _make_tool(tmp_path, registry=_connector_registry(session))
    size = MAX_SOURCE_BYTES - len("src/App.tsx")
    _single_file_workspace(tmp_path, source=b"x" * size)

    result = await tool.execute(**_single_file_args())

    assert json.loads(str(result))["source_bytes"] == size
    (update,) = [c for c in session.calls if c["name"] == WORK_APP_UPDATE_TOOL]
    assert len(update["arguments"]["source"]["src/App.tsx"]) == size


@pytest.mark.asyncio
async def test_an_oversize_data_file_says_the_limit_and_its_size(tmp_path: Path) -> None:
    session = _RecordingSession()
    tool = _make_tool(tmp_path, registry=_connector_registry(session))
    data = b'{"pad":"' + b"x" * MAX_DATA_BYTES + b'"}'
    _single_file_workspace(tmp_path, data=data)

    result = await tool.execute(**_single_file_args())

    assert _is_error(result)
    assert "data_path file exceeds the 2 MiB limit" in str(result)
    assert f"(this file: {len(data)} bytes)" in str(result)
    assert session.calls == []


# -- the same path rules as read_file ----------------------------------------


def _plant_escapes(tmp_path: Path, workspace: Path) -> None:
    """Files another tenant or the host would own, and links that reach them."""
    outside = tmp_path / "other-tenant"
    outside.mkdir()
    (outside / "board.json").write_bytes(b'{"owner": "other tenant"}')
    (outside / "app.tsx").write_bytes(b"export default () => 'other tenant'")
    (workspace / "link.json").symlink_to(outside / "board.json")
    (workspace / "link.tsx").symlink_to(outside / "app.tsx")
    (workspace / "linked-dir").symlink_to(outside, target_is_directory=True)
    # Sensitive names inside the tenant's own workspace.
    (workspace / "credentials.json").write_bytes(b'{"client_secret": "s3cr3t"}')
    (workspace / "innocent.json").symlink_to(workspace / "credentials.json")
    (workspace / ".env").write_bytes(b'{"API_KEY": "s3cr3t"}')
    (workspace / "tls.key").write_bytes(b'{"key": "s3cr3t"}')
    (workspace / ".ssh").mkdir()
    (workspace / ".ssh" / "board.json").write_bytes(b'{"key": "s3cr3t"}')
    (workspace / ".ssh" / "app.tsx").write_bytes(b"export default () => 's3cr3t'")
    (workspace / "innocent.tsx").symlink_to(workspace / ".ssh" / "app.tsx")


_DATA_ESCAPES = [
    "../other-tenant/board.json",
    "out/../../other-tenant/board.json",
    "{tmp}/other-tenant/board.json",
    "/etc/hostname",
    "link.json",
    "linked-dir/board.json",
    "credentials.json",
    "innocent.json",
    ".env",
    "tls.key",
    ".ssh/board.json",
    "{workspace}/credentials.json",
]

_SOURCE_ESCAPES = [
    "../other-tenant/app.tsx",
    "scripts/../../other-tenant/app.tsx",
    "{tmp}/other-tenant/app.tsx",
    "link.tsx",
    "linked-dir/app.tsx",
    ".ssh/app.tsx",
    "innocent.tsx",
    "{workspace}/.ssh/app.tsx",
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("argument", "template"),
    [("data_path", path) for path in _DATA_ESCAPES]
    + [("source_path", path) for path in _SOURCE_ESCAPES],
)
async def test_a_path_read_file_refuses_is_refused_and_calls_nothing(
    tmp_path: Path, argument: str, template: str
) -> None:
    """``..``, absolute paths, links and sensitive names: one rule for both tools."""
    session = _RecordingSession()
    tool = _make_tool(tmp_path, registry=_connector_registry(session))
    workspace = _single_file_workspace(tmp_path)
    _plant_escapes(tmp_path, workspace)
    path = template.format(tmp=tmp_path, workspace=workspace)

    # The premise: read_file, confined to this workspace, refuses the path.
    assert _is_error(await _read_tool(workspace).execute(path=path)), path

    result = await tool.execute(**_single_file_args(**{argument: path}))

    assert _is_error(result), path
    assert "outside the workspace" in str(result) or "sensitive path" in str(result)
    assert "s3cr3t" not in str(result) and "other tenant" not in str(result)
    assert session.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("argument", "template"),
    [
        ("data_path", "out/board.json"),
        ("data_path", "./out/../out/board.json"),
        ("data_path", "{workspace}/out/board.json"),
        ("data_path", "inside-link.json"),
        ("source_path", "{workspace}/scripts/digest_app.tsx"),
        ("source_path", "inside-link.tsx"),
    ],
)
async def test_a_path_read_file_accepts_inside_the_workspace_is_published(
    tmp_path: Path, argument: str, template: str
) -> None:
    """Absolute paths and links that stay in the workspace work, as for read_file."""
    session = _RecordingSession(poll_result=_poll_result("ready"))
    tool = _make_tool(tmp_path, registry=_connector_registry(session))
    workspace = _single_file_workspace(tmp_path)
    (workspace / "inside-link.json").symlink_to(workspace / "out" / "board.json")
    (workspace / "inside-link.tsx").symlink_to(workspace / "scripts" / "digest_app.tsx")
    path = template.format(workspace=workspace)

    assert not _is_error(await _read_tool(workspace).execute(path=path)), path

    result = await tool.execute(**_single_file_args(**{argument: path}))

    assert json.loads(str(result))["status"] == "ready"
    (update,) = [c for c in session.calls if c["name"] == WORK_APP_UPDATE_TOOL]
    assert SOURCE_MARKER in update["arguments"]["source"]["src/App.tsx"]
    assert update["arguments"]["data"] == {"note": DATA_MARKER}


@pytest.mark.asyncio
async def test_a_sensitive_file_in_a_source_directory_stops_the_publish(tmp_path: Path) -> None:
    session = _RecordingSession()
    tool = _make_tool(tmp_path, registry=_connector_registry(session))
    workspace = _workspace(tmp_path)
    (workspace / "acquire-app" / "src" / "credentials.json").write_bytes(b'{"k": "s3cr3t"}')

    assert _is_error(
        await _read_tool(workspace).execute(path="acquire-app/src/credentials.json")
    )

    result = await tool.execute(**_publish_args())

    assert _is_error(result)
    assert "src/credentials.json is blocked (sensitive path" in str(result)
    assert session.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("argument", ["data_path", "source_path", "source_dir"])
async def test_the_workspace_history_is_never_published(tmp_path: Path, argument: str) -> None:
    """A turn scoped to the tenant root has history/ inside its boundary (SM-01)."""
    session = _RecordingSession()
    tool = _make_tool(tmp_path, registry=_connector_registry(session))
    workspace = _single_file_workspace(tmp_path)
    (workspace / "app" / "src").mkdir(parents=True)
    (workspace / "app" / "src" / "App.tsx").write_bytes(b"export default () => null")
    history = tmp_path / "history"
    (history / "app" / "src").mkdir(parents=True)
    (history / "app" / "src" / "App.tsx").write_bytes(b"export default () => 'old'")
    (history / "board.json").write_bytes(b'{"old": true}')
    (history / "app.tsx").write_bytes(b"export default () => 'old'")
    args = {
        "app_id": "app_" + "c" * 32,
        "title": "t",
        "source_dir": "workspace/app",
        "data_path": "workspace/out/board.json",
    }
    if argument == "data_path":
        args["data_path"] = "history/board.json"
    elif argument == "source_dir":
        args["source_dir"] = "history/app"
    else:
        del args["source_dir"]
        args["source_path"] = "history/app.tsx"

    token = bind_workspace_scope(build_workspace_scope(tmp_path, "restricted"))
    try:
        result = await tool.execute(**args)
    finally:
        reset_workspace_scope(token)

    assert _is_error(result)
    assert "workspace history" in str(result)
    assert session.calls == []


# -- the contents go to the connector and nowhere else ------------------------


@pytest.mark.asyncio
async def test_the_contents_reach_neither_the_result_nor_the_audit_log(tmp_path: Path) -> None:
    from nanobot.agent.tools.audit import AuditLogger

    session = _RecordingSession(poll_result=_poll_result("ready"))
    registry = _connector_registry(session)
    audit_path = tmp_path / "audit.jsonl"
    registry.set_audit_logger(AuditLogger(audit_path))
    tool = _make_tool(tmp_path, registry=registry)
    registry.register(tool)
    workspace = _single_file_workspace(tmp_path)
    source = (workspace / "scripts" / "digest_app.tsx").read_bytes()
    data = (workspace / "out" / "board.json").read_bytes()

    result = await registry.execute("work_app_publish", _single_file_args())

    # The contents were sent ...
    (update,) = [c for c in session.calls if c["name"] == WORK_APP_UPDATE_TOOL]
    assert SOURCE_MARKER in update["arguments"]["source"]["src/App.tsx"]
    assert update["arguments"]["data"] == {"note": DATA_MARKER}
    # ... the model gets a status ...
    assert not _is_error(result)
    assert SOURCE_MARKER not in str(result) and DATA_MARKER not in str(result)
    # ... and the audit log has the calls, with sizes where the contents were.
    audit_text = audit_path.read_text(encoding="utf-8")
    assert SOURCE_MARKER not in audit_text and DATA_MARKER not in audit_text
    rows = {row["tool_name"]: row for row in map(json.loads, audit_text.splitlines())}
    assert rows["work_app_publish"]["arguments"] == _single_file_args()
    connector_row = rows[UPDATE_REGISTERED_NAME]["arguments"]
    assert connector_row["source"] == f"[1 file(s), {len(source)} bytes from workspace files]"
    assert connector_row["data"] == f"[{len(data)} bytes from a workspace file]"
    assert connector_row["app_id"] == "app_" + "c" * 32
    assert connector_row["idempotency_key"] == update["arguments"]["idempotency_key"]


@pytest.mark.asyncio
async def test_an_inline_connector_call_is_still_audited_with_its_arguments(
    tmp_path: Path,
) -> None:
    """Only the file-backed call is summarised: an inline call is unchanged."""
    from nanobot.agent.tools.audit import AuditLogger

    session = _RecordingSession()
    registry = _connector_registry(session)
    audit_path = tmp_path / "audit.jsonl"
    registry.set_audit_logger(AuditLogger(audit_path))
    inline = {
        "app_id": "app_" + "c" * 32,
        "idempotency_key": "inline-update-20261210-v1",
        "title": "Typed inline",
        "source": {"src/App.tsx": "export default () => null"},
        "data": {"note": "inline"},
    }

    result = await registry.execute(UPDATE_REGISTERED_NAME, inline)

    assert not _is_error(result)
    (update,) = session.calls
    assert update["arguments"] == inline
    (row,) = map(json.loads, audit_path.read_text(encoding="utf-8").splitlines())
    assert row["arguments"] == inline


def test_the_description_says_when_to_use_the_tool(tmp_path: Path) -> None:
    schema = _make_tool(tmp_path).to_schema()["function"]

    description = " ".join(schema["description"].split())
    assert (
        "When the app's source or data is already in a file, or is longer than "
        "about 2,000 characters, use this instead of typing it into "
        "work_app_update or work_app_create"
    ) in description
    assert schema["parameters"]["required"] == ["title", "data_path"]
    assert {"source_path", "source_dir", "data_path"} <= set(schema["parameters"]["properties"])


def test_description_teaches_file_tools_not_scripts(tmp_path: Path) -> None:
    schema = _make_tool(tmp_path).to_schema()["function"]

    description = schema["description"].lower()
    assert "write_file" in description
    assert "edit_file" in description
    assert "script" not in description


# -- end to end: a 60 KB data file through a real MCP session -----------------


@pytest.mark.asyncio
async def test_a_60_kb_data_file_arrives_byte_for_byte_over_a_real_mcp_session(
    tmp_path: Path, monkeypatch
) -> None:
    """A daily digest's shape: 8.9 KB of TSX and a 60 KB board.

    Nothing is faked between the tool and the server's handler: the tool,
    the registry, ``MCPToolWrapper`` and an MCP client session talk JSON-RPC
    to an MCP server that lists the connector's closed schemas and validates
    each call against them.
    """
    from mcp.server.lowlevel import Server
    from mcp.shared.memory import create_connected_server_and_client_session

    from nanobot.agent.tools.audit import AuditLogger

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr("nanobot.agent.tools.work_app_publish.asyncio.sleep", no_sleep)

    # 8.9 KB of TSX with the characters JSON has to escape, and non-ASCII.
    line = 'const label = "déjà vu — \\"quoted\\" \\\\ back\\tslash <b>&amp;</b> ✓";\n'
    source_text = "export default function App() { return null }\n"
    while len(source_text.encode()) < 8_900:
        source_text += line
    source_bytes = source_text.encode()
    # A 60 KB board, written the way a script writes it: compact JSON, UTF-8.
    items = []
    while True:
        index = len(items)
        items.append(
            {
                "id": f"deal-{index:03d}",
                "title": f"Niche SaaS №{index} — “profitable”",
                "url": f"https://example.com/listing/{index}?a=1&b=<2>",
                "metrics": {"revenue": 125000.5 + index, "margin_pct": 0.37, "founded": 2019},
                "brief": {"why": "line one\nline two\ttabbed \\ slash", "verdict": None},
                "flags": [True, False, index],
            }
        )
        board = {"executive_summary": "résumé", "items": items}
        data_bytes = json.dumps(board, separators=(",", ":"), ensure_ascii=False).encode()
        if len(data_bytes) >= 60_000:
            break
    assert 60_000 <= len(data_bytes) < 61_000

    workspace = _single_file_workspace(tmp_path, source=source_bytes, data=data_bytes)
    app_id = "app_" + "c" * 32
    received: list[tuple[str, dict[str, Any]]] = []
    server: Server = Server("ziggy-connectors")

    @server.list_tools()
    async def _list_tools() -> list[mcp_types.Tool]:
        return [
            mcp_types.Tool(name=name, description=f"Connector {name}.", inputSchema=schema)
            for name, schema in _INPUT_SCHEMAS.items()
        ]

    @server.call_tool()
    async def _call_tool(name: str, arguments: dict[str, Any]) -> list[mcp_types.TextContent]:
        received.append((name, arguments))
        if name == WORK_APP_POLL_TOOL:
            text = _envelope(
                {"versions": [{"version_id": VERSION_ID, "version": 7, "status": "ready"}]}
            )
        else:
            text = _envelope({"version": {"version_id": VERSION_ID, "status": "queued"}})
        return [mcp_types.TextContent(type="text", text=text)]

    async with create_connected_server_and_client_session(server) as mcp_session:
        registry = ToolRegistry()
        audit_path = tmp_path / "audit.jsonl"
        registry.set_audit_logger(AuditLogger(audit_path))
        for tool_def in (await mcp_session.list_tools()).tools:
            registry.register(MCPToolWrapper(mcp_session, "ziggy_connectors", tool_def))
        registry.register(WorkAppPublishTool(workspace, tool_registry=registry))

        # What the model writes: the whole call, as it would appear in a reply.
        model_call = {
            "app_id": app_id,
            "title": "Daily digest - 2026-12-10",
            "source_path": "scripts/digest_app.tsx",
            "data_path": "out/board.json",
            "feedback_action_id": "item-feedback",
            "feedback_allow_comment": True,
            "open_url_action_id": "open-item",
            "open_url_field": "items.*.url",
        }
        assert len(json.dumps(model_call)) < 400

        result = await registry.execute("work_app_publish", model_call)

    assert not _is_error(result), str(result)
    assert json.loads(str(result)) == {
        "app_id": app_id,
        "version_id": VERSION_ID,
        "status": "ready",
        "diagnostics": "",
        "source_files": 1,
        "source_bytes": len(source_bytes),
        "data_bytes": len(data_bytes),
    }
    assert len(str(result)) < 300

    assert [name for name, _ in received] == [WORK_APP_UPDATE_TOOL, WORK_APP_POLL_TOOL]
    arguments = received[0][1]
    # The exact bytes of both files arrived at the server.
    assert arguments["source"]["src/App.tsx"].encode() == source_bytes
    assert list(arguments["source"]) == ["src/App.tsx"]
    assert (
        json.dumps(arguments["data"], separators=(",", ":"), ensure_ascii=False).encode()
        == data_bytes
    )
    assert arguments["app_id"] == app_id
    assert arguments["title"] == "Daily digest - 2026-12-10"
    assert arguments["feedback_action_id"] == "item-feedback"
    assert arguments["feedback_allow_comment"] is True
    assert arguments["open_url_action_id"] == "open-item"
    assert arguments["open_url_field"] == "items.*.url"
    assert received[1][1] == {"app_id": app_id}

    # 69 KB went to the connector; none of it is in the audit log.
    audit_text = audit_path.read_text(encoding="utf-8")
    assert "déjà vu" not in audit_text and "Niche SaaS" not in audit_text
    assert len(audit_text) < 3_000
