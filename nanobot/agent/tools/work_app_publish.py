"""Publish a Work App version from workspace files (MIT-2192).

The owner's Work App published only ~200-byte stubs since 2026-10-19: the
model cannot emit ~50 KB of source plus ~9 KB of data as one
``work_app_update`` tool call (and once had a call rejected with "data should
be object"). This tool moves the payload out of the model entirely: the model
supplies only workspace *paths*, the tool reads the files, and the bytes flow
tool → MCP connector → ziggy-work without ever passing through a model turn.

The connector contract lives in ziggy-connectors
(``internal/httpapi/mcp_workapps.go`` + ``internal/workapps/validation.go``):

* source: 1-32 files under ``src/`` with ``.ts/.tsx/.css/.json`` extensions,
  512 KiB total (name + contents bytes counted per entry);
* data: one JSON object, up to 2 MiB encoded;
* ``idempotency_key``: 16-128 characters from ``[A-Za-z0-9._:-]``.

Validation here mirrors those bounds (fail closed *before* any MCP call so an
oversize payload never reaches the connector), but the connector remains the
authority: its refusals surface verbatim in the tool result.

MCP tools are located by ``_original_name`` (``work_app_update`` /
``work_app_create`` / ``work_app_poll``), the same lookup
``schedule_work`` uses for ``work_schedule_create`` (SR-23), and called
through the registry so the wrapper's ``ziggy.dev/idempotency_key`` meta and
reconnect handling apply unchanged.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from loguru import logger

from nanobot.agent.tools.base import Tool, ToolResult, tool_parameters
from nanobot.agent.tools.path_utils import resolve_workspace_path
from nanobot.agent.tools.schema import (
    BooleanSchema,
    StringSchema,
    tool_parameters_schema,
)

if TYPE_CHECKING:
    from nanobot.agent.tools.context import ToolContext
    from nanobot.agent.tools.registry import ToolRegistry

#: Connector limits (services/ziggy-connectors/internal/workapps/validation.go).
MAX_SOURCE_FILES = 32
MAX_SOURCE_BYTES = 512 * 1024
MAX_DATA_BYTES = 2 * 1024 * 1024

#: Source extensions the artifact runtime accepts under ``src/``.
SOURCE_EXTENSIONS = {".ts", ".tsx", ".css", ".json"}

#: MCP original names of the ziggy-connectors Work App tools.
WORK_APP_UPDATE_TOOL = "work_app_update"
WORK_APP_CREATE_TOOL = "work_app_create"
WORK_APP_POLL_TOOL = "work_app_poll"

#: Build polling: up to 10 polls, 5 s apart (≈50 s ceiling per publish).
POLL_ATTEMPTS = 10
POLL_INTERVAL_SECONDS = 5.0

#: Build states that end polling.
_TERMINAL_BUILD_STATES = frozenset({"ready", "failed"})

_PARAMETERS = tool_parameters_schema(
    app_id=StringSchema(
        "Existing Work App ID (app_…) to update. Omit to create a new app from "
        "workflow_ref and name."
    ),
    workflow_ref=StringSchema(
        "Stable workflow reference for work_app_create (required when app_id is "
        "omitted), e.g. acquire-daily-pipeline. Keep it identical across runs."
    ),
    name=StringSchema(
        "Persistent app name for work_app_create (required when app_id is omitted)."
    ),
    title=StringSchema(
        "App version title, from 1 to 160 characters."
    ),
    source_dir=StringSchema(
        "Workspace-relative directory whose src/ files become the app source. "
        "Collects src/**/*.ts, *.tsx, *.css and *.json (max 32 files, 512 KiB "
        "total)."
    ),
    data_path=StringSchema(
        "Workspace-relative path to a JSON object file with the app's data "
        "(max 2 MiB encoded)."
    ),
    feedback_action_id=StringSchema(
        "Optional action ID declaring a feedback interaction for this version."
    ),
    feedback_allow_comment=BooleanSchema(
        description="Whether the feedback action accepts a free-form comment.",
        default=False,
    ),
    open_url_action_id=StringSchema(
        "Optional action ID declaring an open_url interaction for this version."
    ),
    open_url_field=StringSchema(
        "Data field (dot path, e.g. deals.*.url) the open_url action may open. "
        "Repeatable; required when open_url_action_id is set."
    ),
    required=["title", "source_dir", "data_path"],
    description=(
        "Publish (create or update) a Ziggy Work App from files in the current "
        "workspace. File contents never pass through the model: give the source "
        "directory and the data JSON path, and this tool reads them and queues "
        "the version, then polls the build. Use it instead of work_app_update / "
        "work_app_create for any non-trivial app."
    ),
)


class WorkAppPublishError(ValueError):
    """A validation failure raised before any MCP call is attempted."""


@tool_parameters(_PARAMETERS)
class WorkAppPublishTool(Tool):
    """Publish a Work App version from workspace files via the MCP connector."""

    def __init__(
        self,
        workspace: Path | str,
        tool_registry: "ToolRegistry | None" = None,
    ) -> None:
        self._workspace = Path(workspace).expanduser()
        self._tool_registry = tool_registry

    @classmethod
    def enabled(cls, ctx: ToolContext) -> bool:
        # Register only where the connector's Work App tools can exist: the
        # ziggy-connectors MCP server feeds the shared registry, so without a
        # registry reference the tool could never reach work_app_update.
        return ctx.tool_registry is not None

    @classmethod
    def create(cls, ctx: ToolContext) -> Tool:
        return cls(ctx.workspace, ctx.tool_registry)

    @property
    def name(self) -> str:
        return "work_app_publish"

    @property
    def description(self) -> str:
        return str(_PARAMETERS.get("description") or "")

    async def execute(
        self,
        title: str = "",
        source_dir: str = "",
        data_path: str = "",
        app_id: str | None = None,
        workflow_ref: str | None = None,
        name: str | None = None,
        feedback_action_id: str | None = None,
        feedback_allow_comment: bool = False,
        open_url_action_id: str | None = None,
        open_url_field: str | list[str] | None = None,
        **_: Any,
    ) -> str:
        try:
            source, source_bytes = self._collect_source(source_dir)
            data_bytes = self._read_data(data_path)
            actions = self._build_actions(
                feedback_action_id=feedback_action_id,
                feedback_allow_comment=bool(feedback_allow_comment),
                open_url_action_id=open_url_action_id,
                open_url_field=open_url_field,
                data_bytes=data_bytes,
            )
        except WorkAppPublishError as exc:
            return ToolResult.error(f"Error: {exc}")

        idempotency_key = f"wap-{hashlib.sha256(source_bytes + data_bytes).hexdigest()[:32]}"
        clean_title = " ".join((title or "").split())
        if not clean_title:
            return ToolResult.error("Error: title is required.")
        if len(clean_title) > 160:
            return ToolResult.error("Error: title must contain between 1 and 160 characters.")

        if app_id:
            tool = self._find_connector_tool(WORK_APP_UPDATE_TOOL)
            if tool is None:
                return self._missing_connector_error(WORK_APP_UPDATE_TOOL)
            arguments: dict[str, Any] = {
                "app_id": app_id,
                "title": clean_title,
                "source": source,
                "data": data_object(data_bytes),
                "idempotency_key": idempotency_key,
            }
            if actions:
                arguments["actions"] = actions
        else:
            tool = self._find_connector_tool(WORK_APP_CREATE_TOOL)
            if tool is None:
                return self._missing_connector_error(WORK_APP_CREATE_TOOL)
            workflow_ref = (workflow_ref or "").strip()
            app_name = (name or "").strip()
            if not workflow_ref or not app_name:
                return ToolResult.error(
                    "Error: workflow_ref and name are required when app_id is omitted."
                )
            arguments = {
                "workflow_ref": workflow_ref,
                "name": app_name,
                "title": clean_title,
                "source": source,
                "data": data_object(data_bytes),
                "idempotency_key": idempotency_key,
            }
            if actions:
                arguments["actions"] = actions

        result = await self._call_connector(tool, arguments)
        if isinstance(result, ToolResult) and result.is_error:
            return result

        resolved_app_id = app_id or _extract_app_id(result)
        if not resolved_app_id:
            return ToolResult.error(
                "Error: the connector accepted the version but its reply carried no "
                f"app_id; poll {WORK_APP_POLL_TOOL} manually with the app id from "
                f"the reply: {str(result)[:300]}"
            )
        return await self._poll_build(resolved_app_id, result)

    # -- workspace collection -------------------------------------------------

    def _collect_source(self, source_dir: str) -> tuple[dict[str, str], bytes]:
        """Read every eligible ``src/**`` file under *source_dir*.

        Returns the connector-shaped ``{path: contents}`` map and the exact
        byte payload the idempotency key hashes. Paths are resolved through
        the shared workspace guard; a directory outside the workspace is
        rejected before any file is read.
        """
        if not source_dir.strip():
            raise WorkAppPublishError("source_dir is required.")
        try:
            # allowed_dir pins the boundary to the workspace itself: the tool
            # must never widen to media dirs or other extra roots.
            root = resolve_workspace_path(source_dir, self._workspace, allowed_dir=self._workspace)
        except Exception as exc:
            raise WorkAppPublishError(
                f"source_dir is outside the workspace or cannot be resolved: {source_dir}"
            ) from exc
        if not root.is_dir():
            raise WorkAppPublishError(f"source_dir is not a directory: {source_dir}")

        collected: list[tuple[str, bytes]] = []
        total = 0
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(root).as_posix()
            if not relative.startswith("src/"):
                continue
            if path.suffix.lower() not in SOURCE_EXTENSIONS:
                continue
            try:
                payload = path.read_bytes()
            except OSError as exc:
                raise WorkAppPublishError(f"could not read {relative}: {exc}") from exc
            # Mirrors the connector's per-entry accounting: name + contents.
            entry_bytes = len(relative.encode("utf-8")) + len(payload)
            total += entry_bytes
            if total > MAX_SOURCE_BYTES:
                raise WorkAppPublishError(
                    f"source exceeds the 512 KiB limit (collected {total} bytes)."
                )
            collected.append((relative, payload))
            if len(collected) > MAX_SOURCE_FILES:
                raise WorkAppPublishError(
                    f"source exceeds the {MAX_SOURCE_FILES}-file limit."
                )
        if not collected:
            raise WorkAppPublishError(
                f"no source files found under {source_dir}/src "
                f"(looked for {', '.join(sorted(SOURCE_EXTENSIONS))} files)."
            )
        payload_map = {relative: payload.decode("utf-8") for relative, payload in collected}
        # Hash the canonical wire form so the key depends only on what would be
        # sent, not on filesystem order.
        canonical = json.dumps(
            payload_map, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        return payload_map, canonical

    def _read_data(self, data_path: str) -> bytes:
        """Read the data JSON file through the workspace guard."""
        if not data_path.strip():
            raise WorkAppPublishError("data_path is required.")
        try:
            resolved = resolve_workspace_path(data_path, self._workspace, allowed_dir=self._workspace)
        except Exception as exc:
            raise WorkAppPublishError(
                f"data_path is outside the workspace or cannot be resolved: {data_path}"
            ) from exc
        if not resolved.is_file():
            raise WorkAppPublishError(f"data_path is not a file: {data_path}")
        try:
            payload = resolved.read_bytes()
        except OSError as exc:
            raise WorkAppPublishError(f"could not read data file: {exc}") from exc
        if len(payload) > MAX_DATA_BYTES:
            raise WorkAppPublishError(
                f"data exceeds the 2 MiB limit ({len(payload)} bytes)."
            )
        if not _is_json_object(payload):
            raise WorkAppPublishError("data must be a JSON object (top-level {}).")
        return payload

    def _build_actions(
        self,
        *,
        feedback_action_id: str | None,
        feedback_allow_comment: bool,
        open_url_action_id: str | None,
        open_url_field: str | list[str] | None,
        data_bytes: bytes,
    ) -> list[dict[str, Any]]:
        """Build the connector's ``actions`` array from the optional inputs."""
        actions: list[dict[str, Any]] = []
        if feedback_action_id:
            actions.append({
                "id": feedback_action_id.strip(),
                "kind": "feedback",
                "allow_comment": bool(feedback_allow_comment),
            })
        if open_url_action_id:
            fields = _normalize_open_url_fields(open_url_field)
            if not fields:
                raise WorkAppPublishError(
                    "open_url_field is required when open_url_action_id is set."
                )
            actions.append({
                "id": open_url_action_id.strip(),
                "kind": "open_url",
                "allowed_url_fields": fields,
            })
        return actions

    # -- connector plumbing ----------------------------------------------------

    def _find_connector_tool(self, original_name: str) -> Tool | None:
        """Return the registered MCP tool whose ``_original_name`` matches."""
        registry = self._tool_registry
        if registry is None:
            return None
        for registered_name in registry.tool_names:
            tool = registry.get(registered_name)
            if tool is not None and getattr(tool, "_original_name", None) == original_name:
                return tool
        return None

    @staticmethod
    def _missing_connector_error(original_name: str) -> ToolResult:
        return ToolResult.error(
            f"Error: no connector tool '{original_name}' is registered. Enable the "
            "ziggy-connectors MCP server with Work Apps scope so the app can be "
            "published. Nothing was published."
        )

    async def _call_connector(self, tool: Tool, arguments: dict[str, Any]) -> str:
        """Run one MCP call through the registry (idempotency meta, retries)."""
        assert self._tool_registry is not None
        try:
            return await self._tool_registry.execute(tool.name, arguments)
        except Exception:
            logger.exception("work_app_publish: connector call {} failed", tool.name)
            return ToolResult.error(
                f"Error: the connector call {tool.name} raised an exception; the "
                "outcome is unknown. Check whether the version was queued before "
                "publishing again."
            )

    async def _poll_build(self, app_id: str, publish_result: str) -> str:
        """Poll ``work_app_poll`` until the version is ready or failed."""
        poll_tool = self._find_connector_tool(WORK_APP_POLL_TOOL)
        if poll_tool is None:
            return (
                "Published the version (idempotency key protects retries), but no "
                f"'{WORK_APP_POLL_TOOL}' connector tool is registered to check the "
                f"build. app_id: {app_id}. Connector reply: {str(publish_result)[:300]}"
            )
        status = "unknown"
        version_id = ""
        diagnostics = ""
        for attempt in range(POLL_ATTEMPTS):
            poll_result = await self._call_connector(poll_tool, {"app_id": app_id})
            status, version_id, diagnostics = _extract_build_state(
                poll_result, publish_result
            )
            if status in _TERMINAL_BUILD_STATES:
                break
            if attempt < POLL_ATTEMPTS - 1:
                await asyncio.sleep(POLL_INTERVAL_SECONDS)
        payload: dict[str, Any] = {
            "app_id": app_id,
            "version_id": version_id,
            "status": status,
            "diagnostics": diagnostics,
        }
        if status == "failed":
            return ToolResult.error(
                "Error: the Work App build failed. Diagnostics: "
                f"{diagnostics or '(none returned)'} "
                f"(app_id {app_id}, version {version_id or 'unknown'})"
            )
        return json.dumps(payload, ensure_ascii=False)


# -- module-level helpers (kept pure for tests) ---------------------------------


def data_object(payload: bytes) -> dict[str, Any]:
    """Parse the data file into the dict the connector schema requires."""
    try:
        parsed: Any = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise WorkAppPublishError(f"data is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise WorkAppPublishError("data must be a JSON object.")
    return cast(dict[str, Any], parsed)


def _is_json_object(payload: bytes) -> bool:
    try:
        parsed: Any = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    return isinstance(parsed, dict)


def _normalize_open_url_fields(value: str | list[str] | None) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    fields: list[str] = []
    for item in value:
        cleaned = str(item).strip()
        if cleaned and cleaned not in fields:
            fields.append(cleaned)
    return fields


def _extract_app_id(result: Any) -> str:
    """Pull ``app_id`` out of the connector's structured reply."""
    try:
        parsed: Any = json.loads(str(result))
    except (TypeError, ValueError):
        return ""
    if not isinstance(parsed, dict):
        return ""
    mapping = cast(dict[str, Any], parsed)
    app: Any = mapping.get("app")
    if isinstance(app, dict):
        candidate = cast(dict[str, Any], app).get("app_id")
        if isinstance(candidate, str) and candidate.startswith("app_"):
            return candidate
    candidate = mapping.get("app_id")
    if isinstance(candidate, str) and candidate.startswith("app_"):
        return candidate
    return ""


def _version_fields(version: Any, default_status: str) -> tuple[str, str, str]:
    """Narrow one connector ``version`` mapping into its string fields."""
    if not isinstance(version, dict):
        return default_status, "", ""
    mapping = cast(dict[str, Any], version)
    status = str(mapping.get("status") or default_status)
    version_id = str(mapping.get("version_id") or "")
    diagnostics = str(mapping.get("diagnostics") or "")
    return status, version_id, diagnostics


def _extract_build_state(poll_result: Any, fallback: Any) -> tuple[str, str, str]:
    """Extract ``(status, version_id, diagnostics)`` from a poll reply.

    Falls back to the publish reply's own ``version.status`` while the first
    polls still report a queued build the connector has not yet surfaced.
    """
    try:
        parsed: Any = json.loads(str(poll_result))
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        status, version_id, diagnostics = _version_fields(
            cast(dict[str, Any], parsed).get("version"), ""
        )
        if status:
            return status, version_id, diagnostics
    # The publish reply carries the queued version; use it until poll agrees.
    try:
        published: Any = json.loads(str(fallback))
    except (TypeError, ValueError):
        published = None
    if isinstance(published, dict):
        status, version_id, diagnostics = _version_fields(
            cast(dict[str, Any], published).get("version"), "unknown"
        )
        return status, version_id, diagnostics
    return "unknown", "", ""


def idempotency_key_for(source_bytes: bytes, data_bytes: bytes) -> str:
    """``wap-<sha256(source bytes + data bytes)[:32]>`` per the issue contract."""
    return f"wap-{hashlib.sha256(source_bytes + data_bytes).hexdigest()[:32]}"
