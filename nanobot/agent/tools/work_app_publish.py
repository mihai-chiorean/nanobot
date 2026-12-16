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

The source is named either as one file (``source_path``, published as
``src/App.tsx``: the usual shape of a job that keeps its app in a single
``.tsx`` file) or as a directory holding ``src/`` (``source_dir``).

Paths go through the guard the file tools use (``resolve_workspace_path``)
and the same sensitive-path rules as ``read_file`` (``is_sensitive_path`` on
the path as given and as resolved, and the workspace history refusal). Unlike
the file tools the boundary is the turn's project in every access mode,
because what this tool reads leaves the host.

The file contents go to the connector and nowhere else: the tool result is a
short status with byte counts, and the nested connector call is recorded in
``audit.jsonl`` with sizes in place of ``source`` and ``data``.

MCP tools are located by ``_original_name`` (``work_app_update`` /
``work_app_create`` / ``work_app_poll``), the same lookup
``schedule_work`` uses for ``work_schedule_create`` (SR-23), and called
through the registry so the wrapper's ``ziggy.dev/idempotency_key`` meta and
reconnect handling apply unchanged.

Wire shapes (checked against the connector, not assumed):

* the MCP input schema is closed (``additionalProperties: false``) and takes
  the interactions as *flat* fields (``feedback_action_id``,
  ``feedback_allow_comment``, ``open_url_action_id``, ``open_url_field``);
  an ``actions`` array is rejected outright;
* every reply is ``{"security_notice": ..., "result": {...}}``. ``create``
  carries ``result.app.app_id`` and ``result.version``; ``update`` carries
  ``result.version``; ``poll`` carries ``result.versions`` (newest first)
  and no ``version`` key.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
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
from nanobot.security.workspace_access import current_tool_workspace
from nanobot.utils.gitstore import history_dir_for
from nanobot.utils.sensitive import is_sensitive_path

if TYPE_CHECKING:
    from nanobot.agent.tools.context import ToolContext
    from nanobot.agent.tools.registry import ToolRegistry

#: Connector limits (services/ziggy-connectors/internal/workapps/validation.go).
MAX_SOURCE_FILES = 32
MAX_SOURCE_BYTES = 512 * 1024
MAX_DATA_BYTES = 2 * 1024 * 1024

#: Source extensions the artifact runtime accepts under ``src/``.
SOURCE_EXTENSIONS = {".ts", ".tsx", ".css", ".json"}

