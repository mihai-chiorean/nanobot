"""HTTP API handler extracted from WebSocketChannel.

Handles all non-WebSocket HTTP routes: bootstrap, sessions, settings,
media, commands, sidebar state, static file serving, and token management.

Also houses shared HTTP utility functions used by both this module and
``websocket.py`` to avoid circular imports.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from loguru import logger
from websockets.datastructures import Headers
from websockets.http11 import Request as WsRequest
from websockets.http11 import Response

from nanobot.command.builtin import builtin_command_palette
from nanobot.cron.session_turns import is_bound_cron_job
from nanobot.cron.types import CronJob, CronSchedule
from nanobot.security.workspace_access import WorkspaceScope
from nanobot.session.ask_ledger import ask_ledger_for_read, ask_state, pending_ask_summary
from nanobot.session.chat_model import (
    CHAT_MODEL_METADATA_KEY,
    chat_model_from_metadata,
    chat_model_metadata_value,
)
from nanobot.session.manager import (
    _PUBLISHED_GRANTS_KEY,  # pyright: ignore[reportPrivateUsage]
    _PUBLISHED_MESSAGE_ID_KEY,  # pyright: ignore[reportPrivateUsage]
    _PUBLISHED_PROVENANCE_KEY,  # pyright: ignore[reportPrivateUsage]
    SessionManager,
)
from nanobot.session.model_selection import model_preset_from_metadata
from nanobot.session.recovery import RecoveryActionError
from nanobot.session.session_handles import (
    SessionHandleResolver,
)
from nanobot.triggers.local_types import LocalTrigger
from nanobot.utils.activity_history import project_activity_history
from nanobot.utils.sensitive import redact_if_sensitive
from nanobot.webui.automation_results import cron_run_response, trigger_run_response
from nanobot.webui.chat_model_api import (
    CHAT_MODEL_PATH,
    ChatModelError,
    apply_choice,
    chat_model_payload,
    parse_set_body,
)
from nanobot.webui.chat_model_api import (
    MAX_BODY_BYTES as _CHAT_MODEL_MAX_BODY,
)
from nanobot.webui.file_preview import (
    WebUIFilePreviewError,
    file_preview_availability_payload,
    file_preview_payload,
)
from nanobot.webui.gateway_tokens import GatewayTokenStore, token_response_payload
from nanobot.webui.http_utils import JSONResponseMetrics
from nanobot.webui.http_utils import accepts_gzip as _accepts_gzip
from nanobot.webui.http_utils import (
    case_insensitive_header as _case_insensitive_header,
)
from nanobot.webui.http_utils import (
    combined_list_header as _combined_list_header,
)
from nanobot.webui.http_utils import (
    host_for_url as _host_for_url,
)
from nanobot.webui.http_utils import (
    http_error as _http_error,
)
from nanobot.webui.http_utils import (
    http_json_response as _http_json_response,
)
from nanobot.webui.http_utils import (
    http_response as _http_response,
)
from nanobot.webui.http_utils import (
    is_local_browser_request as _is_local_browser_request,
)
from nanobot.webui.http_utils import (
    is_localhost as _is_localhost,
)
from nanobot.webui.http_utils import is_loopback_host as _is_loopback_host
from nanobot.webui.http_utils import (
    is_trusted_proxy_authenticated_request as _is_trusted_proxy_authenticated_request,
)
from nanobot.webui.http_utils import (
    issue_route_secret_matches as _issue_route_secret_matches,
)
from nanobot.webui.http_utils import (
    normalize_config_path as _normalize_config_path,
)
from nanobot.webui.http_utils import (
    parse_query as _parse_query,
)
from nanobot.webui.http_utils import (
    parse_request_path as _parse_request_path,
)
from nanobot.webui.http_utils import (
    query_first as _query_first,
)
from nanobot.webui.http_utils import (
    safe_host_header as _safe_host_header,
)
from nanobot.webui.ingress_policy import WebUIIngressPolicy
from nanobot.webui.media_gateway import WebUIMediaGateway
from nanobot.webui.models_api import (
    MODELS_PATH,
    UNAVAILABLE_BODY,
    UNAVAILABLE_ETAG,
    encode_models_payload,
    models_payload,
)
from nanobot.webui.native_folder_picker import (
    NativeFolderPickerError,
    native_folder_picker_available,
    pick_native_folder,
)
from nanobot.webui.session_automations import (
    all_automations_payload,
    serialize_automation_jobs,
    session_automation_jobs,
    session_automations_payload,
)
from nanobot.webui.session_context import session_context_payload
from nanobot.webui.session_identity import (
    is_valid_webui_chat_id,
    is_webui_session_key,
    webui_chat_id,
    webui_session_key,
)
from nanobot.webui.session_list_index import (
    ASK_PENDING_INDEX_FIELD,
    WEBUI_SESSION_INDEX_INTERNAL_FIELDS,
    indexed_workspace_scope,
    list_webui_sessions,
)
from nanobot.webui.shared_rooms_http import request_json
from nanobot.webui.sidebar_state import (
    read_webui_sidebar_state,
    write_webui_sidebar_state,
)
from nanobot.webui.skills_api import (
    SkillManagementError,
    delete_webui_skill,
    set_webui_skill_enabled,
    webui_skill_detail_payload,
    webui_skills_payload,
)
from nanobot.webui.skills_marketplace import (
    SkillsMarketplaceError,
    install_marketplace_skill,
    marketplace_skill_trends,
    search_marketplace_skills,
    trending_marketplace_skills,
)
from nanobot.webui.thread_disk import delete_webui_thread
from nanobot.webui.title_backfill_runner import TitleBackfillRunner
from nanobot.webui.transcript import (
    TranscriptReplayStats,
    build_webui_thread_response,
    build_webui_trace_detail_response,
    webui_transcript_revision,
)
from nanobot.webui.workspaces import WebUIWorkspaceController

_SLOW_WEBUI_HTTP_LOG_MS = 1_000
_WEBUI_MUTATION_PAYLOAD_ATTR = "_nanobot_webui_mutation_payload"
_WEBUI_MUTATION_REQUEST_ATTR = "_nanobot_webui_mutation_request"
_NO_STORE_HEADERS = [("Cache-Control", "no-store")]
# Publication ids are 128-bit hex tokens minted by ``SessionManager``; any
# other spelling is not a capability and must not reach the store (MIT-1030).
_PUBLISHED_FILE_ID_RE = re.compile(r"^[0-9a-f]{32}$")


_OWNER_HTTP_SESSION_DELETE_RE = re.compile(r"^/api/sessions/([^/]+)/delete$")
# Owner-bearer automation delete over plain HTTP (MIT-2367). Matched by exact
# string equality in ``dispatch``: the other automation actions on the same
# prefix (enable, disable, run, update) stay WebSocket-only.
_OWNER_HTTP_AUTOMATION_DELETE_PATH = "/api/webui/automations/delete"
_OWNER_HTTP_AUTOMATION_DELETE_MAX_BODY = 4096
_OWNER_HTTP_AUTOMATION_ID_MAX_LEN = 256
# Owner-bearer title backfill start/status (MIT-2256). Exact path, matched by
# string equality in ``dispatch``: POST starts one run, GET reports counts.
_OWNER_HTTP_TITLE_BACKFILL_PATH = "/api/webui/sessions/backfill-titles"
_OWNER_HTTP_TITLE_BACKFILL_MAX_BODY = 4096


def _quoted_etag(revision: str) -> str:
    return f'"{revision}"'


def _etag_matches(value: str, etag: str) -> bool:
    return any(
        candidate.strip().removeprefix("W/") in {"*", etag}
        for candidate in value.split(",")
    )


@dataclass(slots=True)
class _WebUIThreadDiagnostics:
    transcript: TranscriptReplayStats = field(default_factory=TranscriptReplayStats)
    response: JSONResponseMetrics = field(default_factory=JSONResponseMetrics)
    session_hash: str = ""
    build_ms: float = 0.0
    total_ms: float = 0.0
    event_loop_lag_ms: float = 0.0

_WEBUI_MUTATION_PATHS = {
    "automation.enable": "/api/webui/automations/enable",
    "automation.disable": "/api/webui/automations/disable",
    "automation.delete": "/api/webui/automations/delete",
    "automation.run": "/api/webui/automations/run",
    "automation.update": "/api/webui/automations/update",
    "skill.install": "/api/webui/skills/install",
    "skill.update": "/api/webui/skills/update",
    "skill.delete": "/api/webui/skills/delete",
    "sidebar.update": "/api/webui/sidebar-state/update",
    "workspace.pick_folder": "/api/workspaces/pick-folder",
    "recovery.continue": "/api/webui/recovery/continue",
    "recovery.dismiss": "/api/webui/recovery/dismiss",
    "settings.agent.update": "/api/settings/update",
    "settings.model_configuration.create": "/api/settings/model-configurations/create",
    "settings.model_configuration.update": "/api/settings/model-configurations/update",
    "settings.model_configuration.delete": "/api/settings/model-configurations/delete",
    "settings.model_configuration.migrate": "/api/settings/model-configurations/migrate",
    "settings.model_call_order.update": "/api/settings/model-call-order/update",
    "settings.provider.update": "/api/settings/provider/update",
    "settings.provider.create": "/api/settings/provider/create",
    "settings.provider.oauth_login": "/api/settings/provider/oauth-login",
    "settings.provider.oauth_complete": "/api/settings/provider/oauth-login/complete",
    "settings.provider.oauth_logout": "/api/settings/provider/oauth-logout",
    "settings.web_search.update": "/api/settings/web-search/update",
    "settings.api_service.start": "/api/settings/api-service/start",
    "settings.api_service.stop": "/api/settings/api-service/stop",
    "settings.image_generation.update": "/api/settings/image-generation/update",
    "settings.transcription.update": "/api/settings/transcription/update",
    "settings.runtime_config.update": "/api/settings/runtime-config/update",
    "settings.network_safety.update": "/api/settings/network-safety/update",
    "settings.cli_app.install": "/api/settings/cli-apps/install",
    "settings.cli_app.update": "/api/settings/cli-apps/update",
    "settings.cli_app.uninstall": "/api/settings/cli-apps/uninstall",
    "settings.cli_app.test": "/api/settings/cli-apps/test",
    "settings.feature.enable": "/api/settings/nanobot-features/enable",
    "settings.feature.disable": "/api/settings/nanobot-features/disable",
    "settings.channel.validate": "/api/settings/channels/validate",
    "settings.channel.configure": "/api/settings/channels/configure",
    "settings.pairing.approve": "/api/settings/pairing/approve",
    "settings.pairing.deny": "/api/settings/pairing/deny",
    "settings.mcp.enable": "/api/settings/mcp-presets/enable",
    "settings.mcp.disable": "/api/settings/mcp-presets/disable",
    "settings.mcp.remove": "/api/settings/mcp-presets/remove",
    "settings.mcp.test": "/api/settings/mcp-presets/test",
    "settings.mcp.reconnect": "/api/settings/mcp-presets/reconnect",
    "settings.mcp.custom": "/api/settings/mcp-presets/custom",
    "settings.mcp.import": "/api/settings/mcp-presets/import",
    "settings.mcp.import_cursor": "/api/settings/mcp-presets/import-cursor",
    "settings.mcp.tools": "/api/settings/mcp-presets/tools",
    "settings.mcp.oauth_start": "/api/settings/mcp-oauth/start",
    "settings.mcp.oauth_complete": "/api/settings/mcp-oauth/complete",
    "settings.mcp.oauth_cancel": "/api/settings/mcp-oauth/cancel",
}

_WEBUI_CHANNEL_CONNECT_ACTIONS = {
    "settings.channel.connect.start": "start",
    "settings.channel.connect.poll": "poll",
    "settings.channel.connect.cancel": "cancel",
}

# Fix for #5190: On Windows, mimetypes.guess_type() reads the registry key
# HKEY_CLASSES_ROOT\.js\Content Type, which is commonly set to 'text/plain'
# because .js is associated with Windows Script Host rather than web JavaScript.
# That registry value overrides Python's built-in mapping and causes browsers to
# reject ES module scripts with:
#   Failed to load module script: Expected a JavaScript-or-Wasm module script
#   but the server responded with a MIME type of "text/plain".
# We explicitly register correct MIME types for common web static assets here
# (module-import time) so all callers of mimetypes.guess_type() in this process
# benefit, regardless of host registry configuration.
_MIME_FIXES: dict[str, str] = {
    ".js":    "application/javascript",
    ".mjs":   "application/javascript",
    ".css":   "text/css",
    ".html":  "text/html",
    ".json":  "application/json",
    ".svg":   "image/svg+xml",
    ".wasm":  "application/wasm",
}

for _ext, _ctype in _MIME_FIXES.items():
    mimetypes.add_type(_ctype, _ext, strict=True)


if TYPE_CHECKING:
    from nanobot.bus.queue import MessageBus
    from nanobot.channels.websocket.runtime import WebSocketConfig
    from nanobot.cron.service import CronService
    from nanobot.providers.gateway_models import GatewayModelsClient
    from nanobot.triggers.local_store import LocalTriggerStore
    from nanobot.webui.settings_services import WebUISettingsServices

def _decode_api_key(raw_key: str) -> str | None:
    key = unquote(raw_key)
    _api_key_re = re.compile(r"^[A-Za-z0-9_:.-]{1,128}$")
    if _api_key_re.match(key) is None:
        return None
    return key


def _valid_session_title(value: Any) -> bool:
    """Owner-route title gate, mirroring production's ``_valid_session_title``.

    Non-empty after trimming, at most 120 characters, and free of Cc
    control characters. The route 400s on anything else, so a title that
    cannot be stored never reaches the manager.
    """
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if not 1 <= len(stripped) <= 120:
        return False
    return not any(unicodedata.category(character) == "Cc" for character in stripped)


def _mutation_payload(request: WsRequest) -> dict[str, Any] | None:
    payload = getattr(request, _WEBUI_MUTATION_PAYLOAD_ATTR, None)
    if not isinstance(payload, dict):
        return None
    return cast(dict[str, Any], payload)


def _request_query(request: WsRequest) -> dict[str, list[str]]:
    payload = _mutation_payload(request)
    if payload is None:
        return _parse_query(request.path)
    query: dict[str, list[str]] = {}
    for key, value in payload.items():
        if not key:
            continue
        if isinstance(value, bool):
            text = "true" if value else "false"
        elif value is None:
            text = ""
        elif isinstance(value, (dict, list)):
            text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        else:
            text = str(value)
        query[key] = [text]
    return query


def _is_room_chat(metadata: Mapping[str, Any]) -> bool:
    return metadata.get("shared_room") is True


def _session_model_preset(metadata: Mapping[str, Any]) -> str | None:
    try:
        return model_preset_from_metadata(metadata)
    except ValueError:
        return None


def _default_model_name_from_config(config_path: Path | None = None) -> str | None:
    try:
        from nanobot.config.loader import load_config
        model = load_config(config_path).resolve_preset().model.strip()
        return model or None
    except Exception as e:
        logger.debug("bootstrap model_name could not load from config: {}", e)
        return None


def _resolve_bootstrap_model_name(
    runtime_name: Callable[[], str | None] | None,
    config_path: Path | None = None,
) -> str:
    if runtime_name is not None:
        try:
            raw = runtime_name()
        except Exception as e:
            logger.debug("bootstrap runtime model resolver failed: {}", e)
        else:
            if isinstance(raw, str):
                stripped = raw.strip()
                if stripped:
                    return stripped
    return _default_model_name_from_config(config_path) or ""


# ---------------------------------------------------------------------------
# GatewayHTTPHandler
# ---------------------------------------------------------------------------


class GatewayHTTPHandler:
    """Handles all HTTP routes served alongside the WebSocket endpoint.

    Routes HTTP requests and delegates stateful work to explicit gateway
    services owned by the composition layer.
    """

    def __init__(
        self,
        *,
        config: WebSocketConfig,
        session_manager: SessionManager | None,
        static_dist_path: Path | None,
        runtime_model_name: Callable[[], str | None] | None,
        runtime_surface: str,
        runtime_capabilities_overrides: dict[str, Any] | None,
        bus: MessageBus,
        tokens: GatewayTokenStore,
        media: WebUIMediaGateway,
        ingress: WebUIIngressPolicy,
        workspaces: WebUIWorkspaceController,
        settings: WebUISettingsServices,
        skills_workspace_path: Path,
        disabled_skills: set[str] | None = None,
        cron_service: CronService | None = None,
        local_trigger_store: LocalTriggerStore | None = None,
        cron_pending_job_ids: Callable[[str], set[str]] | None = None,
        local_trigger_pending_ids: Callable[[str], set[str]] | None = None,
        channel_feature_action: Callable[..., Any] | None = None,
        channel_runtime_status: Callable[[], dict[str, Any]] | None = None,
        mcp_runtime_status: Callable[[], Mapping[str, str]] | None = None,
        mcp_reload: Callable[[], Awaitable[dict[str, Any]]] | None = None,
        skill_state_action: Callable[[set[str]], None] | None = None,
        recovery_action: (
            Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]] | None
        ) = None,
        gateway_models: Callable[[], GatewayModelsClient | None] | None = None,
        title_backfill: TitleBackfillRunner | None = None,
        log: Any = logger,
    ) -> None:
        self.config = config
        # The active provider's inference-gateway model list, or None when it
        # has no ``inferenceGateway`` flag (then /api/webui/models is 404).
        self.gateway_models = gateway_models
        # The gateway-owned title backfill (MIT-2256), or None when no runtime
        # resolver is wired (then /api/webui/sessions/backfill-titles is 404).
        self.title_backfill = title_backfill
        self.session_manager = session_manager
        self.static_dist_path = static_dist_path
        self.runtime_model_name = runtime_model_name
        self.bus = bus
        self.tokens = tokens
        self.media = media
        self.ingress = ingress
        self.workspaces = workspaces
        self.settings = settings
        self.skills_workspace_path = skills_workspace_path
        self.disabled_skills: set[str] = (
            disabled_skills if disabled_skills is not None else set()
        )
        self.skill_state_action = skill_state_action
        self.recovery_action = recovery_action
        self._skill_install_lock = asyncio.Lock()
        self._folder_picker_lock = asyncio.Lock()
        self.cron_service = cron_service
        self.local_trigger_store = local_trigger_store
        self.cron_pending_job_ids = cron_pending_job_ids
        self.local_trigger_pending_ids = local_trigger_pending_ids
        self._log = log
        self._runtime_surface = runtime_surface
        # Ziggy-local (MIT-1010): shared rooms. Attached by the channel once it
        # owns the credential store; ``None`` leaves every room route absent,
        # which is the correct posture for a runtime without shared rooms.
        self.shared_rooms: Any | None = None
        # Ziggy-local (MIT-1010): /api/work*. Attached by the channel once it
        # owns the Work store; ``None`` leaves every Work route absent.
        self.work: Any | None = None

        from nanobot.webui.settings_api import runtime_capabilities as _rc
        from nanobot.webui.settings_routes import WebUISettingsRouter

        self._capabilities = _rc(runtime_surface, runtime_capabilities_overrides or {})
        self.settings_routes = WebUISettingsRouter(
            settings=settings,
            bus=bus,
            logger=self._log,
            check_api_token=self.check_api_token,
            parse_query=_parse_query,
            json_response=_http_json_response,
            error_response=_http_error,
            runtime_surface=runtime_surface,
            runtime_capabilities=self._capabilities,
            channel_feature_action=channel_feature_action,
            channel_runtime_status=channel_runtime_status,
            mcp_runtime_status=mcp_runtime_status,
            mcp_reload=mcp_reload,
            mcp_oauth_redirect_uri=self._mcp_oauth_redirect_uri,
        )

    @property
    def skills_loader(self) -> Any:
        """A skill resolver honoring the live ``disabled_skills`` set.

        Built on each access because the set mutates through the WebUI's
        skill-state routes (and ``skill_state_action``): a skill disabled
        mid-run must be unknown to the next Work task that names it.
        """
        from nanobot.agent.skills import SkillsLoader

        return SkillsLoader(
            self.skills_workspace_path,
            disabled_skills=set(self.disabled_skills),
        )

    def workspace_full_access_available(
        self,
        connection: Any,
        headers: Any | None = None,
    ) -> bool:
        """Return whether this request may opt into Full Access.

        A reverse proxy can make a remote browser look like a localhost TCP
        peer. Inspect the original browser headers before granting this
        capability so proxy-local requests keep the remote restriction.
        """
        if self._runtime_surface == "native":
            return True
        if headers is None:
            request = getattr(connection, "request", None)
            headers = getattr(request, "headers", None)
        if not isinstance(headers, Mapping):
            # Lightweight in-process test connections do not carry a
            # handshake request. Real WebSocket connections do.
            return _is_localhost(connection)
        return _is_local_browser_request(connection, headers)

    def workspace_folder_picker_available(
        self,
        connection: Any,
        request: WsRequest,
    ) -> bool:
        return (
            _is_loopback_host(self.config.host)
            and _is_local_browser_request(connection, request.headers)
            and native_folder_picker_available()
        )

    # -- Token management ---------------------------------------------------

    def check_api_token(self, request: WsRequest) -> bool:
        if getattr(request, "_nanobot_trusted_proxy_authenticated", False):
            return True
        return self.tokens.check_api_token(request)

    # -- Main dispatch ------------------------------------------------------

    async def dispatch(self, connection: Any, request: WsRequest) -> Any | None:
        """Route an HTTP request. Returns Response or None."""
        got, _ = _parse_request_path(request.path)
        started = time.perf_counter()
        response: Any | None = None
        setattr(
            request,
            "_nanobot_trusted_proxy_authenticated",
            _is_trusted_proxy_authenticated_request(connection, request.headers, self.config),
        )

        try:
            owner_delete = _OWNER_HTTP_SESSION_DELETE_RE.match(got)
            if owner_delete is not None:
                response = self._handle_owner_http_session_delete(
                    request, owner_delete.group(1)
                )
                return response
            if (
                got == _OWNER_HTTP_AUTOMATION_DELETE_PATH
                and getattr(request, "method", "GET") == "POST"
            ):
                # Exact path, POST only. Any other method on this path falls
                # through to the WS-mutation gate below and keeps its 405.
                response = self._handle_owner_http_automation_delete(request)
                return response
            if got == MODELS_PATH:
                response = await self._handle_owner_http_models(request)
                return response
            if got == CHAT_MODEL_PATH:
                response = await self._handle_owner_http_chat_model(request)
                return response
            if got == _OWNER_HTTP_TITLE_BACKFILL_PATH:
                response = self._handle_owner_http_title_backfill(request)
                return response
            if got == "/api/settings/update":
                # Plain-HTTP owner route (MIT-1431). The WebUI settings editor
                # reaches this with an owner API bearer token, exactly as the
                # 0.2.x client did; ``settings.agent.update`` over the
                # authenticated WebSocket still mutates through
                # ``dispatch_webui_mutation`` and is unaffected. Served here --
                # before the WS-mutation gate below, which otherwise 405s it --
                # so a proxied room guest with no owner token is refused the
                # same way as the other owner routes (``tokens.check_api_token``
                # is bearer-only; a room ``nbrt_`` credential is a different
                # audience and never passes).
                if getattr(request, "method", "GET") not in {"GET", "POST"}:
                    return _http_error(405, "Method Not Allowed")
                response = self._handle_settings_update(request)
                return response
            if self._is_webui_mutation_path(got):
                return _http_error(
                    405,
                    "WebUI mutations require an authenticated WebSocket",
                )
            response = await self._dispatch_resolved(connection, request, got)
            return response
        finally:
            self._log_slow_http(got, response, started)

    async def dispatch_webui_mutation(
        self,
        connection: Any,
        action: str,
        payload: dict[str, Any],
    ) -> Response:
        """Run one explicitly allowlisted mutation for an authenticated WebUI socket."""
        path = self._webui_mutation_path(action, payload)
        if isinstance(path, Response):
            return path

        source_request = getattr(connection, "request", None)
        source_headers = getattr(source_request, "headers", None)
        if source_headers is None:
            headers = Headers()
        else:
            try:
                headers = Headers(source_headers.raw_items())
            except (AttributeError, TypeError):
                try:
                    headers = Headers(source_headers)
                except TypeError:
                    headers = Headers()
        request = WsRequest(path, headers)
        setattr(request, "_nanobot_trusted_proxy_authenticated", True)
        setattr(request, _WEBUI_MUTATION_REQUEST_ATTR, True)
        setattr(request, _WEBUI_MUTATION_PAYLOAD_ATTR, dict(payload))
        response = await self._dispatch_resolved(connection, request, path)
        if isinstance(response, Response):
            return response
        return _http_error(404, "WebUI mutation action not found")

    def _handle_owner_http_session_delete(self, request: WsRequest, key: str) -> Response:
        """Owner-bearer ``/api/sessions/<key>/delete`` over plain HTTP (MIT-1425).

        The one WebUI mutation still reachable without the WebSocket: iOS
        (``ZiggyRESTClient.deleteSession``, POST) and the Ziggy web client
        (``web/src/lib/api.ts`` ``deleteSession``, GET) call this route with the
        owner API bearer and expect ``{"deleted": bool}``. Every other WebUI
        mutation stays WS-only (``_is_webui_mutation_path``).

        Auth is the owner API token itself (``tokens.check_api_token``), never
        the trusted-proxy shortcut in ``check_api_token``: a proxied request
        without an owner token (a room guest whose room token fell through)
        gets 401. Room credentials live in the shared-room store, not in
        ``tokens``, so they are refused the same way. Past that gate the
        request runs the same handler the WS ``session.delete`` mutation
        reaches, so the MIT-1416 active-turn 409 and the automation-consent
        response (``?delete_automations=1`` to confirm) apply unchanged.
        """
        method = getattr(request, "method", "GET")
        if method not in {"GET", "POST"}:
            return _http_error(405, "Method Not Allowed")
        if not self.tokens.check_api_token(request):
            return _http_error(401, "Unauthorized")
        return self._handle_session_delete(request, key)

    def _handle_owner_http_automation_delete(self, request: WsRequest) -> Response:
        """Owner-bearer ``POST /api/webui/automations/delete`` (MIT-2367).

        The app's token comes from ``/auth/token`` (``issue_client_token``), so
        its WebSocket is a "client" socket and the WS ``automation.delete``
        frame answers 403. This route lets that token delete one chat
        reminder over plain HTTP, exactly like
        ``_handle_owner_http_session_delete``: the owner API token itself
        (``tokens.check_api_token``), never the trusted-proxy shortcut, and no
        room credential. The other automation actions stay WebSocket-only.

        Body: ``{"id": "<cron job id>"}``. Narrower than the WS delete action:
        only a cron job with an ``agent_turn`` payload (what the app lists as a
        chat reminder) can be deleted here. Local triggers are never looked up
        (an id that only names one is 404, like any unknown id); a
        ``system_event`` job is 403 "protected"; a ``work_task`` job (its
        schedule is owned by ziggy-work) or any other kind is 403. The kind
        check and ``CronService.remove_job`` run back to back with no await
        between them. Success is ``{"deleted": true, "id": ...}``.
        """
        if not self.tokens.check_api_token(request):
            return _http_error(401, "Unauthorized")
        raw_body = getattr(request, "body", b"") or b""
        if len(raw_body) > _OWNER_HTTP_AUTOMATION_DELETE_MAX_BODY:
            return _http_error(413, "Payload Too Large")
        body: Any = {}
        if raw_body:
            try:
                body = json.loads(raw_body)
            except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
                return _http_error(400, "invalid JSON body")
        if not isinstance(body, dict):
            return _http_error(400, "invalid JSON body")
        job_id = cast(dict[str, Any], body).get("id")
        if (
            not isinstance(job_id, str)
            or not job_id.strip()
            or len(job_id) > _OWNER_HTTP_AUTOMATION_ID_MAX_LEN
        ):
            return _http_error(400, "missing or invalid automation id")
        job_id = job_id.strip()
        if self.cron_service is None:
            return _http_error(404, "automation not found")
        job = self.cron_service.get_job(job_id)
        if job is None:
            return _http_error(404, "automation not found")
        if job.payload.kind == "system_event":
            return _http_error(403, "system automation is protected")
        if job.payload.kind != "agent_turn":
            return _http_error(403, "only chat reminders can be deleted here")
        result = self.cron_service.remove_job(job_id)
        if result == "not_found":
            return _http_error(404, "automation not found")
        if result == "protected":
            return _http_error(403, "system automation is protected")
        return _http_json_response({"deleted": True, "id": job_id})

    async def _handle_owner_http_models(self, request: WsRequest) -> Response:
        """Owner-bearer ``GET /api/webui/models``: the gateway's model list.

        Same gate as ``_handle_owner_http_automation_delete``: the owner API
        token itself (``tokens.check_api_token``), never the trusted-proxy
        shortcut, so a proxied room guest or a room credential gets 401.
        Answers 404 when the active provider is not an inference gateway (the
        app then hides its model picker), and never 5xx because of the
        gateway: an unreachable gateway yields the last good list
        (``source: "cached"``) or an empty one (``source: "unavailable"``).
        ``If-None-Match`` matching the current ETag answers 304 with no body.
        See ``nanobot.webui.models_api`` for the payload.
        """
        if getattr(request, "method", "GET") != "GET":
            return _http_error(405, "Method Not Allowed")
        if not self.tokens.check_api_token(request):
            return _http_error(401, "Unauthorized")
        resolve = self.gateway_models
        client = resolve() if resolve is not None else None
        if client is None:
            return _http_error(404, "API route not found")
        try:
            result = await client.get()
        except Exception as exc:  # the client never raises; belt and braces
            self._log.warning("model list route: {}", type(exc).__name__)
            result = client.snapshot()
        try:
            body, etag = encode_models_payload(models_payload(result))
        except Exception as exc:
            # Never a 5xx because of what the gateway sent.
            self._log.warning("model list route: payload failed: {}", type(exc).__name__)
            body, etag = UNAVAILABLE_BODY, UNAVAILABLE_ETAG
        headers = [("ETag", etag), ("Cache-Control", "no-cache")]
        if _etag_matches(_case_insensitive_header(request.headers, "If-None-Match"), etag):
            return _http_response(b"", status=304, extra_headers=headers)
        return _http_response(
            body,
            content_type="application/json; charset=utf-8",
            extra_headers=headers,
        )

    async def _handle_owner_http_chat_model(self, request: WsRequest) -> Response:
        """Owner-bearer ``GET``/``POST /api/webui/chat-model``: one chat's model.

        Same gate as ``_handle_owner_http_models``: the owner API token
        itself (``tokens.check_api_token``), never the trusted-proxy shortcut,
        so a proxied room guest or a room credential gets 401; that check runs
        before anything else. 404 when the active provider is not an
        inference gateway. The chat id travels in the query (GET) or the body
        (POST), never in the path. A shared-room chat cannot be set (409) and
        always runs on the default. See ``nanobot.webui.chat_model_api``.
        """
        method = getattr(request, "method", "GET")
        if method not in {"GET", "POST"}:
            return _http_error(405, "Method Not Allowed")
        if not self.tokens.check_api_token(request):
            return _http_error(401, "Unauthorized")
        resolve = self.gateway_models
        client = resolve() if resolve is not None else None
        if client is None or self.session_manager is None:
            return _http_error(404, "API route not found")
        try:
            if method == "GET":
                chat_id: object = _query_first(_parse_query(request.path), "chat_id")
                model: object = None
                thinking: object = None
            else:
                raw_body = getattr(request, "body", b"") or b""
                if len(raw_body) > _CHAT_MODEL_MAX_BODY:
                    return _http_error(413, "Payload Too Large")
                try:
                    body: Any = json.loads(raw_body) if raw_body else None
                except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
                    raise ChatModelError(400, "invalid_request", "The body is not valid JSON.")
                chat_id, model, thinking = parse_set_body(body)
            if not is_valid_webui_chat_id(chat_id):
                raise ChatModelError(400, "invalid_request", "chat_id is missing or invalid.")
            key = webui_session_key(chat_id)
            record = self.session_manager.read_session_metadata(key)
            if record is None:
                raise ChatModelError(404, "chat_not_found", "There is no chat with that id.")
            metadata = record.get("metadata")
            metadata = metadata if isinstance(metadata, dict) else {}
            if method == "POST" and _is_room_chat(metadata):
                raise ChatModelError(
                    409,
                    "room_chat",
                    "A shared room always uses the default model.",
                )
            try:
                result = await client.get()
            except Exception as exc:  # the client never raises; belt and braces
                self._log.warning("chat model route: {}", type(exc).__name__)
                result = client.snapshot()
            if method == "POST":
                # The catalog fetch above is the only await. The change is
                # applied to the metadata as stored now, under the session
                # file lock, so a concurrent POST or turn save is merged with
                # it rather than overwritten (and vice versa).
                def merge(current: dict[str, Any]) -> dict[str, Any]:
                    if _is_room_chat(current):
                        raise ChatModelError(
                            409,
                            "room_chat",
                            "A shared room always uses the default model.",
                        )
                    new = apply_choice(
                        chat_model_from_metadata(current), model, thinking, result.models
                    )
                    return {CHAT_MODEL_METADATA_KEY: chat_model_metadata_value(new)}

                merged = self.session_manager.merge_session_metadata(key, merge, fsync=True)
                if merged is None:
                    raise ChatModelError(404, "chat_not_found", "There is no chat with that id.")
                metadata = merged
            choice = chat_model_from_metadata(metadata)
            configured = self.runtime_model_name() if self.runtime_model_name else None
            payload = chat_model_payload(
                chat_id,
                choice,
                result.models,
                configured_model=configured,
                room=_is_room_chat(metadata),
                model_preset=_session_model_preset(metadata),
            )
        except ChatModelError as exc:
            return _http_json_response(exc.body(), status=exc.status)
        return _http_json_response(payload, extra_headers=[("Cache-Control", "no-store")])

    def _handle_owner_http_title_backfill(self, request: WsRequest) -> Response:
        """Owner-bearer start/status for the gateway's title backfill (MIT-2256).

        Same gate as ``_handle_owner_http_models``: the owner API token itself
        (``tokens.check_api_token``), never the trusted-proxy shortcut, so a
        proxied room guest or a room credential gets 401. Answers 404 when no
        title-backfill runner is wired (no runtime resolver).

        ``POST`` with ``{"limit": 200, "dry_run": false}`` starts one
        background task and answers ``202 {"state": "running"}``; a second
        ``POST`` while one runs answers ``409``. ``GET`` answers the current
        or last run as ``{"state": "idle"|"running", "last_outcome":
        "completed"|"failed"|"cancelled"|null, "scanned", "candidates",
        "titled", "rejected", "failed", "skipped"}`` — counters update live
        during a run and survive a failed or cancelled one; counts only, never
        keys, titles or message text.
        """
        if not self.tokens.check_api_token(request):
            return _http_error(401, "Unauthorized")
        runner = self.title_backfill
        if runner is None:
            return _http_error(404, "API route not found")
        method = getattr(request, "method", "GET")
        if method == "GET":
            return _http_json_response(runner.status())
        if method != "POST":
            return _http_error(405, "Method Not Allowed")
        raw_body = getattr(request, "body", b"") or b""
        if len(raw_body) > _OWNER_HTTP_TITLE_BACKFILL_MAX_BODY:
            return _http_error(413, "Payload Too Large")
        body: Any = {}
        if raw_body:
            try:
                body = json.loads(raw_body)
            except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
                return _http_error(400, "invalid JSON body")
        if not isinstance(body, dict):
            return _http_error(400, "invalid JSON body")
        raw_limit = cast(dict[str, Any], body).get("limit", 200)
        if raw_limit is None:
            raw_limit = 200
        if (
            isinstance(raw_limit, bool)
            or not isinstance(raw_limit, int)
            or not 1 <= raw_limit <= 10_000
        ):
            return _http_error(400, "invalid limit")
        raw_dry_run = cast(dict[str, Any], body).get("dry_run", False)
        if raw_dry_run is None:
            raw_dry_run = False
        if not isinstance(raw_dry_run, bool):
            return _http_error(400, "invalid dry_run")
        if not runner.start(limit=raw_limit, dry_run=raw_dry_run):
            return _http_error(409, "title backfill already running")
        return _http_json_response({"state": "running"}, status=202)

    def _is_webui_mutation_path(self, path: str) -> bool:
        if self.settings_routes.is_mutation_path(path):
            return True
        if re.match(r"^/api/sessions/[^/]+/delete$", path):
            return True
        if re.match(r"^/api/webui/automations/(enable|disable|delete|run|update)$", path):
            return True
        if path in {"/api/webui/recovery/continue", "/api/webui/recovery/dismiss"}:
            return True
        return path in {
            "/api/webui/skills/install",
            "/api/webui/skills/update",
            "/api/webui/skills/delete",
            "/api/webui/sidebar-state/update",
            "/api/workspaces/pick-folder",
        }

    @staticmethod
    def _webui_mutation_path(
        action: str,
        payload: dict[str, Any],
    ) -> str | Response:
        path = _WEBUI_MUTATION_PATHS.get(action)
        if path is not None:
            return path
        if action == "session.delete":
            key = payload.get("key")
            if not isinstance(key, str) or not key.strip():
                return _http_error(400, "missing session key")
            return f"/api/sessions/{quote(key, safe='')}/delete"
        connect_action = _WEBUI_CHANNEL_CONNECT_ACTIONS.get(action)
        if connect_action is not None:
            channel = payload.get("channel")
            if not isinstance(channel, str) or re.fullmatch(
                r"[A-Za-z0-9_-]{1,64}",
                channel,
            ) is None:
                return _http_error(400, "invalid channel name")
            return f"/api/settings/channels/{channel}/connect/{connect_action}"
        return _http_error(404, "unknown WebUI mutation action")

    async def _dispatch_resolved(
        self,
        connection: Any,
        request: WsRequest,
        got: str,
    ) -> Any | None:
        # Token issue endpoint
        if self.config.token_issue_path:
            issue_expected = _normalize_config_path(self.config.token_issue_path)
            if got == issue_expected:
                return self._handle_token_issue(connection, request)

        # Bootstrap
        if got == "/webui/bootstrap":
            return self._handle_bootstrap(connection, request)
        if got == "/webui/terminal":
            return self._handle_bootstrap(connection, request, terminal_probe=True)

        # Shared-room routes (Ziggy-local, MIT-1010). Dispatched before the
        # WebUI session routes so the room-scoped reads (``/messages`` guest
        # read, ``/files/<id>`` guest download) are served on the room
        # credential rather than the owner routes (MIT-1407, MIT-1623).
        if self.shared_rooms is not None:
            response = await self.shared_rooms.dispatch(request, got)
            if response is not None:
                return response

        # Work routes (Ziggy-local, MIT-1010).
        if self.work is not None:
            response = await self.work.dispatch(request, got)
            if response is not None:
                return response

        # Settings routes (delegated)
        response = await self.settings_routes.dispatch(connection, request, got)
        if response is not None:
            return response

        # Recovery routes
        response = await self._dispatch_recovery_route(request, got)
        if response is not None:
            return response

        # Session routes
        response = await self._dispatch_session_routes(request, got)
        if response is not None:
            return response

        # Media routes
        response = self._dispatch_media_routes(request, got)
        if response is not None:
            return response

        # Automation routes
        response = await self._dispatch_automation_routes(request, got)
        if response is not None:
            return response

        # Misc routes
        response = await self._dispatch_misc_routes(connection, request, got)
        if response is not None:
            return response

        # API 404 (never serve SPA for /api/ routes)
        if got.startswith("/api/"):
            return _http_error(404, "API route not found")

        # Static SPA serving
        if self.static_dist_path is not None:
            response = self._serve_static(
                got,
                accept_encoding=_combined_list_header(request.headers, "Accept-Encoding"),
            )
            if response is not None:
                return response

        return connection.respond(404, "Not Found")

    def _log_slow_http(self, path: str, response: Any | None, started: float) -> None:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        if elapsed_ms < _SLOW_WEBUI_HTTP_LOG_MS:
            return
        if not (path.startswith("/api/") or path == "/webui/bootstrap"):
            return
        if path.endswith("/webui-thread"):
            return
        status = getattr(response, "status_code", None)
        self._log.warning(
            "slow webui http route path={} status={} duration_ms={}",
            path,
            status if status is not None else "none",
            elapsed_ms,
        )

    # -- Token issue --------------------------------------------------------

    def _handle_token_issue(self, connection: Any, request: Any) -> Any:
        secret = self.config.token_issue_secret.strip() or self.config.token.strip()
        if secret:
            if not _issue_route_secret_matches(request.headers, secret):
                return connection.respond(401, "Unauthorized")
        else:
            self._log.warning(
                "token_issue_path is set but token_issue_secret is empty; "
                "any client can obtain connection tokens — set token_issue_secret for production."
            )
        if not self.tokens.can_issue(include_api_token=True):
            self._log.error(
                "too many outstanding tokens (issued={}, api={}), rejecting issuance",
                len(self.tokens.issued_tokens),
                len(self.tokens.api_tokens),
            )
            return _http_json_response(
                {"error": "too many outstanding tokens"},
                status=429,
                extra_headers=_NO_STORE_HEADERS,
            )
        # One value, both pools: the WebSocket handshake consumes its copy and
        # REST callers (ziggy-work's reconciler on /api/work) reuse the same
        # token as a Bearer until the shared TTL expires.
        token_value = self.tokens.issue_client_token(self.config.token_ttl_s)
        return _http_json_response(
            token_response_payload(
                token_value,
                self.config.token_ttl_s,
            ),
            extra_headers=_NO_STORE_HEADERS,
        )

    # -- Bootstrap ----------------------------------------------------------

    def _handle_bootstrap(
        self, connection: Any, request: Any, *, terminal_probe: bool = False,
    ) -> Response:
        secret = self.config.token_issue_secret.strip() or self.config.token.strip()
        is_local_browser = _is_local_browser_request(connection, request.headers)
        is_proxy_authenticated = _is_trusted_proxy_authenticated_request(
            connection,
            request.headers,
            self.config,
        )
        if not is_proxy_authenticated:
            if secret:
                if not _issue_route_secret_matches(request.headers, secret):
                    return _http_error(401, "Unauthorized")
            elif not is_local_browser:
                return _http_error(403, "bootstrap is localhost-only")

        terminal = {"protocolVersion": 1, "gatewayId": self.tokens.instance_id}
        if terminal_probe:
            # Capability probing does not allocate credentials or acquire client leases.
            return _http_json_response(terminal, extra_headers=_NO_STORE_HEADERS)

        if is_proxy_authenticated:
            payload = {
                "ws_path": _normalize_config_path(self.config.path),
                "ws_url": self._bootstrap_ws_url(request),
                "limits": self.ingress.bootstrap_limits(
                    max_frame_bytes=self.config.max_message_bytes,
                ),
                "model_name": _resolve_bootstrap_model_name(
                    self.runtime_model_name,
                    self.settings.config.path,
                ),
                "runtime_surface": self._runtime_surface,
                "runtime_capabilities": self._capabilities,
            }
            return _http_json_response(payload, extra_headers=_NO_STORE_HEADERS)

        api_token_allowed = bool(secret) or is_local_browser
        if not self.tokens.can_issue(include_api_token=api_token_allowed):
            return _http_response(
                json.dumps({"error": "too many outstanding tokens"}).encode("utf-8"),
                status=429,
                content_type="application/json; charset=utf-8",
                extra_headers=_NO_STORE_HEADERS,
            )
        token = self.tokens.issue_token(self.config.token_ttl_s, audience="webui")
        api_token = (
            self.tokens.issue_api_token(self.config.token_ttl_s)
            if api_token_allowed
            else None
        )

        ws_url = self._bootstrap_ws_url(request)
        expected_path = _normalize_config_path(self.config.path)
        payload = {
            "token": token,
            "terminal": terminal,
            "ws_path": expected_path,
            "ws_url": ws_url,
            "expires_in": self.config.token_ttl_s,
            "limits": self.ingress.bootstrap_limits(
                max_frame_bytes=self.config.max_message_bytes,
            ),
            "model_name": _resolve_bootstrap_model_name(
                self.runtime_model_name,
                self.settings.config.path,
            ),
            "runtime_surface": self._runtime_surface,
            "runtime_capabilities": self._capabilities,
        }
        if api_token is not None:
            payload["api_token"] = api_token
        return _http_json_response(payload, extra_headers=_NO_STORE_HEADERS)

    def _bootstrap_ws_url(self, request: Any) -> str:
        headers = getattr(request, "headers", {}) or {}
        if self.config.public_ws_url:
            return self.config.public_ws_url
        host = _safe_host_header(_case_insensitive_header(headers, "Host"))
        if not host:
            host = _host_for_url(self.config.host, self.config.port)
        proto = _case_insensitive_header(headers, "X-Forwarded-Proto")
        proto = proto.split(",", 1)[0].strip().lower()
        secure = proto in {"https", "wss"} or bool(self.config.ssl_certfile.strip())
        scheme = "wss" if secure else "ws"
        expected_path = _normalize_config_path(self.config.path)
        return f"{scheme}://{host}{expected_path}"

    def _mcp_oauth_redirect_uri(self, request: WsRequest) -> str:
        """Derive the browser callback from the same public origin as WebSocket bootstrap."""
        from nanobot.agent.tools.mcp_oauth import MCP_OAUTH_CALLBACK_PATH

        public_ws_url = urlsplit(self._bootstrap_ws_url(request))
        scheme = "https" if public_ws_url.scheme == "wss" else "http"
        return urlunsplit((scheme, public_ws_url.netloc, MCP_OAUTH_CALLBACK_PATH, "", ""))

    # -- Session routes -----------------------------------------------------

    async def _dispatch_session_routes(self, request: WsRequest, got: str) -> Response | None:
        m = re.match(r"^/api/sessions/([^/]+)/webui-thread/trace-detail$", got)
        if m:
            return await asyncio.to_thread(
                self._handle_webui_trace_detail_get,
                request,
                m.group(1),
            )

        m = re.match(r"^/api/sessions/([^/]+)/webui-thread$", got)
        if m:
            return await self._handle_webui_thread_get_async(request, m.group(1))

        m = re.match(r"^/api/sessions/([^/]+)/context$", got)
        if m:
            return await self._handle_session_context_get(request, m.group(1))

        m = re.match(r"^/api/sessions/([^/]+)/file-preview$", got)
        if m:
            return self._handle_file_preview(request, m.group(1))

        m = re.match(r"^/api/sessions/([^/]+)/files/([^/]+)$", got)
        if m:
            # Publication URLs are exact capabilities scoped by session grants;
            # no query/fragment-shaped override surface is accepted.
            if "?" in request.path or "#" in request.path:
                return _http_error(404, "Not Found")
            return await self._handle_published_file(request, m.group(1), m.group(2))

        m = re.match(r"^/api/sessions/([^/]+)/automations$", got)
        if m:
            return self._handle_session_automations(request, m.group(1))

        m = re.match(r"^/api/sessions/([^/]+)/delete$", got)
        if m:
            return self._handle_session_delete(request, m.group(1))

        m = re.match(r"^/api/sessions/([^/]+)/title$", got)
        if m:
            if getattr(request, "method", "GET") != "POST":
                return _http_error(405, "Method Not Allowed")
            return self._handle_session_title(request, m.group(1))

        return None

    async def _dispatch_recovery_route(
        self,
        request: WsRequest,
        path: str,
    ) -> Response | None:
        match = re.fullmatch(r"/api/webui/recovery/(continue|dismiss)", path)
        if match is None:
            return None
        if not getattr(request, _WEBUI_MUTATION_REQUEST_ATTR, False):
            return _http_error(405, "WebUI recovery actions require an authenticated WebSocket")
        if self.recovery_action is None:
            return _http_error(503, "WebUI recovery is unavailable")
        payload = _mutation_payload(request)
        if payload is None:
            return _http_error(400, "invalid recovery payload")
        try:
            result = await self.recovery_action(match.group(1), payload)
        except RecoveryActionError as exc:
            return _http_error(exc.status, str(exc))
        return _http_json_response(result)

    async def _handle_session_context_get(self, request: WsRequest, key: str) -> Response:
        if not self.check_api_token(request):
            return _http_error(401, "Unauthorized")
        decoded_key = _decode_api_key(key)
        if decoded_key is None:
            return _http_error(400, "invalid session key")
        if not _is_websocket_channel_session_key(decoded_key):
            return _http_error(404, "session not found")
        if self.session_manager is None:
            return _http_error(503, "session manager unavailable")
        session = await asyncio.to_thread(
            self.session_manager.read_session_snapshot,
            decoded_key,
        )
        if session is None:
            return _http_error(404, "session not found")
        return _http_json_response(session_context_payload(session))

    async def _handle_sessions_list(self, request: WsRequest) -> Response:
        if not self.check_api_token(request):
            return _http_error(401, "Unauthorized")
        if self.session_manager is None:
            return _http_error(503, "session manager unavailable")
        payload = await asyncio.to_thread(self._sessions_list_payload)
        return _http_json_response(
            payload,
            accept_encoding=_combined_list_header(request.headers, "Accept-Encoding"),
        )

    def _sessions_list_payload(self) -> dict[str, Any]:
        assert self.session_manager is not None
        from nanobot.session.webui_turns import websocket_turn_wall_started_at

        sessions = list_webui_sessions(self.session_manager)
        handles = SessionHandleResolver(self.session_manager).list_all_by_key()
        cleaned: list[dict[str, Any]] = []
        default_scope: WorkspaceScope | None = None
        for s in sessions:
            key = s.get("key")
            if not (isinstance(key, str) and is_webui_session_key(key)):
                continue
            row = {
                k: v
                for k, v in s.items()
                if k != "path" and k not in WEBUI_SESSION_INDEX_INTERNAL_FIELDS
            }
            # Keep the additive recovery field absent for ordinary sessions so
            # older clients and compact list responses stay unchanged.
            if row.get("recovery_state") is None:
                row.pop("recovery_state", None)
            # MIT-2368: present only while a plain reply would answer a
            # parked ask_user question right now.
            raw_pending = s.get(ASK_PENDING_INDEX_FIELD)
            pending_ask = pending_ask_summary(
                cast(dict[str, Any], raw_pending) if isinstance(raw_pending, dict) else None,
                session_key=key,
            )
            if pending_ask is not None:
                row["pending_ask"] = pending_ask
            chat_id = key.split(":", 1)[1]
            started_at = websocket_turn_wall_started_at(chat_id)
            if started_at is not None:
                row["run_started_at"] = started_at
            if default_scope is None:
                default_scope = self.workspaces.default_scope()
            scope_present, raw_scope = indexed_workspace_scope(s)
            scope = self.workspaces.scope_for_indexed_metadata(
                raw_scope,
                scope_present=scope_present,
                default_scope=default_scope,
            )
            row["workspace_scope"] = scope.payload()
            handle = handles.get(key)
            if handle is not None:
                row["handle"] = handle.public_payload()
            cleaned.append(row)
        return {"sessions": cleaned}

    async def _handle_conversation_search(self, request: WsRequest) -> Response:
        """``GET /api/search/conversations?q=<text>&limit=<n>`` -- owner only.

        Parity with the 0.2.x production route (``feat/shared-rooms``
        ``_handle_conversation_search`` + ``SessionManager.search_sessions``).
        Only a live owner API token from the gateway token store is accepted
        (``GatewayTokens.check_api_token`` is bearer/``?token=`` only); a
        shared-room ``nbrt_`` credential is a different audience and gets 401,
        so a room guest can never read the owner's history through search.
        Rows come from :func:`_search_conversation_rows`, a line-for-line port
        of production's algorithm, so the iOS ``ConversationSearchResult``
        decoder sees byte-identical rows for the same session data.
        """
        if not self.tokens.check_api_token(request):
            return _http_error(401, "Unauthorized")
        if self.session_manager is None:
            return _http_error(503, "session manager unavailable")
        query = _parse_query(request.path)
        search_query = " ".join((_query_first(query, "q") or "").split())
        if len(search_query) < 2 or len(search_query) > 256:
            return _http_error(400, "q must contain between 2 and 256 characters")
        try:
            limit = int(_query_first(query, "limit") or 20)
        except ValueError:
            return _http_error(400, "limit must be an integer")
        if limit < 1 or limit > 50:
            return _http_error(400, "limit must be between 1 and 50")
        results = await asyncio.to_thread(
            _search_conversation_rows,
            self.session_manager,
            search_query,
            limit=limit,
        )
        return _http_json_response({"results": results})

    async def _handle_activity_audit(self, request: WsRequest) -> Response:
        """``GET /api/activity/audit?limit=N&before=<cursor>`` -- owner-only tester feed (MIT-1450).

        The workspace's own ``audit.jsonl`` -- the :class:`AuditLogger` the
        agent loop attaches at its workspace root (MIT-1401) -- rendered as a
        readable activity feed, the way Go.AI shows testers every action
        including refusals. Newest entries first; ``before`` is an opaque
        cursor (the position of the oldest entry already returned) into the
        parsed log. Because the log is append-only, positions of existing
        entries never shift, so pages stay stable while new rows land.

        Each entry carries ``ts``, ``kind`` (``tool`` / ``llm``), ``tool``,
        ``outcome`` (``ok`` / ``error`` / ``refused`` / ``approval_expired``)
        and a short human summary. Raw arguments and results never leave the
        process: the argument map and error text are flattened, passed through
        the shared ``redact_if_sensitive`` screen and truncated before
        rendering. Unparsable lines are skipped; ``limit`` is capped at 200.

        Auth is the owner API token itself (``tokens.check_api_token``), never
        the trusted-proxy shortcut in ``check_api_token``: a proxied request
        with no owner token (a room guest whose room credential fell through)
        gets 401. Room credentials (``nbrt_``, a distinct audience in the
        shared-room store) are refused the same way -- a guest must never read
        the owner's audit trail through this route.
        """
        if not self.tokens.check_api_token(request):
            return _http_error(401, "Unauthorized")
        query = _parse_query(request.path)
        limit = _AUDIT_ACTIVITY_DEFAULT_LIMIT
        raw_limit = _query_first(query, "limit")
        if raw_limit not in (None, ""):
            try:
                limit = int(raw_limit)
            except ValueError:
                return _http_error(400, "limit must be an integer")
            if limit < 1:
                return _http_error(400, "limit must be >= 1")
            limit = min(limit, _AUDIT_ACTIVITY_MAX_LIMIT)
        before: int | None = None
        raw_before = _query_first(query, "before")
        if raw_before not in (None, ""):
            try:
                before = int(raw_before)
            except ValueError:
                return _http_error(400, "before must be an integer")
            if before < 0:
                return _http_error(400, "before must be >= 0")
        # ``skills_workspace_path`` is the runtime's workspace root as handed
        # to build_gateway_services (manager.py passes config.workspace_path,
        # the same value AgentLoop uses for its AuditLogger), so this is the
        # *own* workspace's log -- never another tenant's.
        log_path = self.skills_workspace_path / _AUDIT_LOG_FILENAME
        entries = await asyncio.to_thread(_read_workspace_audit_entries, log_path)
        upper = len(entries) if before is None else min(before, len(entries))
        lower = max(0, upper - limit)
        page = [_audit_activity_entry(entry) for entry in reversed(entries[lower:upper])]
        return _http_json_response(
            {
                "entries": page,
                "next_cursor": str(lower) if lower > 0 else None,
                "has_more": lower > 0,
            },
            extra_headers=_NO_STORE_HEADERS,
        )

    async def _handle_memory_items(self, request: WsRequest) -> Response:
        """``GET /api/memory/items`` -- owner-only "what Ziggy knows about you" (MIT-1880).

        The workspace's own ``USER.md`` and ``memory/MEMORY.md``, rendered as
        section-grouped items with the stable ``provenance_key`` id
        ``memory_explain`` already uses, each fact optionally annotated with
        its ``provenance.jsonl`` source (design section 6). The route takes no
        parameters: each tester's runtime is its own container and the store
        is always this runtime's own workspace, so there is nothing to select
        and no path for a caller-supplied one.

        Auth is the owner API token itself (``tokens.check_api_token``), never
        the trusted-proxy shortcut in ``check_api_token``: a proxied request
        with no owner token gets 401 (repo rule for owner routes). Room
        credentials (``nbrt_``, a distinct audience) are refused the same way
        -- what Ziggy remembers about the owner is not a room guest's reading
        matter. Same posture as ``/api/activity/audit`` (MIT-1450).
        """
        if not self.tokens.check_api_token(request):
            return _http_error(401, "Unauthorized")
        from nanobot.agent.memory import MemoryStore
        from nanobot.webui.memory_api import list_items, make_session_title_reader

        store = MemoryStore(self.skills_workspace_path)
        payload = await asyncio.to_thread(
            list_items, store, title_for=make_session_title_reader(self.session_manager)
        )
        return _http_json_response(payload, extra_headers=_NO_STORE_HEADERS)

    async def _handle_webui_thread_get_async(self, request: WsRequest, key: str) -> Response:
        diagnostics = _WebUIThreadDiagnostics()
        loop = asyncio.get_running_loop()
        expected_sample_at = loop.time() + 0.05
        max_lag_s = 0.0
        active = True
        timer: asyncio.TimerHandle

        def sample_event_loop_lag() -> None:
            nonlocal expected_sample_at, max_lag_s, timer
            now = loop.time()
            max_lag_s = max(max_lag_s, now - expected_sample_at)
            expected_sample_at = now + 0.05
            if active:
                timer = loop.call_later(0.05, sample_event_loop_lag)

        timer = loop.call_later(0.05, sample_event_loop_lag)
        started = time.perf_counter()
        try:
            response = await asyncio.to_thread(
                self._handle_webui_thread_get,
                request,
                key,
                diagnostics=diagnostics,
            )
        finally:
            active = False
            timer.cancel()
        diagnostics.total_ms = (time.perf_counter() - started) * 1000
        diagnostics.event_loop_lag_ms = max_lag_s * 1000
        self._log_webui_thread_diagnostics(response, diagnostics)
        return response

    def _log_webui_thread_diagnostics(
        self,
        response: Response,
        diagnostics: _WebUIThreadDiagnostics,
    ) -> None:
        stats = diagnostics.transcript
        if not (
            diagnostics.total_ms >= _SLOW_WEBUI_HTTP_LOG_MS
            or stats.manifest_rebuilt
            or stats.capped_by_bytes
            or stats.capped_by_records
        ):
            return
        self._log.warning(
            "webui thread replay session_hash={} status={} limit={} source_bytes={} "
            "parsed_records={} selected_bytes={} selected_records={} compacted_deltas={} "
            "manifest_rebuilt={} manifest_rebuild_ms={} capped_bytes={} capped_records={} "
            "truncated_turn={} replay_ms={} build_ms={} json_ms={} gzip_ms={} gzip={} "
            "response_bytes={} event_loop_lag_ms={} total_ms={}",
            diagnostics.session_hash or "unknown",
            response.status_code,
            stats.effective_limit,
            stats.source_bytes,
            stats.parsed_records,
            stats.selected_bytes,
            stats.selected_records,
            stats.compacted_delta_records,
            stats.manifest_rebuilt,
            stats.manifest_rebuild_ms,
            stats.capped_by_bytes,
            stats.capped_by_records,
            stats.truncated_oversized_turn,
            stats.replay_ms,
            round(diagnostics.build_ms, 1),
            round(diagnostics.response.json_encode_ms, 1),
            round(diagnostics.response.gzip_ms, 1),
            diagnostics.response.gzip_enabled,
            diagnostics.response.response_bytes,
            round(diagnostics.event_loop_lag_ms, 1),
            round(diagnostics.total_ms, 1),
        )

    def _handle_webui_thread_get(
        self,
        request: WsRequest,
        key: str,
        *,
        diagnostics: _WebUIThreadDiagnostics | None = None,
    ) -> Response:
        if not self.check_api_token(request):
            return _http_error(401, "Unauthorized")
        decoded_key = _decode_api_key(key)
        if decoded_key is None:
            return _http_error(400, "invalid session key")
        if not _is_websocket_channel_session_key(decoded_key):
            return _http_error(404, "session not found")
        if diagnostics is not None:
            diagnostics.session_hash = hashlib.sha256(decoded_key.encode("utf-8")).hexdigest()[:12]
        scope = self.workspaces.scope_for_session_key(decoded_key)

        def load_session_messages() -> list[dict[str, Any]] | None:
            if self.session_manager is None:
                return None
            session_data = self.session_manager.read_session_file(decoded_key)
            raw_messages = session_data.get("messages") if isinstance(session_data, dict) else None
            if not isinstance(raw_messages, list):
                return None
            raw_session_messages = cast(list[Any], raw_messages)
            return [
                cast(dict[str, Any], raw_message)
                for raw_message in raw_session_messages
                if isinstance(raw_message, dict)
            ]

        query = _parse_query(request.path)
        raw_limit = _query_first(query, "limit")
        limit: int | None = None
        if raw_limit is not None and raw_limit.strip():
            try:
                limit = int(raw_limit)
            except ValueError:
                return _http_error(400, "invalid limit")
        direction = _query_first(query, "direction")
        if direction is not None and direction not in {"latest"}:
            return _http_error(400, "invalid direction")
        before = _query_first(query, "before")
        projection = _query_first(query, "projection")
        if projection is not None and projection not in {"events"}:
            return _http_error(400, "invalid projection")
        from nanobot.session.webui_turns import (
            websocket_turn_id,
            websocket_turn_transcript_persistence_failed,
            websocket_turn_wall_started_at,
        )

        chat_id = decoded_key.split(":", 1)[1]
        active_turn_started_at = websocket_turn_wall_started_at(chat_id)
        active_turn_id = websocket_turn_id(chat_id)
        active_turn_transcript_persistence_failed = (
            websocket_turn_transcript_persistence_failed(chat_id)
        )
        session_metadata = (
            self.session_manager.read_session_metadata(decoded_key)
            if self.session_manager is not None
            else None
        )
        # MIT-2368: which ask_user call a plain reply answers now. It depends
        # on the clock (expiry), so it is part of the ETag variant: a 304 must
        # never keep serving "waiting" past ``expires_at``.
        thread_ask_state = self._thread_ask_state(decoded_key, session_metadata)
        revision_variant = {
            "ask_state": _ask_state_variant(thread_ask_state),
            "active_turn_id": active_turn_id,
            "active_turn_started_at": active_turn_started_at,
            "active_turn_transcript_persistence_failed": (
                active_turn_transcript_persistence_failed
            ),
            "before": before,
            "direction": direction,
            "gateway_instance": self.tokens.instance_id,
            "limit": limit,
            "projection": projection,
            "session_updated_at": (
                session_metadata.get("updated_at") if session_metadata is not None else None
            ),
            "workspace_scope": scope.payload(),
        }
        initial_revision = webui_transcript_revision(decoded_key, variant=revision_variant)
        etag = _quoted_etag(initial_revision) if initial_revision is not None else None
        if etag is not None and _etag_matches(
            _case_insensitive_header(request.headers, "If-None-Match"),
            etag,
        ):
            return _http_response(
                b"",
                status=304,
                extra_headers=[*_NO_STORE_HEADERS, ("ETag", etag)],
            )
        build_started = time.perf_counter()
        data = build_webui_thread_response(
            decoded_key,
            augment_user_media=self.media.augment_transcript_media,
            augment_assistant_media=self.media.augment_transcript_media,
            augment_assistant_text=lambda text: self.media.rewrite_local_markdown_images(
                text,
                workspace_path=scope.project_path,
            ),
            session_messages_loader=load_session_messages,
            active_turn_started_at=active_turn_started_at,
            active_turn_id=active_turn_id,
            active_turn_transcript_persistence_failed=(
                active_turn_transcript_persistence_failed
            ),
            limit=limit,
            direction=direction,
            before=before,
            projection=projection or "messages",
            stats=diagnostics.transcript if diagnostics is not None else None,
        )
        if diagnostics is not None:
            diagnostics.build_ms = (time.perf_counter() - build_started) * 1000
        if data is None:
            return _http_error(404, "webui thread not found")
        data["workspace_scope"] = scope.payload()
        if thread_ask_state is not None:
            data["ask_state"] = thread_ask_state
        latest_session_metadata = (
            self.session_manager.read_session_metadata(decoded_key)
            if self.session_manager is not None
            else None
        )
        # Recover the Activity rows that never reached the transcript journal:
        # a turn that died mid-tool-call, a rotated journal, or a session from
        # before journalling. While a live turn owns the session a record left
        # ``running`` really is running; without one it is an interrupted one.
        # Records the replay already rendered are skipped by call id, so a
        # journaled turn never shows its activity twice.
        # MIT-1486: the same recovery applies to upstream's opt-in
        # ``?projection=events`` response, which carries ``events`` instead
        # of ``messages`` (or ``messages`` when it falls back for huge traces).
        thread_rows: dict[str, list[Any]] = {
            field: cast(list[Any], rows)
            for field in ("messages", "events")
            if isinstance(rows := data.get(field), list)
        }
        if thread_rows:
            raw_persisted: dict[str, Any] = latest_session_metadata or {}
            # ``read_session_metadata`` returns a wrapper; the activity records
            # live in the inner session-metadata payload.
            raw_inner = raw_persisted.get("metadata")
            if isinstance(raw_inner, dict):
                persisted: dict[str, Any] = cast(dict[str, Any], raw_inner)
            else:
                persisted = raw_persisted
            activity_payload: dict[str, Any] = {
                "key": decoded_key,
                "metadata": dict(persisted),
                **thread_rows,
            }
            project_activity_history(
                activity_payload,
                active=(
                    active_turn_id is not None
                    or active_turn_started_at is not None
                ),
                # Older ``before=`` pages recover only the crashed-tail records
                # their own time range covers; activity_history bails before the
                # journal read for the rest (MIT-1060).
                is_latest_page=before is None,
            )
            for field in thread_rows:
                data[field] = activity_payload[field]
        revision_variant["session_updated_at"] = (
            latest_session_metadata.get("updated_at")
            if latest_session_metadata is not None
            else None
        )
        final_revision = webui_transcript_revision(decoded_key, variant=revision_variant)
        response_headers = list(_NO_STORE_HEADERS)
        if final_revision is not None and final_revision == initial_revision:
            data["revision"] = final_revision
            response_headers.append(("ETag", _quoted_etag(final_revision)))
        return _http_json_response(
            data,
            accept_encoding=_combined_list_header(request.headers, "Accept-Encoding"),
            extra_headers=response_headers,
            metrics=diagnostics.response if diagnostics is not None else None,
        )

    def _thread_ask_state(
        self,
        session_key: str,
        session_metadata: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """MIT-2368: the ``ask_state`` served with an owner history read."""
        if self.session_manager is None:
            return None
        manager = self.session_manager
        if session_metadata is None:
            return None
        cached = manager.get_cached(session_key)
        ledger = ask_ledger_for_read(
            manager.current_ask_ledger(session_key, session_metadata),
            lambda: cached if cached is not None else manager.read_session_snapshot(session_key),
        )
        return ask_state(ledger, session_key=session_key)

    def _handle_webui_trace_detail_get(self, request: WsRequest, key: str) -> Response:
        if not self.check_api_token(request):
            return _http_error(401, "Unauthorized")
        decoded_key = _decode_api_key(key)
        if decoded_key is None:
            return _http_error(400, "invalid session key")
        if not _is_websocket_channel_session_key(decoded_key):
            return _http_error(404, "session not found")
        detail_ref = _query_first(_parse_query(request.path), "ref")
        if not detail_ref:
            return _http_error(400, "missing trace detail ref")
        data = build_webui_trace_detail_response(decoded_key, detail_ref)
        if data is None:
            return _http_error(404, "trace detail not found")
        return _http_json_response(
            data,
            accept_encoding=_combined_list_header(request.headers, "Accept-Encoding"),
            extra_headers=_NO_STORE_HEADERS,
        )

    async def _handle_published_file(
        self,
        request: WsRequest,
        raw_key: str,
        raw_file_id: str,
    ) -> Response:
        """Serve one granted private publication, or reveal nothing (404).

        Ported from the 0.2.x lineage (MIT-1030). API transport tokens are
        owner credentials. Deliberately use the same response for malformed
        ids, absent grants, wrong sessions, and unauthenticated probes.
        """

        def missing() -> Response:
            return _http_error(404, "Not Found")

        if self.session_manager is None:
            return _http_error(503, "session manager unavailable")
        key = _decode_api_key(raw_key)
        # The tool emits one canonical URI: a percent-encoded session key and
        # an already-lowercase hexadecimal id. Reject alternate spellings
        # rather than silently treating encoding as another route parameter.
        file_id = raw_file_id if _PUBLISHED_FILE_ID_RE.fullmatch(raw_file_id) else None
        if key is None or quote(key, safe="") != raw_key or file_id is None:
            return missing()
        canonical_path = f"/api/sessions/{raw_key}/files/{raw_file_id}"
        # ``_parse_request_path`` normalizes a trailing slash and query
        # parsing drops blank parameters. The original request must be the
        # canonical path too, so that normalization never broadens a grant.
        request_target = getattr(request, "raw_path", None) or request.path
        if request_target != canonical_path:
            return missing()
        if not self.check_api_token(request):
            return missing()
        published = await asyncio.to_thread(
            self.session_manager.read_published_file,
            key,
            file_id,
        )
        if published is None:
            return missing()
        filename, payload = published
        # RFC 6266-compatible fallback and UTF-8 filename. Never reflect
        # control bytes into a response header, even if a host filesystem
        # permits them in a filename.
        clean_name = "".join(ch for ch in filename if ord(ch) >= 32 and ch != "\x7f")
        ascii_name = "".join(
            ch if ord(ch) < 127 and ch not in {'"', '\\'} else "_" for ch in clean_name
        )
        if not ascii_name or not ascii_name.endswith(".md"):
            ascii_name = "download.md"
        utf8_name = quote(clean_name or "download.md", safe="")
        return _http_response(
            payload,
            content_type="text/markdown; charset=utf-8",
            extra_headers=[
                ("Cache-Control", "private, no-store"),
                ("X-Content-Type-Options", "nosniff"),
                (
                    "Content-Disposition",
                    f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{utf8_name}",
                ),
            ],
        )

    def _handle_file_preview(self, request: WsRequest, key: str) -> Response:
        if not self.check_api_token(request):
            return _http_error(401, "Unauthorized")
        decoded_key = _decode_api_key(key)
        if decoded_key is None:
            return _http_error(400, "invalid session key")
        if not _is_websocket_channel_session_key(decoded_key):
            return _http_error(404, "session not found")
        query = _parse_query(request.path)
        path = _query_first(query, "path")
        is_probe = _query_first(query, "probe") == "1"
        try:
            scope = self.workspaces.scope_for_session_key(decoded_key)
            if is_probe:
                payload = file_preview_availability_payload(path, scope=scope)
            else:
                payload = file_preview_payload(path, scope=scope)
        except WebUIFilePreviewError as e:
            if is_probe and e.status in {400, 403, 404, 415}:
                return _http_json_response({"available": False})
            return _http_error(e.status, e.message)
        return _http_json_response(payload)

    def _handle_session_automations(self, request: WsRequest, key: str) -> Response:
        if not self.check_api_token(request):
            return _http_error(401, "Unauthorized")
        decoded_key = _decode_api_key(key)
        if decoded_key is None:
            return _http_error(400, "invalid session key")
        if not _is_websocket_channel_session_key(decoded_key):
            return _http_error(404, "session not found")
        pending_job_ids = self._pending_automation_ids_for_session(decoded_key)
        return _http_json_response(
            session_automations_payload(
                self.cron_service,
                decoded_key,
                local_trigger_store=self.local_trigger_store,
                pending_job_ids=pending_job_ids,
            )
        )

    def _handle_session_delete(self, request: WsRequest, key: str) -> Response:
        if not self.check_api_token(request):
            return _http_error(401, "Unauthorized")
        if self.session_manager is None:
            return _http_error(503, "session manager unavailable")
        decoded_key = _decode_api_key(key)
        if decoded_key is None:
            return _http_error(400, "invalid session key")
        if not _is_websocket_channel_session_key(decoded_key):
            return _http_error(404, "session not found")
        # Ziggy-local (MIT-1416): 0.2.x parity -- production refuses the delete
        # while a turn is still running in the conversation (feat/shared-rooms
        # 5cdea416). The gateway's WebUI turn registry is this branch's single
        # source of "turn in progress" for a key (same signal the sessions list
        # reports as ``run_started_at`` and ``/webui-thread`` as
        # ``active_turn_*``); deleting
        # underneath a running turn orphans the transcript rows it keeps
        # writing.
        from nanobot.session.webui_turns import websocket_turn_wall_started_at

        chat_id = webui_chat_id(decoded_key)
        if chat_id is not None and websocket_turn_wall_started_at(chat_id) is not None:
            return _http_error(409, "conversation is active")
        query = _request_query(request)
        delete_automations = (_query_first(query, "delete_automations") or "").lower()
        automation_jobs = session_automation_jobs(
            self.cron_service,
            decoded_key,
            local_trigger_store=self.local_trigger_store,
        )
        if automation_jobs and delete_automations not in {"1", "true", "yes"}:
            return _http_json_response(
                {
                    "deleted": False,
                    "blocked_by_automations": True,
                    "automations": serialize_automation_jobs(automation_jobs),
                }
            )
        if automation_jobs:
            for job in automation_jobs:
                if isinstance(job, LocalTrigger):
                    if self.local_trigger_store is not None:
                        self.local_trigger_store.delete(job.id)
                elif self.cron_service is not None:
                    self.cron_service.remove_job(job.id)
        try:
            draft_deleted = self.workspaces.discard_draft_scope(decoded_key)
            session_deleted = self.session_manager.delete_session(decoded_key)
            transcript_deleted = delete_webui_thread(decoded_key)
        except OSError:
            self._log.exception("Could not completely delete conversation {}", decoded_key)
            return _http_error(500, "Could not completely delete conversation; retry")
        return _http_json_response(
            {"deleted": bool(draft_deleted or session_deleted or transcript_deleted)}
        )

    def _handle_session_title(self, request: WsRequest, raw_key: str) -> Response:
        """Ziggy-local (MIT-1413): owner rename of a conversation, as production serves it.

        Consumer: the iOS app (``AppModel.renameConversation`` ->
        ``ZiggyRESTClient.updateConversationTitle`` ->
        ``POST /api/sessions/<key>/title``), whose rename 404s against 0.3.0
        while this route is absent. The new title arrives in the JSON body,
        is persisted through ``SessionManager.set_session_title`` (which
        rewrites the session file, so the ``/api/sessions`` list index picks
        the title up on its next signature check), and the route answers with
        production's ``{"session_key", "title"}`` shape. Shared-room sessions
        stay under the control plane's revision-mirrored title: the manager
        refuses a plain owner rename (``shared``) and the route answers 409,
        the same split-brain guard the room routes enforce.

        Auth is the owner API bearer only (``tokens.check_api_token``), as for
        ``/api/work``: the trusted-proxy
        shortcut in ``check_api_token`` would also admit a proxied request
        that carries no owner token (a room guest whose room token fell
        through). Room credentials live in the shared-room store, never in
        this pool.

        The key gate mirrors production: a key that does not decode to a
        legal session id, a non-canonical spelling (a literal colon rather
        than ``%3A``, or lower-case escapes), or an original
        request target that differs from the canonical path all answer the
        same ``404 session not found``, so URL normalization never turns an
        alias into a valid session identifier.
        """
        if not self.tokens.check_api_token(request):
            return _http_error(401, "Unauthorized")
        if self.session_manager is None:
            return _http_error(503, "session manager unavailable")
        decoded_key = _decode_api_key(raw_key)
        target = getattr(request, "raw_path", None) or request.path
        if (
            decoded_key is None
            or quote(decoded_key, safe="") != raw_key
            or target != f"/api/sessions/{raw_key}/title"
            or not _is_websocket_channel_session_key(decoded_key)
        ):
            return _http_error(404, "session not found")
        body = request_json(request)
        if body is None or not _valid_session_title(body.get("title")):
            return _http_error(400, "invalid title")
        title = str(body["title"]).strip()
        # The manager owns the shared-room guard: a plain owner rename of a
        # room session (no ``room_id``/revision) answers ``shared`` -- the
        # title belongs to the control plane's revisioned mirror protocol,
        # never an owner split-brain write.
        result = self.session_manager.set_session_title(decoded_key, title)
        if result == "missing":
            return _http_error(404, "session not found")
        if result == "shared":
            return _http_error(409, "use shared room title endpoint")
        return _http_json_response({"session_key": decoded_key, "title": title})

    # -- Automation routes --------------------------------------------------

    async def _dispatch_automation_routes(
        self,
        request: WsRequest,
        got: str,
    ) -> Response | None:
        if got == "/api/webui/automations":
            return self._handle_webui_automations(request)
        if got == "/api/webui/automations/result":
            return await self._handle_webui_automation_result(request)
        m = re.match(r"^/api/webui/automations/(enable|disable|delete|run|update)$", got)
        if m:
            return await self._handle_webui_automation_action(request, m.group(1))
        return None

    def _pending_cron_job_ids_for_all(self) -> set[str]:
        if self.cron_service is None or self.cron_pending_job_ids is None:
            return set()
        pending: set[str] = set()
        for job in self.cron_service.list_jobs(include_disabled=True):
            session_key = job.payload.session_key
            if not session_key and job.payload.origin_channel and job.payload.origin_chat_id:
                session_key = f"{job.payload.origin_channel}:{job.payload.origin_chat_id}"
            if session_key:
                pending.update(self.cron_pending_job_ids(session_key))
        return pending

    def _pending_local_trigger_ids_for_all(self) -> set[str]:
        if self.local_trigger_store is None or self.local_trigger_pending_ids is None:
            return set()
        pending: set[str] = set()
        for trigger in self.local_trigger_store.list_triggers(include_disabled=True):
            session_key = trigger.session_key
            if not session_key and trigger.channel and trigger.chat_id:
                session_key = f"{trigger.channel}:{trigger.chat_id}"
            if session_key:
                pending.update(self.local_trigger_pending_ids(session_key))
        return pending

    def _pending_automation_ids_for_session(self, session_key: str) -> set[str]:
        pending: set[str] = set()
        if self.cron_pending_job_ids is not None:
            pending.update(self.cron_pending_job_ids(session_key))
        if self.local_trigger_pending_ids is not None:
            pending.update(self.local_trigger_pending_ids(session_key))
        return pending

    def _handle_webui_automations(self, request: WsRequest) -> Response:
        if not self.check_api_token(request):
            return _http_error(401, "Unauthorized")
        pending_job_ids = self._pending_cron_job_ids_for_all()
        pending_job_ids.update(self._pending_local_trigger_ids_for_all())
        return _http_json_response(
            all_automations_payload(
                self.cron_service,
                local_trigger_store=self.local_trigger_store,
                session_manager=self.session_manager,
                pending_job_ids=pending_job_ids,
            )
        )

    async def _handle_webui_automation_result(self, request: WsRequest) -> Response:
        if not self.check_api_token(request):
            return _http_error(401, "Unauthorized")
        query = _request_query(request)
        job_id = (_query_first(query, "id") or "").strip()
        try:
            run_at_ms = int(_query_first(query, "run_at_ms") or "")
        except ValueError:
            return _http_error(400, "invalid run timestamp")
        if not job_id or run_at_ms < 0:
            return _http_error(400, "invalid automation run")
        kind = _query_first(query, "kind") or "cron"
        try:
            if kind == "local_trigger":
                trigger = self.local_trigger_store.get(job_id) if self.local_trigger_store else None
                if trigger is None or self.local_trigger_store is None:
                    return _http_error(404, "automation not found")
                deliveries = [item for item in trigger.run_history if item.run_at_ms == run_at_ms]
                if len(deliveries) != 1:
                    return _http_error(404, "run not found")
                response = await asyncio.to_thread(
                    trigger_run_response, self.local_trigger_store.runs_dir, trigger, deliveries[0],
                )
            elif kind == "cron":
                job = self.cron_service.get_job(job_id) if self.cron_service else None
                if job is None or self.cron_service is None:
                    return _http_error(404, "automation not found")
                if job.payload.kind == "system_event":
                    return _http_error(403, "system automation is protected")
                runs = [item for item in job.state.run_history if item.run_at_ms == run_at_ms]
                if len(runs) != 1:
                    return _http_error(404, "run not found")
                response = await asyncio.to_thread(
                    cron_run_response, self.cron_service.store_path.parent / "runs", job, runs[0],
                )
            else:
                return _http_error(400, "invalid automation kind")
        except OSError:
            self._log.exception("Could not read automation run result")
            return _http_error(500, "Could not read run result")
        return _http_json_response({"response": response})

    async def _handle_webui_automation_action(
        self,
        request: WsRequest,
        action: str,
    ) -> Response:
        if not self.check_api_token(request):
            return _http_error(401, "Unauthorized")
        if self.cron_service is None and self.local_trigger_store is None:
            return _http_error(503, "automation service unavailable")

        query = _request_query(request)
        job_id = (_query_first(query, "id") or _query_first(query, "job_id") or "").strip()
        if not job_id:
            return _http_error(400, "missing automation id")
        trigger = self.local_trigger_store.get(job_id) if self.local_trigger_store else None
        if trigger is not None:
            return self._handle_local_trigger_action(request, action, trigger)

        if self.cron_service is None:
            return _http_error(404, "automation not found")
        job = self.cron_service.get_job(job_id)
        if job is None:
            return _http_error(404, "automation not found")
        if job.payload.kind == "system_event":
            return _http_error(403, "system automation is protected")
        if action in {"enable", "run"} and not is_bound_cron_job(job):
            return _http_error(409, "automation has no linked chat")

        if action == "enable":
            if self.cron_service.enable_job(job_id, enabled=True) is None:
                return _http_error(404, "automation not found")
        elif action == "disable":
            if self.cron_service.enable_job(job_id, enabled=False) is None:
                return _http_error(404, "automation not found")
        elif action == "delete":
            result = self.cron_service.remove_job(job_id)
            if result == "not_found":
                return _http_error(404, "automation not found")
            if result == "protected":
                return _http_error(403, "system automation is protected")
        elif action == "run":
            if not job.enabled:
                return _http_error(409, "automation is disabled")
            task = asyncio.create_task(self.cron_service.run_job(job_id, force=False))
            task.add_done_callback(self._log_automation_run_result)
        elif action == "update":
            values = _automation_values_from_request(request)
            if values is None:
                return _http_error(400, "invalid automation update payload")
            parsed = _parse_automation_update(values, current_job=job)
            if isinstance(parsed, str):
                return _http_error(400, parsed)
            try:
                result = self.cron_service.update_job(job_id, **parsed)
            except ValueError as exc:
                return _http_error(400, str(exc))
            if result == "not_found":
                return _http_error(404, "automation not found")
            if result == "protected":
                return _http_error(403, "system automation is protected")
        else:
            return _http_error(404, "unknown automation action")

        return self._handle_webui_automations(request)

    def _handle_local_trigger_action(
        self,
        request: WsRequest,
        action: str,
        trigger: LocalTrigger,
    ) -> Response:
        if self.local_trigger_store is None:
            return _http_error(503, "trigger service unavailable")
        if action == "enable":
            if self.local_trigger_store.enable(trigger.id, enabled=True) is None:
                return _http_error(404, "automation not found")
        elif action == "disable":
            if self.local_trigger_store.enable(trigger.id, enabled=False) is None:
                return _http_error(404, "automation not found")
        elif action == "delete":
            if not self.local_trigger_store.delete(trigger.id):
                return _http_error(404, "automation not found")
        elif action == "run":
            return _http_error(409, "local trigger requires a CLI message")
        elif action == "update":
            values = _automation_values_from_request(request)
            if values is None:
                return _http_error(400, "invalid automation update payload")
            parsed = _parse_local_trigger_update(values)
            if isinstance(parsed, str):
                return _http_error(400, parsed)
            if parsed:
                if self.local_trigger_store.update(trigger.id, **parsed) is None:
                    return _http_error(404, "automation not found")
        else:
            return _http_error(404, "unknown automation action")

        return self._handle_webui_automations(request)

    @staticmethod
    def _log_automation_run_result(task: asyncio.Task[bool]) -> None:
        try:
            ran = task.result()
        except Exception:
            logger.exception("WebUI automation run-now task failed")
            return
        if not ran:
            logger.warning("WebUI automation run-now task did not execute")

    # -- Media routes -------------------------------------------------------

    def _dispatch_media_routes(self, request: WsRequest, got: str) -> Response | None:
        m = re.match(r"^/api/media/([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)$", got)
        if m:
            return self._handle_media_fetch(m.group(1), m.group(2), request)
        return None

    def _handle_media_fetch(
        self, sig: str, payload: str, request: WsRequest | None = None
    ) -> Response:
        return self.media.serve_signed_media(
            sig,
            payload,
            request=request,
        )

    # -- Misc routes --------------------------------------------------------

    async def _dispatch_misc_routes(
        self, connection: Any, request: WsRequest, got: str
    ) -> Response | None:
        if got == "/api/sessions":
            return await self._handle_sessions_list(request)
        if got == "/api/search/conversations":
            if getattr(request, "method", "GET") != "GET":
                return _http_error(405, "Method Not Allowed")
            return await self._handle_conversation_search(request)
        if got == "/api/activity/audit":
            if getattr(request, "method", "GET") != "GET":
                return _http_error(405, "Method Not Allowed")
            return await self._handle_activity_audit(request)
        if got == "/api/memory/items":
            if getattr(request, "method", "GET") != "GET":
                return _http_error(405, "Method Not Allowed")
            return await self._handle_memory_items(request)
        if got == "/api/commands":
            return self._handle_commands(request)
        if got == "/api/workspaces/pick-folder":
            return await self._handle_workspace_folder_picker(connection, request)
        if got == "/api/workspaces":
            return self._handle_workspaces(connection, request)
        if got == "/api/webui/skills/search":
            return await self._handle_webui_skills_search(request)
        if got == "/api/webui/skills/trending":
            return await self._handle_webui_skills_trending(request)
        if got == "/api/webui/skills/trends":
            return await self._handle_webui_skill_trends(request)
        if got == "/api/webui/skills/install":
            return await self._handle_webui_skill_install(connection, request)
        if got == "/api/webui/skills/update":
            return self._handle_webui_skill_update(request)
        if got == "/api/webui/skills/delete":
            return self._handle_webui_skill_delete(connection, request)
        if got == "/api/webui/skills":
            return self._handle_webui_skills(request)
        m = re.match(r"^/api/webui/skills/([^/]+)$", got)
        if m:
            return self._handle_webui_skill_detail(request, m.group(1))
        if got == "/api/webui/sidebar-state":
            return self._handle_webui_sidebar_state(request)
        if got == "/api/webui/sidebar-state/update":
            return self._handle_webui_sidebar_state_update(request)
        return None

    def _handle_commands(self, request: WsRequest) -> Response:
        if not self.check_api_token(request):
            return _http_error(401, "Unauthorized")
        return _http_json_response({"commands": builtin_command_palette()})

    def _handle_settings_update(self, request: WsRequest) -> Response:
        """``GET``/``POST /api/settings/update`` -- edit the default model.

        0.3.0 parity with production's ``_handle_settings_update``: the web
        Settings save (and the iOS default-model picker) pass ``model``
        and/or ``provider`` here with the owner API bearer. The edit runs
        through the same :func:`settings_api.update_agent_settings` editor the
        authenticated WebSocket ``settings.agent.update`` mutation already uses,
        so both paths share one validation and persistence implementation
        (preset checks, provider resolution and the restart hint all live
        there); a user-facing :class:`WebUISettingsError` maps to its own
        status -- 400 for the model/provider validation failures this route
        can produce. The response is that editor's payload, which carries the
        keys the web/iOS clients decode whole (``agent``, ``providers``,
        ``runtime.config_path``, ``requires_restart``; the API key itself is
        never serialized).
        The rich WebUI settings surface is served separately by
        ``GET /api/settings`` and is not disturbed; the WebSocket
        ``settings.agent.update`` mutation reaches the same editor through
        ``dispatch_webui_mutation`` and does not pass through this route.
        """
        if not self.tokens.check_api_token(request):
            return _http_error(401, "Unauthorized")
        from nanobot.webui.settings_api import update_agent_settings
        from nanobot.webui.settings_contracts import WebUISettingsError

        try:
            payload = update_agent_settings(_parse_query(request.path))
        except WebUISettingsError as exc:
            return _http_error(exc.status, exc.message)
        return _http_json_response(payload)

    def _handle_workspaces(self, connection: Any, request: WsRequest) -> Response:
        if not self.check_api_token(request):
            return _http_error(401, "Unauthorized")
        return _http_json_response(
            self.workspaces.payload(
                can_change_project=True,  # This HTTP route requires owner API authentication.
                can_use_full_access=self.workspace_full_access_available(
                    connection,
                    request.headers,
                ),
                folder_picker_available=self.workspace_folder_picker_available(
                    connection,
                    request,
                ),
            )
        )

    async def _handle_workspace_folder_picker(
        self,
        connection: Any,
        request: WsRequest,
    ) -> Response:
        if not self.check_api_token(request):
            return _http_error(401, "Unauthorized")
        if not self.workspace_folder_picker_available(connection, request):
            return _http_error(403, "native folder picker is unavailable for this connection")
        if self._folder_picker_lock.locked():
            return _http_error(409, "native folder picker is already open")
        try:
            async with self._folder_picker_lock:
                path = await pick_native_folder()
        except NativeFolderPickerError as exc:
            return _http_error(503, str(exc))
        return _http_json_response({"path": path})

    def _handle_webui_skills(self, request: WsRequest) -> Response:
        if not self.check_api_token(request):
            return _http_error(401, "Unauthorized")
        return _http_json_response(
            webui_skills_payload(
                self.skills_workspace_path,
                disabled_skills=self.disabled_skills,
                install_supported=self._skills_install_enabled(),
            )
        )

    async def _handle_webui_skills_search(self, request: WsRequest) -> Response:
        if not self.check_api_token(request):
            return _http_error(401, "Unauthorized")
        params = _parse_query(request.path)
        query = _query_first(params, "q") or ""
        provider = _query_first(params, "provider") or "all"
        install_kwargs = (
            {} if self._skills_install_enabled() else {"install_supported": False}
        )
        try:
            payload = await search_marketplace_skills(
                query,
                self.skills_workspace_path,
                provider=provider,
                **install_kwargs,
            )
        except SkillsMarketplaceError as exc:
            return _http_error(exc.status, exc.message)
        except Exception:
            self._log.exception("skills marketplace search failed")
            return _http_error(500, "skills marketplace search failed")
        return _http_json_response(payload)

    async def _handle_webui_skills_trending(self, request: WsRequest) -> Response:
        if not self.check_api_token(request):
            return _http_error(401, "Unauthorized")
        provider = _query_first(_parse_query(request.path), "provider") or "all"
        install_kwargs = (
            {} if self._skills_install_enabled() else {"install_supported": False}
        )
        try:
            payload = await trending_marketplace_skills(
                self.skills_workspace_path,
                provider=provider,
                **install_kwargs,
            )
        except SkillsMarketplaceError as exc:
            return _http_error(exc.status, exc.message)
        except Exception:
            self._log.exception("skills marketplace trending lookup failed")
            return _http_error(500, "skills marketplace trending lookup failed")
        return _http_json_response(payload)

    async def _handle_webui_skill_trends(self, request: WsRequest) -> Response:
        if not self.check_api_token(request):
            return _http_error(401, "Unauthorized")
        skill_ids = _parse_query(request.path).get("id", [])
        try:
            payload = await marketplace_skill_trends(skill_ids)
        except Exception:
            self._log.exception("skills.sh trend history lookup failed")
            return _http_error(500, "skills.sh trend history lookup failed")
        return _http_json_response(payload)

    async def _handle_webui_skill_install(
        self,
        connection: Any,
        request: WsRequest,
    ) -> Response:
        if not self.check_api_token(request):
            return _http_error(401, "Unauthorized")
        # Workspace-level install kill switch, checked before the local-request
        # bypass below: inside a tester container the proxied source address is
        # not a trustworthy signal and SkillHub installs over plain HTTP (no
        # ``npx``), so "local" must not imply "may install public skills".
        if not self._skills_install_enabled():
            return _http_error(403, "skill installation is disabled for this workspace")
        if not self._allow_webui_package_install(connection, request):
            return _http_error(403, "remote skill installation is disabled")

        if self._skill_install_lock.locked():
            return _http_error(409, "another skill installation is already in progress")

        query = _request_query(request)
        provider = _query_first(query, "provider") or "skills_sh"
        source = _query_first(query, "source") or ""
        skill_id = _query_first(query, "skill") or ""
        version = _query_first(query, "version") or ""
        async with self._skill_install_lock:
            try:
                action = await install_marketplace_skill(
                    source,
                    skill_id,
                    self.skills_workspace_path,
                    provider=provider,
                    version=version,
                )
            except SkillsMarketplaceError as exc:
                return _http_error(exc.status, exc.message)
            except Exception:
                self._log.exception("skill installation failed")
                return _http_error(500, "skill installation failed")
        return _http_json_response({
            **webui_skills_payload(
                self.skills_workspace_path,
                disabled_skills=self.disabled_skills,
                install_supported=True,
            ),
            "last_action": action,
        })

    def _allow_webui_package_install(self, connection: Any, request: WsRequest) -> bool:
        if _is_local_browser_request(connection, request.headers):
            return True
        try:
            return bool(
                self.settings.config.load().tools.webui_allow_remote_package_install
            )
        except Exception:
            self._log.exception("failed to load remote package install policy")
            return False

    def _skills_install_enabled(self) -> bool:
        """Workspace kill switch for public agent-skill installs (MIT-1852).

        Reads ``tools.skills.allow_install``. An unreadable config denies, so a
        broken config can never reopen installs the workspace switched off; the
        remote/local policy in :meth:`_allow_webui_package_install` still applies
        after this gate.
        """
        try:
            return bool(self.settings.config.load().tools.skills.allow_install)
        except Exception:
            self._log.exception("failed to load skill install policy")
            return False

    def _handle_webui_skill_update(self, request: WsRequest) -> Response:
        if not self.check_api_token(request):
            return _http_error(401, "Unauthorized")
        query = _request_query(request)
        name = _query_first(query, "name") or ""
        raw_enabled = (_query_first(query, "enabled") or "").lower()
        if raw_enabled not in {"true", "false"}:
            return _http_error(400, "enabled must be true or false")
        try:
            action = self.settings.config.run_serialized(
                lambda config_path: set_webui_skill_enabled(
                    self.skills_workspace_path,
                    name,
                    enabled=raw_enabled == "true",
                    disabled_skills=self.disabled_skills,
                    config_path=config_path,
                )
            )
        except SkillManagementError as exc:
            return _http_error(exc.status, exc.message)
        self._apply_skill_state()
        return _http_json_response({
            **webui_skills_payload(
                self.skills_workspace_path,
                disabled_skills=self.disabled_skills,
                install_supported=self._skills_install_enabled(),
            ),
            "last_action": action,
        })

    def _handle_webui_skill_delete(
        self,
        connection: Any,
        request: WsRequest,
    ) -> Response:
        if not self.check_api_token(request):
            return _http_error(401, "Unauthorized")
        if not _is_local_browser_request(connection, request.headers):
            return _http_error(403, "remote skill deletion is disabled")
        name = _query_first(_request_query(request), "name") or ""
        try:
            action = self.settings.config.run_serialized(
                lambda config_path: delete_webui_skill(
                    self.skills_workspace_path,
                    name,
                    disabled_skills=self.disabled_skills,
                    config_path=config_path,
                )
            )
        except SkillManagementError as exc:
            return _http_error(exc.status, exc.message)
        self._apply_skill_state()
        return _http_json_response({
            **webui_skills_payload(
                self.skills_workspace_path,
                disabled_skills=self.disabled_skills,
                install_supported=self._skills_install_enabled(),
            ),
            "last_action": action,
        })

    def _apply_skill_state(self) -> None:
        if self.skill_state_action is not None:
            self.skill_state_action(set(self.disabled_skills))

    def _handle_webui_skill_detail(self, request: WsRequest, raw_name: str) -> Response:
        if not self.check_api_token(request):
            return _http_error(401, "Unauthorized")
        from urllib.parse import unquote

        name = unquote(raw_name)
        if not name or "/" in name or "\\" in name:
            return _http_error(400, "invalid skill name")
        payload = webui_skill_detail_payload(
            self.skills_workspace_path,
            name,
            disabled_skills=self.disabled_skills,
        )
        if payload is None:
            return _http_error(404, "skill not found")
        return _http_json_response(payload)

    def _handle_webui_sidebar_state(self, request: WsRequest) -> Response:
        if not self.check_api_token(request):
            return _http_error(401, "Unauthorized")
        return _http_json_response(read_webui_sidebar_state())

    def _handle_webui_sidebar_state_update(self, request: WsRequest) -> Response:
        if not self.check_api_token(request):
            return _http_error(401, "Unauthorized")
        payload = _mutation_payload(request)
        state_value = payload.get("state") if payload is not None else None
        if state_value is None:
            return _http_error(400, "missing state")
        if not isinstance(state_value, dict):
            return _http_error(400, "state must be an object")
        try:
            state = write_webui_sidebar_state(cast(dict[str, Any], state_value))
        except ValueError as e:
            return _http_error(400, str(e))
        except OSError:
            self._log.exception("failed to write webui sidebar state")
            return _http_error(500, "failed to write sidebar state")
        return _http_json_response(state)

    # -- Static file serving ------------------------------------------------

    def _serve_static(
        self,
        request_path: str,
        *,
        accept_encoding: str = "",
    ) -> Response | None:
        assert self.static_dist_path is not None
        rel = request_path.lstrip("/")
        if not rel:
            rel = "index.html"
        if ".." in rel.split("/") or rel.startswith("/"):
            return _http_error(403, "Forbidden")
        candidate = (self.static_dist_path / rel).resolve()
        try:
            candidate.relative_to(self.static_dist_path)
        except ValueError:
            return _http_error(403, "Forbidden")
        if not candidate.is_file():
            index = self.static_dist_path / "index.html"
            if index.is_file():
                candidate = index
            else:
                return None
        ctype, _ = mimetypes.guess_type(candidate.name)
        if ctype is None:
            ctype = "application/octet-stream"
        utf8_text = ctype.startswith("text/") or ctype in {
            "application/javascript",
            "application/json",
        }
        compressible = utf8_text or ctype == "image/svg+xml"
        response_path = candidate
        extra_headers: list[tuple[str, str]] = []
        if compressible:
            extra_headers.append(("Vary", "Accept-Encoding"))
            gzip_candidate = candidate.with_name(f"{candidate.name}.gz")
            if _accepts_gzip(accept_encoding) and gzip_candidate.is_file():
                response_path = gzip_candidate
                extra_headers.append(("Content-Encoding", "gzip"))
        try:
            body = response_path.read_bytes()
        except OSError as e:
            self._log.warning("static: failed to read {}: {}", response_path, e)
            return _http_error(500, "Internal Server Error")
        if utf8_text:
            ctype = f"{ctype}; charset=utf-8"
        if candidate.name == "index.html":
            cache = "no-cache"
        else:
            cache = "public, max-age=31536000, immutable"
        return _http_response(
            body,
            status=200,
            content_type=ctype,
            extra_headers=[("Cache-Control", cache), *extra_headers],
        )


def _automation_values_from_request(request: WsRequest) -> dict[str, Any] | None:
    payload = _mutation_payload(request)
    if payload is None or "values" not in payload:
        return {}
    values = payload.get("values")
    return cast(dict[str, Any], values) if isinstance(values, dict) else None


def _parse_automation_update(
    values: dict[str, Any],
    *,
    current_job: CronJob | None = None,
) -> dict[str, Any] | str:
    update: dict[str, Any] = {}
    if "name" in values:
        raw_name = values.get("name")
        if not isinstance(raw_name, str):
            return "name must be a string"
        name = raw_name.strip()
        if not name:
            return "name cannot be empty"
        update["name"] = name
    if "message" in values:
        raw_message = values.get("message")
        if not isinstance(raw_message, str):
            return "message must be a string"
        message = raw_message.strip()
        if not message:
            return "message cannot be empty"
        update["message"] = message
    if "schedule" in values:
        raw_schedule = values.get("schedule")
        if not isinstance(raw_schedule, dict):
            return "schedule must be an object"
        parsed_schedule = _parse_automation_schedule(cast(dict[str, Any], raw_schedule))
        if isinstance(parsed_schedule, str):
            return parsed_schedule
        if current_job is not None and _schedule_matches_job(parsed_schedule, current_job):
            return update
        schedule_error = _validate_automation_schedule(parsed_schedule)
        if schedule_error:
            return schedule_error
        update["schedule"] = parsed_schedule
        update["delete_after_run"] = parsed_schedule.kind == "at"
    return update


def _parse_local_trigger_update(values: dict[str, Any]) -> dict[str, Any] | str:
    update: dict[str, Any] = {}
    if "name" in values:
        raw_name = values.get("name")
        if not isinstance(raw_name, str):
            return "name must be a string"
        name = raw_name.strip()
        if not name:
            return "name cannot be empty"
        update["name"] = name
    forbidden = [key for key in ("message", "schedule") if key in values]
    if forbidden:
        return "local trigger updates only support name"
    return update


def _parse_automation_schedule(values: dict[str, Any]) -> CronSchedule | str:
    raw_kind = values.get("kind")
    if not isinstance(raw_kind, str):
        return "schedule kind must be a string"
    kind = raw_kind.strip()
    if kind == "every":
        every_ms = _positive_int(values.get("every_ms"))
        if every_ms is None:
            return "every schedule requires positive every_ms"
        return CronSchedule(kind="every", every_ms=every_ms)
    if kind == "cron":
        raw_expr = values.get("expr")
        if not isinstance(raw_expr, str):
            return "cron schedule requires expr"
        expr = raw_expr.strip()
        if not expr:
            return "cron schedule requires expr"
        raw_tz = values.get("tz")
        if raw_tz is not None and not isinstance(raw_tz, str):
            return "cron schedule timezone must be a string"
        tz = raw_tz.strip() if isinstance(raw_tz, str) else ""
        return CronSchedule(kind="cron", expr=expr, tz=tz or None)
    if kind == "at":
        at_ms = _positive_int(values.get("at_ms"))
        if at_ms is None:
            return "one-time schedule requires positive at_ms"
        return CronSchedule(kind="at", at_ms=at_ms)
    return "unknown schedule kind"


def _schedule_matches_job(schedule: CronSchedule, job: CronJob) -> bool:
    current = job.schedule
    if schedule.kind != current.kind:
        return False
    if schedule.kind == "at":
        return schedule.at_ms == current.at_ms
    if schedule.kind == "every":
        return schedule.every_ms == current.every_ms
    if schedule.kind == "cron":
        return (schedule.expr or "") == (current.expr or "") and (
            schedule.tz or None
        ) == (current.tz or None)
    return False


def _validate_automation_schedule(schedule: CronSchedule) -> str | None:
    if schedule.kind == "at":
        if not schedule.at_ms or schedule.at_ms <= int(time.time() * 1000):
            return "one-time schedule must be in the future"
        return None
    if schedule.kind != "cron":
        return None

    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from croniter import croniter

        tz = ZoneInfo(schedule.tz) if schedule.tz else datetime.now().astimezone().tzinfo
        base = datetime.now(tz=tz)
        croniter(cast(str, schedule.expr), base).get_next(datetime)
    except Exception:
        return "cron schedule is invalid"
    return None


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _is_websocket_channel_session_key(key: str) -> bool:
    return is_webui_session_key(key)


# -- Conversation search (MIT-1412) -------------------------------------------
#
# Port of production's ``SessionManager.search_sessions`` /
# ``_search_message_text`` / ``_search_result`` (feat/shared-rooms,
# nanobot/session/manager.py). Keep these in lock-step with production: the
# iOS client renders the rows as-is, and tests pin byte-level parity against
# rows generated by production's own implementation.

_CONVERSATION_SEARCH_MAX_RESULTS = 50
_CONVERSATION_SEARCH_MATCHES_PER_SESSION = 5
_CONVERSATION_SEARCH_SNIPPET_CHARS = 240


def _search_conversation_rows(
    session_manager: SessionManager, query: str, *, limit: int = 20
) -> list[dict[str, Any]]:
    """Search user-visible WebUI conversation text with production row semantics.

    Sessions are visited newest ``updated_at`` first and only WebUI sessions
    (``is_webui_session_key``) are searched -- Slack/Telegram/CLI sessions
    never appear. Per session: one ``role="title"`` row when the persisted
    ``metadata.title`` matches (untitled sessions get no title row), then
    ``user``/``assistant`` message rows newest first, capped at 5 rows per
    session in total. System, tool and reasoning text is never searched.

    Ziggy-local (MIT-2253): published Markdown filenames are searchable too.
    A grant in ``metadata.published_file_grants`` whose ``filename`` contains
    the query yields a ``role="assistant"`` row with ``match="file"`` and the
    ``filename`` as snippet, keeping the role the iOS 1.0 decoder already
    accepts. The row carries the ``message_index``/``timestamp`` of the
    publishing assistant message (the one stamped ``_published_message_id``
    matching the newest provenance record) when it is found in the
    transcript, and counts toward the per-session cap like any other row.
    """
    normalized_query = " ".join(query.split())
    if len(normalized_query) < 2:
        return []
    limit = min(max(1, limit), _CONVERSATION_SEARCH_MAX_RESULTS)
    folded_query = normalized_query.casefold()
    results: list[dict[str, Any]] = []

    for summary in session_manager.list_sessions():
        key = summary.get("key")
        if not isinstance(key, str) or not is_webui_session_key(key):
            continue
        payload = session_manager.read_session_file(key)
        if not isinstance(payload, dict):
            continue
        metadata = cast(object, payload.get("metadata"))
        raw_title = (
            cast(dict[str, object], metadata).get("title")
            if isinstance(metadata, dict)
            else None
        )
        title = raw_title.strip() if isinstance(raw_title, str) else ""
        updated_at = summary.get("updated_at")
        matches: list[dict[str, Any]] = []

        if title and folded_query in title.casefold():
            matches.append(_conversation_search_row(
                key=key,
                title=title,
                text=title,
                folded_query=folded_query,
                role="title",
                message_index=None,
                timestamp=updated_at,
                updated_at=updated_at,
            ))

        if isinstance(metadata, dict):
            matches.extend(_published_file_matches(
                cast(dict[str, object], metadata),
                messages=cast(object, payload.get("messages")),
                key=key,
                title=title,
                folded_query=folded_query,
                updated_at=updated_at,
                remaining=_CONVERSATION_SEARCH_MATCHES_PER_SESSION - len(matches),
            ))

        messages = cast(object, payload.get("messages"))
        if isinstance(messages, list):
            message_list = cast(list[object], messages)
            for index in range(len(message_list) - 1, -1, -1):
                if len(matches) >= _CONVERSATION_SEARCH_MATCHES_PER_SESSION:
                    break
                raw_message = message_list[index]
                if not isinstance(raw_message, dict):
                    continue
                message = cast(dict[str, object], raw_message)
                role = message.get("role")
                if not isinstance(role, str) or role not in {"user", "assistant"}:
                    continue
                text = _conversation_search_text(message.get("content"))
                if not text or folded_query not in text.casefold():
                    continue
                matches.append(_conversation_search_row(
                    key=key,
                    title=title,
                    text=text,
                    folded_query=folded_query,
                    role=role,
                    message_index=index,
                    timestamp=message.get("timestamp"),
                    updated_at=updated_at,
                ))

        results.extend(matches[: max(0, limit - len(results))])
        if len(results) >= limit:
            break

    return results


def _conversation_search_text(content: Any) -> str:
    """Flatten message content to single-line text (whitespace collapsed)."""
    if isinstance(content, str):
        raw = content
    elif isinstance(content, list):
        parts: list[str] = []
        for item in cast(list[object], content):
            if isinstance(item, dict):
                text = cast(dict[str, object], item).get("text")
                if isinstance(text, str):
                    parts.append(text)
        raw = " ".join(parts)
    else:
        return ""
    return " ".join(raw.split())


def _conversation_search_row(
    *,
    key: str,
    title: str,
    text: str,
    folded_query: str,
    role: str,
    message_index: int | None,
    timestamp: Any,
    updated_at: Any,
) -> dict[str, Any]:
    folded_text = text.casefold()
    match = folded_text.find(folded_query)
    context = _CONVERSATION_SEARCH_SNIPPET_CHARS // 2
    start = max(0, match - context) if match >= 0 else 0
    end = min(len(text), start + _CONVERSATION_SEARCH_SNIPPET_CHARS)
    start = max(0, end - _CONVERSATION_SEARCH_SNIPPET_CHARS)
    snippet = text[start:end]
    if start:
        snippet = "..." + snippet.lstrip()
    if end < len(text):
        snippet = snippet.rstrip() + "..."
    result: dict[str, Any] = {
        "session_key": key,
        "title": title,
        "snippet": snippet,
        "role": role,
        "updated_at": updated_at,
    }
    if message_index is not None:
        result["message_index"] = message_index
    if isinstance(timestamp, str) and timestamp:
        result["timestamp"] = timestamp
    return result


def _published_file_matches(
    metadata: dict[str, object],
    *,
    messages: Any,
    key: str,
    title: str,
    folded_query: str,
    updated_at: Any,
    remaining: int,
) -> list[dict[str, Any]]:
    """Search rows for published Markdown filenames (MIT-2253, Ziggy-local).

    Only session metadata is consulted; published file contents are never
    read. A grant (``metadata.published_file_grants[file_id]``) with a
    ``.md`` filename containing the folded query yields a row. The optional
    ``message_index``/``timestamp`` pair comes from the transcript message
    whose ``_published_message_id`` equals the newest record in
    ``metadata.published_file_provenance[file_id]``. A grant with no
    provenance, or whose publishing message has left the transcript, still
    matches on the filename and omits the two optional keys.

    At most one row per ``message_index`` and at most *remaining* rows, so
    file rows share the per-session cap with title/message rows.
    """
    if remaining <= 0:
        return []
    raw_grants = metadata.get(_PUBLISHED_GRANTS_KEY)
    if not isinstance(raw_grants, dict):
        return []
    raw_provenance = metadata.get(_PUBLISHED_PROVENANCE_KEY)
    provenance = (
        cast(dict[object, object], raw_provenance)
        if isinstance(raw_provenance, dict)
        else {}
    )
    # message id -> (index, timestamp), built once on the first filename hit.
    stamped: dict[str, tuple[int, object]] | None = None

    matches: list[dict[str, Any]] = []
    seen_message_indexes: set[int] = set()
    for file_id, raw_grant in cast(dict[object, object], raw_grants).items():
        if not isinstance(file_id, str) or _PUBLISHED_FILE_ID_RE.fullmatch(file_id) is None:
            continue
        if not isinstance(raw_grant, dict):
            continue
        filename = cast(dict[str, object], raw_grant).get("filename")
        if not isinstance(filename, str) or not filename.endswith(".md"):
            continue
        if folded_query not in filename.casefold():
            continue

        if stamped is None:
            stamped = {}
            if isinstance(messages, list):
                for index, raw_message in enumerate(cast(list[object], messages)):
                    if not isinstance(raw_message, dict):
                        continue
                    message = cast(dict[str, object], raw_message)
                    message_id = message.get(_PUBLISHED_MESSAGE_ID_KEY)
                    if isinstance(message_id, str):
                        stamped[message_id] = (index, message.get("timestamp"))

        located: tuple[int, object] | None = None
        raw_records = provenance.get(file_id)
        if isinstance(raw_records, list) and raw_records:
            newest = cast(list[object], raw_records)[-1]
            if isinstance(newest, dict):
                newest_id = cast(dict[str, object], newest).get("message_id")
                if isinstance(newest_id, str):
                    located = stamped.get(newest_id)

        row: dict[str, Any] = {
            "session_key": key,
            "title": title,
            "snippet": filename,
            "role": "assistant",
            "updated_at": updated_at,
            "match": "file",
            "filename": filename,
        }
        if located is not None:
            message_index, timestamp = located
            if message_index in seen_message_indexes:
                continue
            seen_message_indexes.add(message_index)
            row["message_index"] = message_index
            if isinstance(timestamp, str) and timestamp:
                row["timestamp"] = timestamp
        matches.append(row)
        if len(matches) >= remaining:
            break
    return matches


def _ask_state_variant(blob: dict[str, Any] | None) -> str | None:
    """A digest of everything in an ``ask_state`` except its ``as_of`` stamp."""
    if blob is None:
        return None
    stable = {key: value for key, value in blob.items() if key != "as_of"}
    raw = json.dumps(stable, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


# -- Tester activity feed (MIT-1450) -------------------------------------------

_AUDIT_LOG_FILENAME = "audit.jsonl"
_AUDIT_ACTIVITY_DEFAULT_LIMIT = 50
_AUDIT_ACTIVITY_MAX_LIMIT = 200
_AUDIT_SUMMARY_ARG_CHARS = 80
_AUDIT_TOOL_NAME_MAX_CHARS = 80
_AUDIT_TS_MAX_CHARS = 128

# Wire outcomes of the owner-facing feed. The audit writer records
# ``result_status`` on tool rows (``ok`` / ``error``; ``ToolRegistry.execute``
# audits safety-guard, room-policy, scheduled-``ask_user`` and read-only
# refusals as ``error`` with ``error_type="prescreen"``, while the approval
# flow uses expired statuses). ``AuditLogger.log`` also accepts legacy
# ``blocked``/``refused``/``denied`` statuses. Anything unrecognised degrades
# to ``error`` -- never to ``ok``, so an unreadable status can not masquerade
# as a successful action.
_AUDIT_OUTCOME_BY_STATUS: dict[str, str] = {
    "ok": "ok",
    "success": "ok",
    "error": "error",
    "failed": "error",
    "blocked": "refused",
    "refused": "refused",
    "denied": "refused",
    "approval_expired": "approval_expired",
    "expired": "approval_expired",
}


def _read_workspace_audit_entries(log_path: Path) -> list[dict[str, Any]]:
    """Parse ``<workspace>/audit.jsonl`` chronologically, skipping bad lines.

    A missing/unreadable log is an empty feed (the workspace simply has no
    recorded activity yet), never an error. Lines that are not JSON objects
    are dropped so one corrupt row cannot hide every action around it.
    """
    try:
        raw = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    entries: list[dict[str, Any]] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            entries.append(cast("dict[str, Any]", parsed))
    return entries


def _redact_activity_snippet(value: str, *, limit: int = _AUDIT_SUMMARY_ARG_CHARS) -> str:
    """Single-line, secret-screened, length-capped snippet for the feed."""
    text = " ".join(str(value).split())
    text = redact_if_sensitive(text)
    if len(text) > limit:
        text = text[: max(0, limit - 3)].rstrip() + "..."
    return text


def _clean_activity_field(value: Any, *, limit: int) -> str:
    """Collapse an untrusted audit-log string into a bounded printable line.

    The log file is server-side data, but defence in depth: control characters
    (which would let a stored value forge a visual log line in a terminal
    renderer) and over-long values are neutralised before reaching a client.
    """
    text = " ".join(str(value).split())
    text = "".join(ch for ch in text if ch.isprintable() or ch in {" ", "\t"})
    text = text.strip()
    if len(text) > limit:
        text = text[: max(0, limit - 3)].rstrip() + "..."
    return text


def _audit_activity_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Project one raw audit row onto the owner-facing activity entry shape.

    Only the timestamp, kind, actor name, outcome and a redacted summary
    leave the process -- never raw argument or result payloads (MIT-122
    redaction discipline applies verbatim to the audit log: the writer's
    field-name screen misses free-text secrets in ``command``-style values,
    so the summary is put through :func:`redact_if_sensitive` as well).
    """
    if entry.get("event_type") == "llm_call":
        model = entry.get("model")
        model_text = (
            _clean_activity_field(model, limit=_AUDIT_TOOL_NAME_MAX_CHARS)
            if isinstance(model, str) and model.strip()
            else "model call"
        )
        summary = f"LLM call: {model_text}"
        tokens_in = entry.get("tokens_in")
        tokens_out = entry.get("tokens_out")
        if isinstance(tokens_in, (int, float)) and isinstance(tokens_out, (int, float)):
            summary += f" ({int(tokens_in)} in / {int(tokens_out)} out)"
        timestamp = entry.get("timestamp")
        return {
            "ts": (
                _clean_activity_field(timestamp, limit=_AUDIT_TS_MAX_CHARS)
                if isinstance(timestamp, str)
                else ""
            ),
            "kind": "llm",
            "tool": None,
            "outcome": "ok",
            "summary": " ".join(redact_if_sensitive(summary).split())[:400],
        }
    tool_name = entry.get("tool_name")
    tool = (
        _clean_activity_field(tool_name, limit=_AUDIT_TOOL_NAME_MAX_CHARS)
        if isinstance(tool_name, str) and tool_name.strip()
        else "tool"
    )
    error_type = entry.get("error_type")
    if isinstance(error_type, str) and error_type.casefold() == "prescreen":
        outcome = "refused"
    else:
        status = entry.get("result_status")
        outcome = _AUDIT_OUTCOME_BY_STATUS.get(
            status.casefold() if isinstance(status, str) else "", "error"
        )
    summary = f"Tool {tool}"
    arguments = entry.get("arguments")
    if isinstance(arguments, dict) and arguments:
        arguments_map = cast("dict[str, Any]", arguments)
        try:
            rendered = json.dumps(arguments_map, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            rendered = str(arguments_map)
        summary += f" {_redact_activity_snippet(rendered)}"
    error = entry.get("error")
    if isinstance(error, str) and error.strip():
        summary += f" -- {_redact_activity_snippet(error)}"
    timestamp = entry.get("timestamp")
    return {
        "ts": (
            _clean_activity_field(timestamp, limit=_AUDIT_TS_MAX_CHARS)
            if isinstance(timestamp, str)
            else ""
        ),
        "kind": "tool",
        "tool": tool,
        "outcome": outcome,
        "summary": " ".join(redact_if_sensitive(summary).split())[:400],
    }