#: Name a single ``source_path`` file is published under: the entry file the
#: Work App build expects.
SINGLE_SOURCE_NAME = "src/App.tsx"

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
    source_path=StringSchema(
        "Workspace path of the app's single .tsx source file (max 512 KiB). It "
        "is published as src/App.tsx whatever the file is called. Give either "
        "source_path or source_dir."
    ),
    source_dir=StringSchema(
        "For an app with several source files: workspace directory whose src/ "
        "files become the app source. Collects src/**/*.ts, *.tsx, *.css and "
        "*.json (max 32 files, 512 KiB total). Give either source_path or "
        "source_dir."
    ),
    data_path=StringSchema(
        "Workspace path of a JSON file holding the app's data: one JSON object "
        "(max 2 MiB)."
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
        "Required when open_url_action_id is set."
    ),
    required=["title", "data_path"],
    description=(
        "Publish (create or update) a Ziggy Work App from files in the workspace. "
        "When the app's source or data is already in a file, or is longer than "
        "about 2,000 characters, use this instead of typing it into "
        "work_app_update or work_app_create: give the file paths, and this tool "
        "reads the files, sends them and polls the build. If the content is not "
        "in a file yet, write it to one first with write_file. Build a long "
        "file in parts: write the first part with write_file, then add each "
        "further part with edit_file. There is no shell. "
        "The reply is a short status (app id, version, build status, byte "
        "counts), not the file contents."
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
        source_dir: str | None = None,
        data_path: str = "",
        app_id: str | None = None,
        source_path: str | None = None,
        workflow_ref: str | None = None,
        name: str | None = None,
        feedback_action_id: str | None = None,
        feedback_allow_comment: bool = False,
        open_url_action_id: str | None = None,
        open_url_field: str | None = None,
        **_: Any,
    ) -> str:
        try:
            source, source_bytes = self._read_source(source_path, source_dir)
            data_bytes = self._read_data(data_path)
            actions = _action_arguments(
                feedback_action_id=feedback_action_id,
                feedback_allow_comment=bool(feedback_allow_comment),
                open_url_action_id=open_url_action_id,
                open_url_field=open_url_field,
            )
        except WorkAppPublishError as exc:
            return ToolResult.error(f"Error: {exc}")

        clean_title = " ".join((title or "").split())
        if not clean_title:
            return ToolResult.error("Error: title is required.")
        if len(clean_title) > 160:
            return ToolResult.error("Error: title must contain between 1 and 160 characters.")

        if app_id:
            tool = self._find_connector_tool(WORK_APP_UPDATE_TOOL)
            if tool is None:
                return self._missing_connector_error(WORK_APP_UPDATE_TOOL)
            arguments: dict[str, Any] = {"app_id": app_id}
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
            arguments = {"workflow_ref": workflow_ref, "name": app_name}

        arguments["title"] = clean_title
        arguments.update(actions)
        # ziggy-work keys idempotency per tenant and answers 409 when one key
        # arrives with a different request, so the key covers the whole
        # request (target, title, interactions), not only the file bytes:
        # the same bytes under a new title or for another app are a new
        # operation, and an identical retry replays the recorded version.
        idempotency_key = idempotency_key_for(source_bytes, data_bytes, arguments)
        arguments["idempotency_key"] = idempotency_key
        sizes = {
            "source_files": len(source),
            "source_bytes": sum(len(text.encode("utf-8")) for text in source.values()),
            "data_bytes": len(data_bytes),
        }
        # What audit.jsonl records for the connector call: the same request
        # with sizes where the file contents are.
        audit_arguments = {
            **arguments,
            "source": f"[{sizes['source_files']} file(s), {sizes['source_bytes']} bytes "
            "from workspace files]",
            "data": f"[{sizes['data_bytes']} bytes from a workspace file]",
        }
        arguments["source"] = source
        arguments["data"] = data_object(data_bytes)

        result = await self._call_connector(tool, arguments, audit_arguments)
        if isinstance(result, ToolResult) and result.is_error:
            return result

        resolved_app_id = app_id or _extract_app_id(result)
        if not resolved_app_id:
            return ToolResult.error(
                "Error: the connector accepted the version but its reply carried no "
                f"app_id; poll {WORK_APP_POLL_TOOL} manually with the app id from "
                f"the reply: {str(result)[:300]}"
            )
        return await self._poll_build(resolved_app_id, result, sizes)

    # -- workspace collection -------------------------------------------------

    def _boundary(self) -> Path:
        """The directory this call may read from, and relative paths start at.

        It is the active turn's project (a WebUI conversation can be bound to
        one project inside the agent workspace), the same root the file tools
        use, and the agent workspace when no turn scope is bound. Unlike the
        file tools this tool stays inside it in every access mode: what it
        reads leaves the host.
        """
        project = current_tool_workspace(self._workspace).project_path
        return Path(project if project is not None else self._workspace).expanduser()

    def _resolve(self, raw: str, argument: str) -> Path:
        """Resolve one path argument the way ``read_file`` would, or refuse it.

        The guard is the file tools' ``resolve_workspace_path``; the
        sensitive-path rules are ``read_file``'s: ``is_sensitive_path`` on the
        path as given and again as resolved (a link under an innocent name, or
        a ``..`` that lands on credential material), and the workspace
        history is never readable.
        """
        if is_sensitive_path(raw):
            raise WorkAppPublishError(_sensitive_path_message(argument, raw))
        boundary = self._boundary()
        try:
            # allowed_dir pins the boundary to the turn's project itself: the
            # tool must never widen to media dirs or other extra roots.
            resolved = resolve_workspace_path(
                raw,
                boundary,
                allowed_dir=boundary,
                include_media_dir=False,
            )
        except Exception as exc:
            raise WorkAppPublishError(
                f"{argument} is outside the workspace or cannot be resolved: {raw}"
            ) from exc
        if is_sensitive_path(resolved):
            raise WorkAppPublishError(_sensitive_path_message(argument, raw))
        if self._is_history_path(resolved):
            raise WorkAppPublishError(
                f"{argument} is blocked (workspace history): {raw}"
            )
        return resolved

    def _is_history_path(self, resolved: Path) -> bool:
        """True for the workspace's undo history or anything under it (SM-01)."""
        try:
            history = history_dir_for(self._workspace)
        except (OSError, RuntimeError, ValueError):
            return False
        return resolved == history or history in resolved.parents

    def _read_file(
        self,
        raw: str,
        argument: str,
        *,
        limit: int,
        limit_label: str,
        suffixes: frozenset[str] | None = None,
    ) -> bytes:
        """Read the one regular file *raw* names, at most *limit* bytes."""
        resolved = self._resolve(raw, argument)
        if suffixes is not None and resolved.suffix.lower() not in suffixes:
            raise WorkAppPublishError(
                f"{argument} must be a {' or '.join(sorted(suffixes))} file: {raw}"
            )
        workspace_root = self._walk_anchor(self._boundary())
        try:
            parent_fd = _open_workspace_dir(workspace_root, resolved.parent)
        except FileNotFoundError as exc:
            raise WorkAppPublishError(f"{argument} file {raw} not found.") from exc
        except (OSError, ValueError) as exc:
            raise WorkAppPublishError(
                f"{argument} is not a readable file in the workspace: {raw}"
            ) from exc
        try:
            return _read_regular_at(
                parent_fd,
                resolved.name,
                limit=limit,
                label=f"{argument} file {raw}",
                too_large=f"{argument} file exceeds the {limit_label} limit",
            )
        finally:
            os.close(parent_fd)

    def _read_source(
        self, source_path: str | None, source_dir: str | None
    ) -> tuple[dict[str, str], bytes]:
        """Read the app source from ``source_path`` or ``source_dir``.

        Returns the connector-shaped ``{path: contents}`` map and the exact
        byte payload the idempotency key hashes.
        """
        # Stripping only decides whether an argument was given. The path is
        # resolved exactly as supplied: "app " and "app" are two directories.
        single = source_path or ""
        directory = source_dir or ""
        if single.strip() and directory.strip():
            raise WorkAppPublishError("give source_path or source_dir, not both.")
        if not single.strip() and not directory.strip():
            raise WorkAppPublishError(
                "source_path (one .tsx file) or source_dir (a directory holding "
                "src/) is required."
            )
        if single.strip():
            payload = self._read_file(
                single,
                "source_path",
                # The connector counts the published name against the limit.
                limit=MAX_SOURCE_BYTES - len(SINGLE_SOURCE_NAME.encode("utf-8")),
                limit_label="512 KiB",
                suffixes=frozenset({".tsx"}),
            )
            collected = [(SINGLE_SOURCE_NAME, payload)]
        else:
            collected = self._collect_source(directory)
        try:
            payload_map = {relative: body.decode("utf-8") for relative, body in collected}
        except UnicodeDecodeError as exc:
            raise WorkAppPublishError("source files must be UTF-8 text.") from exc
        # Hash the canonical wire form so the key depends only on what would be
        # sent, not on filesystem order.
        canonical = json.dumps(
            payload_map, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        return payload_map, canonical

    def _collect_source(self, source_dir: str) -> list[tuple[str, bytes]]:
        """Read every eligible ``src/**`` file under *source_dir*.

        Paths are resolved through the shared workspace guard; a directory
        outside the workspace is rejected before any file is read.
        """
        boundary = self._boundary()
        root = self._resolve(source_dir, "source_dir")
        # Everything below is opened relative to directory descriptors, one
        # component at a time with O_NOFOLLOW, starting at the boundary
        # root. A path check followed by an open by name could be raced:
        # swap a checked directory for a link and the open follows it.
        workspace_root = self._walk_anchor(boundary)
        try:
            root_fd = _open_workspace_dir(workspace_root, root)
        except (OSError, ValueError) as exc:
            raise WorkAppPublishError(
                f"source_dir is not a directory inside the workspace: {source_dir}"
            ) from exc
        collected: list[tuple[str, bytes]] = []
        try:
            try:
                src_fd = os.open("src", _DIR_FLAGS, dir_fd=root_fd)
            except OSError as exc:
                raise WorkAppPublishError(
                    f"{source_dir}/src must be a real directory (not a symlink) "
                    "holding the app source."
                ) from exc
            try:
                _walk_source(src_fd, "src", collected, depth=0, base=root)
            finally:
                os.close(src_fd)
        finally:
            os.close(root_fd)
        if not collected:
            raise WorkAppPublishError(
                f"no source files found under {source_dir}/src "
                f"(looked for {', '.join(sorted(SOURCE_EXTENSIONS))} files)."
            )
        return collected

    def _read_data(self, data_path: str) -> bytes:
        """Read the data JSON file through the workspace guard."""
        if not data_path.strip():
            raise WorkAppPublishError("data_path is required.")
        payload = self._read_file(
            data_path, "data_path", limit=MAX_DATA_BYTES, limit_label="2 MiB"
        )
        # Checked here so a bad file fails before any connector tool is
        # looked up. The message never quotes the file.
        try:
            parsed: Any = json.loads(payload.decode("utf-8"))
        except UnicodeDecodeError as exc:
            raise WorkAppPublishError(
                f"data_path file is not UTF-8 text: {data_path}"
            ) from exc
        except json.JSONDecodeError as exc:
            raise WorkAppPublishError(
                f"data_path file is not valid JSON (line {exc.lineno}, column "
                f"{exc.colno}: {exc.msg}): {data_path}"
            ) from exc
        except ValueError as exc:
            raise WorkAppPublishError(
                f"data_path file is not valid JSON: {data_path}"
            ) from exc
        if not isinstance(parsed, dict):
            raise WorkAppPublishError(
                "data_path file must hold one JSON object ({...}) at the top level, "
                f"not a {_json_kind(parsed)}: {data_path}"
            )
        return payload

    def _walk_anchor(self, boundary: Path) -> Path:
        """Where the descriptor walk starts for a path inside *boundary*.

        A turn's project inside the agent workspace is itself an entry that
        could be swapped for a link, so the walk starts at the agent
        workspace and opens the project entry with O_NOFOLLOW too. A project
        elsewhere has no trusted parent here and is opened directly.
        """
        resolved = boundary.resolve(strict=False)
        workspace = self._workspace.resolve(strict=False)
        return workspace if resolved.is_relative_to(workspace) else resolved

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

    async def _call_connector(
        self,
        tool: Tool,
        arguments: dict[str, Any],
        audit_arguments: dict[str, Any] | None = None,
    ) -> str:
        """Run one MCP call through the registry (idempotency meta, retries).

        *audit_arguments* replaces *arguments* in the audit log when the call
        carries file contents.
        """
        assert self._tool_registry is not None
        try:
            return await self._tool_registry.execute(
                tool.name, arguments, audit_params=audit_arguments
            )
        except Exception:
            logger.exception("work_app_publish: connector call {} failed", tool.name)
            return ToolResult.error(
                f"Error: the connector call {tool.name} raised an exception; the "
                "outcome is unknown. Check whether the version was queued before "
                "publishing again."
            )

    async def _poll_build(
        self, app_id: str, publish_result: str, sizes: dict[str, int]
    ) -> str:
        """Poll ``work_app_poll`` until the version is ready or failed."""
        status, version_id, diagnostics = _version_fields(
            _reply_body(publish_result).get("version"), "unknown"
        )
        if not version_id:
            # Without the ID there is nothing to match in the poll: any
            # version it lists could be someone else's build. The reply can
            # go missing whole (the registry redacts token-shaped text).
            return _result_json(
                app_id,
                "",
                status,
                "The connector's reply carried no version_id, so the build state "
                "could not be confirmed: the version may or may not have been "
                f"accepted. Check {WORK_APP_POLL_TOOL} for the app before "
                "publishing again.",
                sizes,
            )
        poll_tool = self._find_connector_tool(WORK_APP_POLL_TOOL)
        if poll_tool is None:
            return _result_json(
                app_id,
                version_id,
                status,
                f"The version was accepted, but no '{WORK_APP_POLL_TOOL}' connector "
                "tool is registered, so the build state was not checked.",
                sizes,
            )
        poll_error = ""
        seen = False
        for attempt in range(POLL_ATTEMPTS):
            poll_result = await self._call_connector(poll_tool, {"app_id": app_id})
            polled = _extract_build_state(poll_result, version_id)
            if polled is not None:
                status, version_id, diagnostics = polled
                poll_error = ""
                seen = True
            elif isinstance(poll_result, ToolResult) and poll_result.is_error:
                poll_error = str(poll_result)[:300]
            if status in _TERMINAL_BUILD_STATES:
                break
            if attempt < POLL_ATTEMPTS - 1:
                await asyncio.sleep(POLL_INTERVAL_SECONDS)
        if status == "failed":
            # Still the {app_id, version_id, status, diagnostics} object, but
            # flagged as a tool error so the model repairs the source.
            return ToolResult.error(
                "Error: the Work App build failed. "
                + _result_json(
                    app_id, version_id, status, diagnostics or "(none returned)", sizes
                )
            )
        if status not in _TERMINAL_BUILD_STATES and poll_error:
            # The last known state is stale: say why instead of implying the
            # build is merely slow.
            diagnostics = (
                f"The build state could not be read ({WORK_APP_POLL_TOOL} failed: "
                f"{poll_error}). The status is the last one seen."
            )
        elif status not in _TERMINAL_BUILD_STATES and not seen:
            # e.g. a retried older version that newer ones pushed out of the
            # recent list: the status is only what the publish reply recorded.
            diagnostics = (
                f"{WORK_APP_POLL_TOOL} does not list this version, so its build "
                "state could not be confirmed. The status is the one recorded "
                "when the version was accepted."
            )
        return _result_json(app_id, version_id, status, diagnostics, sizes)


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


def _json_kind(value: Any) -> str:
    """Name a parsed JSON value's type for an error message."""
    if isinstance(value, list):
        return "list"
    if isinstance(value, str):
        return "string"
    if isinstance(value, bool):
        return "boolean"
    if value is None:
        return "null"
    return "number"


def _sensitive_path_message(argument: str, raw: str) -> str:
    # The wording read_file uses for the same refusal.
    return f"{argument} {raw} is blocked (sensitive path — credentials or key material)."


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
# O_NONBLOCK keeps a FIFO from stalling the open before fstat can refuse it.
_FILE_FLAGS = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
_MAX_SOURCE_DEPTH = 16


def _result_json(
    app_id: str,
    version_id: str,
    status: str,
    diagnostics: str,
    sizes: dict[str, int] | None = None,
) -> str:
    """The tool's whole reply: a status and byte counts, not the files.

    *diagnostics* is the connector's bounded build output for a failed build.
    """
    return json.dumps(
        {
            "app_id": app_id,
            "version_id": version_id,
            "status": status,
            "diagnostics": diagnostics,
            **(sizes or {}),
        },
        ensure_ascii=False,
    )


def _open_workspace_dir(workspace_root: Path, directory: Path) -> int:
    """Open *directory* by walking down from *workspace_root* without links.

    Each component is opened relative to its parent's descriptor with
    ``O_NOFOLLOW``, so a component swapped for a symlink after any earlier
    path check fails to open instead of leading out of the workspace.
    Raises ``ValueError`` when *directory* is not under *workspace_root*.
    """
    parts = directory.relative_to(workspace_root).parts
    fd = os.open(workspace_root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in parts:
            next_fd = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = next_fd
    except BaseException:
        os.close(fd)
        raise
    return fd


def _walk_source(
    dir_fd: int,
    prefix: str,
    collected: list[tuple[str, bytes]],
    *,
    depth: int,
    base: Path,
) -> None:
    """Collect eligible source files under *dir_fd* into *collected*.

    Directories are entered through their descriptor with ``O_NOFOLLOW``; a
    symlinked directory is skipped, and a symlinked file with a source
    extension is an error rather than a silent omission. *base* is the
    resolved directory that holds ``src/``: a file whose real path matches
    the sensitive-path rules (``credentials.json``, anything under
    ``.ssh/``) stops the publish, as it stops ``read_file``.
    """
    if depth > _MAX_SOURCE_DEPTH:
        raise WorkAppPublishError("source directories are nested too deeply.")
    for name in sorted(os.listdir(dir_fd)):
        relative = f"{prefix}/{name}"
        # A real directory that cannot be opened, or an entry that vanished
        # mid-walk, is an error: skipping it would publish an app with part
        # of its source missing. (A symlinked directory is not S_ISDIR here
        # and is left out on purpose.)
        try:
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError as exc:
            raise WorkAppPublishError(f"could not read {relative}: {exc}") from exc
        if stat.S_ISDIR(info.st_mode):
            try:
                child_fd = os.open(name, _DIR_FLAGS, dir_fd=dir_fd)
            except OSError as exc:
                raise WorkAppPublishError(
                    f"could not read directory {relative}: {exc}"
                ) from exc
            try:
                _walk_source(child_fd, relative, collected, depth=depth + 1, base=base)
            finally:
                os.close(child_fd)
            continue
        if Path(name).suffix.lower() not in SOURCE_EXTENSIONS:
            continue
        if is_sensitive_path(base / relative):
            raise WorkAppPublishError(_sensitive_path_message("source file", relative))
        if len(collected) >= MAX_SOURCE_FILES:
            raise WorkAppPublishError(f"source exceeds the {MAX_SOURCE_FILES}-file limit.")
        # Mirrors the connector's per-entry accounting: name + contents.
        used = sum(len(path.encode("utf-8")) + len(body) for path, body in collected)
        payload = _read_regular_at(
            dir_fd,
            name,
            limit=MAX_SOURCE_BYTES - used - len(relative.encode("utf-8")),
            label=relative,
            too_large="source exceeds the 512 KiB limit",
        )
        collected.append((relative, payload))


def _read_regular_at(
    dir_fd: int,
    name: str,
    *,
    limit: int,
    label: str,
    too_large: str,
) -> bytes:
    """Read the regular file *name* in *dir_fd*, at most *limit* bytes.

    The file is opened relative to an already-open directory with
    ``O_NOFOLLOW``: neither a symlinked file nor a swapped parent directory
    can redirect the read to another tenant's files or the host. The size is
    checked on the open descriptor and the read is bounded, so an oversize
    file is refused without loading it.
    """
    try:
        fd = os.open(name, _FILE_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError as exc:
        raise WorkAppPublishError(f"{label} not found.") from exc
    except PermissionError as exc:
        raise WorkAppPublishError(f"could not read {label}: permission denied.") from exc
    except OSError as exc:
        raise WorkAppPublishError(
            f"could not read {label}: symlinks and special files are not published."
        ) from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise WorkAppPublishError(f"{label} is not a regular file.")
        if limit < 0 or info.st_size > limit:
            raise WorkAppPublishError(f"{too_large} (this file: {info.st_size} bytes).")
        chunks: list[bytes] = []
        remaining = limit + 1
        while remaining:
            chunk = os.read(fd, min(64 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    except OSError as exc:
        raise WorkAppPublishError(f"could not read {label}: {exc}") from exc
    finally:
        os.close(fd)
    payload = b"".join(chunks)
    if len(payload) > limit:
        raise WorkAppPublishError(f"{too_large}.")
    return payload


def _action_arguments(
    *,
    feedback_action_id: str | None,
    feedback_allow_comment: bool,
    open_url_action_id: str | None,
    open_url_field: str | None,
) -> dict[str, Any]:
    """Build the connector's flat interaction fields from the optional inputs.

    The connector's MCP schema is closed and has no ``actions`` array: it
    takes these four fields and builds the declarations itself.
    """
    arguments: dict[str, Any] = {}
    feedback_id = (feedback_action_id or "").strip()
    if feedback_id:
        arguments["feedback_action_id"] = feedback_id
        if feedback_allow_comment:
            arguments["feedback_allow_comment"] = True
    elif feedback_allow_comment:
        raise WorkAppPublishError("feedback_allow_comment requires feedback_action_id.")
    open_url_id = (open_url_action_id or "").strip()
    field = (open_url_field or "").strip() if isinstance(open_url_field, str) else ""
    if bool(open_url_id) != bool(field):
        raise WorkAppPublishError(
            "open_url_action_id and open_url_field must be provided together."
        )
    if open_url_id:
        arguments["open_url_action_id"] = open_url_id
        arguments["open_url_field"] = field
    return arguments


def _reply_body(reply: Any) -> dict[str, Any]:
    """Return the ``result`` object of a connector reply, or ``{}``.

    Replies are ``{"security_notice": ..., "result": {...}}``; a bare object
    (no envelope) is accepted too so a connector change cannot hide the build
    state.
    """
    try:
        parsed: Any = json.loads(str(reply))
    except (TypeError, ValueError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    mapping = cast(dict[str, Any], parsed)
    body: Any = mapping.get("result")
    if isinstance(body, dict):
        return cast(dict[str, Any], body)
    return mapping


def _extract_app_id(result: Any) -> str:
    """Pull ``app_id`` out of the connector's ``work_app_create`` reply."""
    body = _reply_body(result)
    for holder in (body.get("app"), body.get("version"), body):
        if isinstance(holder, dict):
            candidate = cast(dict[str, Any], holder).get("app_id")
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


def _extract_build_state(poll_result: Any, version_id: str) -> tuple[str, str, str] | None:
    """Extract ``(status, version_id, diagnostics)`` for the published version.

    ``work_app_poll`` returns the app with its recent ``versions`` (newest
    first). The published version is matched by ID: the app's selected
    version is the wrong one to read, because a failed build leaves the last
    healthy version selected. ``current_version`` counts only when it is the
    published version. The match is exact: an unknown *version_id* or an
    entry without an ID matches nothing. Returns ``None`` when the reply does
    not show the version (an error reply, or a version no longer in the
    recent list).
    """
    if not version_id:
        return None
    body = _reply_body(poll_result)
    versions: Any = body.get("versions")
    candidates: list[Any] = list(cast(list[Any], versions)) if isinstance(versions, list) else []
    # An idempotent retry can return a version old enough to have left the
    # recent list while still being the selected one.
    for key in ("current_version", "version"):
        single: Any = body.get(key)
        if isinstance(single, dict):
            candidates.append(single)
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        status, candidate_id, diagnostics = _version_fields(candidate, "")
        if not status:
            continue
        if candidate_id != version_id:
            continue
        return status, version_id, diagnostics
    return None


def idempotency_key_for(
    source_bytes: bytes,
    data_bytes: bytes,
    request: dict[str, Any] | None = None,
) -> str:
    """``wap-<sha256(source bytes + data bytes [+ request])[:32]>``.

    *request* is the rest of the connector call (target app, title,
    interaction fields). It is part of the key because ziggy-work rejects one
    key reused for a different request with a 409.
    """
    digest = hashlib.sha256(source_bytes + data_bytes)
    if request:
        digest.update(
            json.dumps(request, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
                "utf-8"
            )
        )
    return f"wap-{digest.hexdigest()[:32]}"
