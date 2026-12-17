"""WebSocket server channel: nanobot acts as a WebSocket server and serves connected clients."""

from __future__ import annotations

import asyncio
import errno
import ipaddress
import json
import socket
import ssl
import uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Self, TypeGuard, cast
from urllib.parse import urlsplit, urlunsplit
from weakref import WeakSet

from pydantic import Field, PrivateAttr, field_validator, model_validator
from websockets.asyncio.server import Server, ServerConnection, serve, unix_serve
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request as WsRequest

from nanobot.agent.tools.room_policy import DENY_EVERYTHING_SCOPE
from nanobot.bus.events import (
    INBOUND_META_ROOM_SCOPE,
    OUTBOUND_META_AGENT_UI,
    InboundMessage,
    OutboundMessage,
)
from nanobot.bus.queue import MessageBus
from nanobot.channels.base import BaseChannel
from nanobot.channels.websocket.chat_inbox import ChatInboxStore
from nanobot.channels.websocket.message_ack import (
    AcceptedClientMessages,
    message_ack_fields,
)

# Ziggy-local (MIT-1010): shared rooms and the Work event stream.
from nanobot.channels.websocket.rooms import (
    RoomCredential,
    SharedRoomStore,
    room_scope_metadata,
)
from nanobot.channels.websocket.work_stream import WorkStreamHub
from nanobot.config.schema import Base
from nanobot.session.ask_ledger import ASK_USER_CALL_ID_OUTBOUND_META
from nanobot.session.webui_turns import (
    clear_websocket_turn_if_current,
    mark_websocket_turn_transcript_persistence_failed,
    websocket_turn_transcript_persistence_failed,
)
from nanobot.webui.gateway_services import GatewayServices
from nanobot.webui.http_utils import (
    issue_route_secret_matches as _issue_route_secret_matches,
)
from nanobot.webui.http_utils import (
    normalize_config_path as _normalize_config_path,
)
from nanobot.webui.http_utils import (
    parse_request_path as _parse_request_path,
)
from nanobot.webui.http_utils import (
    query_first as _query_first,
)
from nanobot.webui.inbound_commands import WebUICommandRouter
from nanobot.webui.metadata import (
    WEBSOCKET_TURN_OWNER_METADATA_KEY,
    WEBUI_TURN_METADATA_KEY,
)
from nanobot.webui.outbound_projection import WebUIOutboundProjector
from nanobot.webui.outbound_wire import (
    WebUIWirePayload,
    WebUIWirePersistence,
    encode_turn_model_updated,
    project_tool_events,
)
from nanobot.webui.session_identity import is_valid_webui_chat_id
from nanobot.webui.transcript import WEBUI_TRANSCRIPT_INCOMPLETE_KEY
from nanobot.webui.websocket_logging import websockets_server_logger

if TYPE_CHECKING:
    from nanobot.bus.outbound_events import ProgressEvent


def _append_buttons_as_text(text: str, buttons: list[list[str]]) -> str:
    """Numbered fallback rendering so button rows stay readable in plain text."""
    labels = [label for row in buttons for label in row if label]
    if not labels:
        return text
    fallback = "\n".join(f"{index}. {label}" for index, label in enumerate(labels, 1))
    return f"{text}\n\n{fallback}" if text else fallback


# Plain HTTP WebUI routes also run through websockets.process_request.
_WEBUI_HTTP_OPEN_TIMEOUT_S = 360.0
_LISTENER_CHECK_INTERVAL_S = 0.5
_LISTENER_STABLE_AFTER_S = 30.0
_LISTENER_RESTART_BACKOFF_S = (1.0, 2.0, 4.0, 8.0, 16.0, 30.0)

# Outbound delivery is isolated per connection.  A bounded queue keeps a slow
# or suspended terminal from retaining an unbounded stream in server memory.
_OUTBOUND_QUEUE_MAX_FRAMES = 256
_OUTBOUND_QUEUE_MAX_BYTES = 8 * 1024 * 1024
_OUTBOUND_SEND_TIMEOUT_S = 10.0
_OUTBOUND_CLOSE_TIMEOUT_S = 1.0

# A bind conflict or invalid address needs operator action and must not be
# retried forever. These errors can be caused by a transient local network
# interruption and are safe to retry at the channel boundary.
_RECOVERABLE_LISTENER_ERRNOS = {
    getattr(socket, name)
    for name in (
        "ECONNABORTED",
        "ECONNRESET",
        "EHOSTDOWN",
        "EHOSTUNREACH",
        "ENETDOWN",
        "ENETRESET",
        "ENETUNREACH",
        "ETIMEDOUT",
    )
    if hasattr(socket, name)
}
_RECOVERABLE_LISTENER_WINERRORS = {
    64,  # ERROR_NETNAME_DELETED / "The specified network name is no longer available."
    995,  # ERROR_OPERATION_ABORTED
    10050,  # WSAENETDOWN
    10052,  # WSAENETRESET
    10053,  # WSAECONNABORTED
    10054,  # WSAECONNRESET
    10060,  # WSAETIMEDOUT
    10065,  # WSAEHOSTUNREACH
}


_ROUTING_ASSERTION_HEADERS = frozenset(
    {
        "host",
        "forwarded",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
        "x-real-ip",
        "cf-connecting-ip",
    }
)


def _is_routing_assertion_header(value: str) -> bool:
    normalized = value.casefold()
    return normalized in _ROUTING_ASSERTION_HEADERS or normalized.startswith("x-forwarded-")


class TrustedProxyAuthConfig(Base):
    """Authentication assertions accepted from explicitly trusted proxy peers."""

    trusted_peer_cidrs: list[str] = Field(min_length=1)
    assertion_header: str = Field(min_length=1)
    _trusted_peer_networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = PrivateAttr(
        default=()
    )

    @field_validator("trusted_peer_cidrs")
    @classmethod
    def validate_trusted_peer_cidrs(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        for value in values:
            value = value.strip()
            try:
                network = ipaddress.ip_network(value, strict=False)
            except ValueError as exc:
                raise ValueError(f"invalid trusted proxy CIDR: {value!r}") from exc
            if network.prefixlen == 0:
                raise ValueError("universal trusted proxy CIDRs are not allowed")
            if isinstance(network, ipaddress.IPv6Network):
                mapped_start = ipaddress.IPv6Address("::ffff:0:0")
                mapped_end = ipaddress.IPv6Address("::ffff:ffff:ffff")
                if mapped_start in network and mapped_end in network:
                    raise ValueError("trusted proxy CIDRs must not cover all IPv4-mapped addresses")
            normalized.append(network.with_prefixlen)
        return normalized

    @field_validator("assertion_header")
    @classmethod
    def validate_assertion_header(cls, value: str) -> str:
        value = value.strip()
        if not value or any(char.isspace() or ord(char) < 0x21 for char in value):
            raise ValueError("assertion_header must be a valid HTTP header name")
        if _is_routing_assertion_header(value):
            raise ValueError(
                "assertion_header must identify a proxy-generated authentication assertion, "
                "not a routing or client metadata header"
            )
        return value

    @model_validator(mode="after")
    def compile_trusted_peer_networks(self) -> Self:
        self._trusted_peer_networks = tuple(
            ipaddress.ip_network(value, strict=False) for value in self.trusted_peer_cidrs
        )
        return self


class WebSocketConfig(Base):
    """WebSocket server channel configuration.

    Clients connect with URLs like ``ws://{host}:{port}{path}?client_id=...&token=...``.
    - ``client_id``: Used for ``allow_from`` authorization; if omitted, a value is generated and logged.
    - ``token``: If non-empty, the ``token`` query param may match this static secret; short-lived tokens
      from ``token_issue_path`` are also accepted.
    - ``token_issue_path``: If non-empty, **GET** (HTTP/1.1) to this path returns JSON
      ``{"token": "...", "expires_in": <seconds>}``; use ``?token=...`` when opening the WebSocket.
      Must differ from ``path`` (the WS upgrade path). If the client runs in the **same process** as
      nanobot and shares the asyncio loop, use a thread or async HTTP client for GET—do not call
      blocking ``urllib`` or synchronous ``httpx`` from inside a coroutine.
    - ``token_issue_secret``: If non-empty, token requests must send ``Authorization: Bearer <secret>`` or
      ``X-Nanobot-Auth: <secret>``.
    - ``public_ws_url``: Optional public WebSocket endpoint returned by WebUI bootstrap instead of
      deriving one from proxy request headers. Its path must match ``path``.
    - ``websocket_requires_token``: If True, the handshake must include a valid token (static or issued and not expired).
    - Each connection has its own session: a unique ``chat_id`` maps to the agent session internally.
    - ``media`` field in outbound messages contains local filesystem paths; remote clients need a
      shared filesystem or an HTTP file server to access these files.
    """

    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 8765
    unix_socket_path: str = ""
    path: str = "/"
    public_ws_url: str = ""
    token: str = ""
    token_issue_path: str = ""
    token_issue_secret: str = ""
    trusted_proxy_auth: TrustedProxyAuthConfig | None = None
    token_ttl_s: int = Field(default=300, ge=30, le=86_400)
    websocket_requires_token: bool = True
    allow_from: list[str] = Field(default_factory=lambda: ["*"])
    streaming: bool = True
    # Default 36 MB, upper 40 MB: supports up to 4 images at ~6 MB each after
    # client-side Worker normalization (see webui Composer). 4 × 6 MB × 1.37
    # (base64 overhead) + envelope framing stays under 36 MB; the 40 MB ceiling
    # leaves a small margin for sender slop without opening a DoS avenue.
    max_message_bytes: int = Field(default=37_748_736, ge=1024, le=41_943_040)
    # Ziggy-local (MIT-1010): nullable again. The fork these tenants run typed
    # these as ``float | None`` and provision_tenant.py writes
    # ``"pingIntervalS": null``; all four live config files on disk carry it.
    # 0.3.0 narrowing them to ``float`` makes every tenant config fail
    # validation at cutover. Both listeners accept None (``websockets``
    # ping_interval= and aiohttp heartbeat=), so widening is the cheap fix and
    # avoids a config migration.
    ping_interval_s: float | None = Field(default=20.0, ge=5.0, le=300.0)
    ping_timeout_s: float | None = Field(default=20.0, ge=5.0, le=300.0)
    ssl_certfile: str = ""
    ssl_keyfile: str = ""
    # Ziggy-local (MIT-1010): shared rooms. ``sharedRoomCollaborationEnabled``
    # gates room-v1 collaboration (proposals, connected reads, publication);
    # ``sharedRoomConnectorServer`` names the single MCP server the connected
    # read executor is bound to. Both are set by the Ziggy provisioner
    # (deploy/releases/editorial/configure.py).
    shared_room_collaboration_enabled: bool = False
    shared_room_connector_server: str = "ziggy-connectors"
    shared_rooms_enabled: bool = False
    # Listener implementation. ``websockets`` is upstream's and the default.
    # ``aiohttp`` is required for HTTP request bodies -- see
    # ``channels/websocket/transport.py`` -- and is selected automatically when
    # shared rooms are enabled.
    transport: Literal["websockets", "aiohttp"] = "websockets"

    @model_validator(mode="after")
    def shared_rooms_require_body_capable_transport(self) -> Self:
        """Shared rooms need POST bodies, which upstream's listener cannot read."""
        if (
            self.shared_rooms_enabled or self.shared_room_collaboration_enabled
        ) and self.transport != "aiohttp":
            self.transport = "aiohttp"
        return self

    @field_validator("unix_socket_path")
    @classmethod
    def unix_socket_path_format(cls, value: str) -> str:
        value = value.strip()
        if not value:
            return ""
        if "\x00" in value:
            raise ValueError("unix_socket_path must not contain NUL bytes")
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise ValueError("unix_socket_path must be an absolute path")
        return str(path)

    @field_validator("path")
    @classmethod
    def path_must_start_with_slash(cls, value: str) -> str:
        if not value.startswith("/"):
            raise ValueError('path must start with "/"')
        return _normalize_config_path(value)

    @field_validator("token_issue_path")
    @classmethod
    def token_issue_path_format(cls, value: str) -> str:
        value = value.strip()
        if not value:
            return ""
        if not value.startswith("/"):
            raise ValueError('token_issue_path must start with "/"')
        return _normalize_config_path(value)

    @field_validator("public_ws_url")
    @classmethod
    def public_ws_url_format(cls, value: str) -> str:
        value = value.strip()
        if not value:
            return ""
        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"ws", "wss"}
            or not parsed.netloc
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("public_ws_url must be an absolute ws:// or wss:// URL without credentials")
        return urlunsplit(
            (parsed.scheme, parsed.netloc, _normalize_config_path(parsed.path or "/"), "", "")
        )

    @model_validator(mode="after")
    def public_ws_url_matches_path(self) -> Self:
        if self.public_ws_url and urlsplit(self.public_ws_url).path != _normalize_config_path(self.path):
            raise ValueError("public_ws_url path must match path")
        return self

    @model_validator(mode="after")
    def token_issue_path_differs_from_ws_path(self) -> Self:
        if not self.token_issue_path:
            return self
        if _normalize_config_path(self.token_issue_path) == _normalize_config_path(self.path):
            raise ValueError("token_issue_path must differ from path (the WebSocket upgrade path)")
        return self

    @model_validator(mode="after")
    def wildcard_host_requires_auth(self) -> Self:
        if self.host not in ("0.0.0.0", "::"):
            return self
        if self.token.strip() or self.token_issue_secret.strip() or self.trusted_proxy_auth is not None:
            return self
        raise ValueError(
            "host is 0.0.0.0 (all interfaces) but neither token, token_issue_secret, "
            "nor trusted_proxy_auth is set — set one to prevent unauthenticated access"
        )


def _parse_inbound_payload(raw: str) -> str | None:
    """Parse a client frame into text; return None for empty or unrecognized content."""
    text = raw.strip()
    if not text:
        return None
    if text.startswith("{"):
        try:
            data = cast(object, json.loads(text))
        except json.JSONDecodeError:
            return text
        if isinstance(data, dict):
            payload = cast(dict[str, Any], data)
            for key in ("content", "text", "message"):
                value = payload.get(key)
                if isinstance(value, str) and value.strip():
                    return value
            return None
        return None
    return text


def _is_valid_chat_id(value: Any) -> TypeGuard[str]:  # pyright: ignore[reportUnusedFunction]
    return is_valid_webui_chat_id(value)


def _parse_envelope(raw: str) -> dict[str, Any] | None:
    """Return a typed envelope dict if the frame is a new-style JSON envelope, else None.

    A frame qualifies when it parses as a JSON object with a string ``type`` field.
    Legacy frames (plain text, or ``{"content": ...}`` without ``type``) return None;
    callers should fall back to :func:`_parse_inbound_payload` for those.
    """
    text = raw.strip()
    if not text.startswith("{"):
        return None
    try:
        data = cast(object, json.loads(text))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    envelope = cast(dict[str, Any], data)
    t = envelope.get("type")
    if not isinstance(t, str):
        return None
    return envelope


class _ListenerUnavailableError(OSError):
    """Raised when a previously bound listener loses its serving socket."""


@dataclass(slots=True)
class _OutboundFrame:
    raw: str
    utf8_bytes: int
    label: str


@dataclass(slots=True)
class _ConnectionOutbound:
    queue: asyncio.Queue[_OutboundFrame]
    buffered_bytes: int = 0
    writer: asyncio.Task[None] | None = None
    closing: bool = False


class WebSocketChannel(BaseChannel):
    """Run a local WebSocket server; forward text/JSON messages to the message bus."""

    name = "websocket"
    display_name = "WebSocket"

    def __init__(
        self,
        config: Any,
        bus: MessageBus,
        *,
        gateway: GatewayServices,
    ):
        if isinstance(config, dict):
            config = WebSocketConfig.model_validate(config)
        super().__init__(config, bus)
        self.config: WebSocketConfig = config
        # chat_id -> connections subscribed to it (fan-out target).
        self._subs: dict[str, set[ServerConnection]] = {}
        # connection -> chat_ids it is subscribed to (O(1) cleanup on disconnect).
        self._conn_chats: dict[ServerConnection, set[str]] = {}
        # connection -> default chat_id for legacy frames that omit routing.
        self._conn_default: dict[ServerConnection, str] = {}
        # Connections authenticated with a one-time token from /webui/bootstrap.
        self._webui_connections = gateway.endpoint.webui_connections
        self._stop_event: asyncio.Event | None = None
        self._server_task: asyncio.Task[None] | None = None
        self._server: Server | None = None
        self._connection_outbound: dict[ServerConnection, _ConnectionOutbound] = {}
        self._outbound_retire_tasks: set[asyncio.Task[None]] = set()
        self._retired_connections: WeakSet[ServerConnection] = WeakSet()

        self.gateway = gateway
        self._media = gateway.media
        self._transcripts = gateway.transcripts
        self._temporary_chats = gateway.temporary_chats
        self._session_projection = gateway.session_projection
        self._commands = WebUICommandRouter(self, gateway)
        self._webui_request_tasks = self._commands.request_tasks
        self._webui_request_operations = self._commands.request_operations
        self._webui_request_locks = self._commands.request_locks
        self._outbound = WebUIOutboundProjector(self, self._session_projection)

        self._stream_text_buffers: dict[tuple[str, str], list[str]] = {}
        # Wire fields (no text) of the newest chunk of each open answer stream,
        # kept only while the stream is open so a late subscriber can be handed
        # the text so far. ``None`` marks a stream whose earlier text is already
        # a transcript record (a ``merge_next`` boundary): never replayed.
        self._open_stream_frames: dict[tuple[str, str], dict[str, Any] | None] = {}
        # Ziggy-local (MIT-1404): the text of the last final (non-resuming)
        # stream_end recorded per chat for a turn that asked for an explicit
        # final message. That message repeats the streamed reply on the wire;
        # recording it again would replay as a second assistant bubble.
        self._explicit_final_stream_text: dict[str, str] = {}
        self._reasoning_text_buffers: dict[tuple[str, str], list[str]] = {}

        # -- Owner-chat message.ack (Ziggy-local, MIT-1402) -----------------
        # The durable inbox is the client_message_id dedupe boundary and
        # survives a restart; the LRU stands in only without a workspace.
        # Opened on first use so a channel that never sees an id touches no disk.
        self._chat_inbox: ChatInboxStore | None = None
        self.accepted_client_messages = AcceptedClientMessages()

        # -- Shared rooms (Ziggy-local, MIT-1010) ---------------------------
        # The store owns room credentials and liveness; the router owns the
        # /auth/shared-room* control plane and the room-scoped session read.
        # Both are absent unless shared rooms are configured, so a runtime
        # without them keeps exactly upstream's route table and handshake.
        self.rooms: SharedRoomStore | None = None
        self.connected_room_executor: Any | None = None

        # -- Work event stream (Ziggy-local, MIT-1010) -----------------------
        # The hub owns the task->subscriber table and the work.* frames; the
        # router owns /api/work*. Both sit on the WorkStore the agent loop
        # already writes, so nothing here duplicates task state.
        # The store is the same SQLite file the agent loop writes; it is opened
        # here rather than threaded through GatewayServices, matching how
        # ``room_work_store`` resolves its own store from the workspace.
        self.work: WorkStreamHub | None = None
        if gateway.session_manager is not None:
            from nanobot.webui.work_http import WorkRouter
            from nanobot.work.store import WorkStore

            self.work = WorkStreamHub(
                transport=self,
                # The agent loop's store owns the restart sweep; this one is a
                # reader of the same file and must not run it.
                store=WorkStore(
                    gateway.session_manager.workspace,
                    reconcile_on_open=False,
                ),
                bus=bus,
            )
            # MIT-1827: resolve Work skills through the gateway's loader so a
            # skill the tenant disabled is an unknown skill, not an unscoped
            # run. Kept as a startup snapshot only as a fallback; the
            # ``skills_loader`` property rebuilds from the live disabled set
            # on every access, so a skill disabled mid-run is unknown to the
            # next ``work.create`` (PR review round two).
            self._work_skills_loader = self._build_skills_loader(gateway)
            gateway.http.work = WorkRouter(
                hub=self.work,
                # Owner API token only -- deliberately not
                # ``gateway.http.check_api_token``, which also accepts any
                # trusted-proxy request. A room guest proxied through
                # ziggy-control would satisfy that shortcut, and Work rows span
                # sessions, so it would be a cross-session read channel.
                check_api_token=gateway.http.tokens.check_api_token,
            )
        if (
            self.config.shared_rooms_enabled
            or self.config.shared_room_collaboration_enabled
        ) and gateway.session_manager is not None:
            from nanobot.webui.shared_rooms_http import SharedRoomRouter

            self.rooms = SharedRoomStore(
                gateway.session_manager,
                token_ttl_s=self.config.token_ttl_s,
            )
            gateway.http.shared_rooms = SharedRoomRouter(
                config=self.config,
                sessions=gateway.session_manager,
                store=self.rooms,
                channel=self,
            )
            # The listener calls the *endpoint's* handshake, not this class's,
            # so the room-token check has to be injected there. Without this a
            # guest presenting a valid nbrt_ token is simply 401'd and shared
            # rooms never work at all.
            gateway.endpoint.room_token_consumer = self.rooms.consume_ws_token

    # -- Subscription bookkeeping -------------------------------------------

    def webui_subscribers(self, chat_id: str) -> tuple[ServerConnection, ...]:
        """Return a stable snapshot of one chat's transport subscribers."""
        return tuple(self._subs.get(chat_id, ()))

    def webui_connection_chats(self, connection: ServerConnection) -> tuple[str, ...]:
        return tuple(self._conn_chats.get(connection, ()))

    def webui_attach(
        self,
        connection: ServerConnection,
        chat_id: str,
        *,
        replay_open_stream: bool = False,
    ) -> None:
        newly_subscribed = self._attach(connection, chat_id)
        if replay_open_stream and newly_subscribed:
            # Same event-loop step as the subscription: every chunk is either
            # in this replay or delivered live after it, never both or neither.
            self._replay_open_streams(connection, chat_id)

    def webui_detach(self, connection: ServerConnection, chat_id: str) -> None:
        self._detach(connection, chat_id)

    def webui_clear_connection_default(self, connection: ServerConnection) -> None:
        self._conn_default.pop(connection, None)

    def webui_clear_stream_buffers(self, chat_id: str) -> None:
        self._clear_stream_buffers(chat_id)

    async def webui_hydrate(self, chat_id: str) -> None:
        await self._hydrate_after_subscribe(chat_id)

    async def webui_send_event(
        self,
        connection: ServerConnection,
        event: str,
        **fields: Any,
    ) -> None:
        await self._send_event(connection, event, **fields)

    async def webui_send_raw(
        self,
        connection: ServerConnection,
        raw: str,
        *,
        label: str = "",
    ) -> None:
        await self._safe_send_to(connection, raw, label=label)

    async def webui_dispatch_message(
        self,
        *,
        sender_id: str,
        chat_id: str,
        content: str,
        media: list[str] | None,
        metadata: dict[str, Any],
        is_dm: bool,
        session_key: str | None,
        require_existing_session: bool,
    ) -> None:
        await self._handle_message(
            sender_id=sender_id,
            chat_id=chat_id,
            content=content,
            media=media,
            metadata=metadata,
            is_dm=is_dm,
            session_key=session_key,
            require_existing_session=require_existing_session,
        )

    @property
    def chat_inbox(self) -> ChatInboxStore | None:
        """Durable ``client_message_id`` ledger; ``None`` without a workspace."""
        if self._chat_inbox is None and self.gateway.session_manager is not None:
            self._chat_inbox = ChatInboxStore(self.gateway.session_manager.workspace)
        return self._chat_inbox

    async def _recover_chat_inbox(self) -> None:
        """Re-publish durable owner messages acked ``accepted`` but never turned.

        Production parity (``websocket.py::_recover_chat_inbox`` on
        ``feat/shared-rooms``, called from ``start()`` before accepting
        sockets): the agent loop marks a receipt processed when its turn
        completes, so anything still recoverable at start-up lost its turn to
        the restart. Claiming before publishing marks the entry in-flight so a
        concurrent claim (e.g. a client resend) cannot recover it twice.
        """
        inbox = self.chat_inbox
        if inbox is None:
            return
        records = await inbox.recoverable()
        recovered = 0
        for record in records:
            if record.state in {"stored", "retry_wait"}:
                claim = (
                    inbox.claim_for_enqueue
                    if record.state == "stored"
                    else inbox.claim_retry_for_enqueue
                )
                if not await claim(record.message.chat_id, record.client_message_id):
                    continue
            try:
                await self.bus.publish_inbound(record.message)
            except Exception:
                await inbox.release_enqueue_claim(
                    record.message.chat_id,
                    record.client_message_id,
                )
                raise
            recovered += 1
        if recovered:
            self.logger.info("Recovered {} durable WebSocket message(s)", recovered)

    async def webui_prepare_message(
        self,
        *,
        sender_id: str,
        chat_id: str,
        content: str,
        media: list[str] | None,
        metadata: dict[str, Any],
        is_dm: bool,
        session_key: str | None,
        require_existing_session: bool,
    ) -> InboundMessage | None:
        """Authorize and sanitize like ``webui_dispatch_message``, unpublished."""
        return await self._prepare_message(
            sender_id=sender_id,
            chat_id=chat_id,
            content=content,
            media=media,
            metadata=metadata,
            is_dm=is_dm,
            session_key=session_key,
            require_existing_session=require_existing_session,
        )

    async def webui_publish_message(self, msg: InboundMessage) -> None:
        await self.bus.publish_inbound(msg)

    async def send_message_ack(
        self,
        connection: ServerConnection,
        *,
        chat_id: str,
        client_message_id: str,
        status: str,
        detail: str | None = None,
    ) -> None:
        await self._send_event(
            connection,
            "message.ack",
            **message_ack_fields(
                chat_id=chat_id,
                client_message_id=client_message_id,
                status=status,
                detail=detail,
            ),
        )

    def _attach(self, connection: ServerConnection, chat_id: str) -> bool:
        """Idempotently subscribe *connection* to *chat_id*.

        Returns whether this call added the subscription.
        """
        if not self._register_connection_outbound(connection):
            return False
        subscribers = self._subs.setdefault(chat_id, set())
        if connection in subscribers:
            return False
        subscribers.add(connection)
        self._conn_chats.setdefault(connection, set()).add(chat_id)
        return True

    def _replay_open_streams(self, connection: ServerConnection, chat_id: str) -> None:
        """Queue the text so far of *chat_id*'s open answer streams for one subscriber.

        The text of an open stream segment is in no transcript record yet, so a
        client that attaches in the middle of one cannot get it from history.
        Each open stream is sent as one ``delta`` marked ``replay`` whose text is
        everything streamed on that ``stream_id`` so far. It carries the turn
        fields of the newest chunk it includes and takes no sequence number.
        """
        for key, frame in tuple(self._open_stream_frames.items()):
            if key[0] != chat_id or frame is None:
                continue
            text = "".join(self._stream_text_buffers.get(key, ()))
            if not text:
                continue
            raw = json.dumps({**frame, "text": text, "replay": True}, ensure_ascii=False)
            self._queue_frame(connection, raw, label=" stream replay ", optional=True)

    def _register_connection_outbound(self, connection: ServerConnection) -> bool:
        if connection in self._retired_connections:
            return False
        self._connection_outbound.setdefault(
            connection,
            _ConnectionOutbound(asyncio.Queue(maxsize=_OUTBOUND_QUEUE_MAX_FRAMES)),
        )
        return True

    def _detach(self, connection: ServerConnection, chat_id: str) -> None:
        chats = self._conn_chats.get(connection)
        if chats is not None:
            chats.discard(chat_id)
            if not chats:
                self._conn_chats.pop(connection, None)
        subscribers = self._subs.get(chat_id)
        if subscribers is not None:
            subscribers.discard(connection)
            if not subscribers:
                self._subs.pop(chat_id, None)

    def _clear_stream_buffers(self, chat_id: str) -> None:
        for key in tuple(self._stream_text_buffers):
            if key[0] == chat_id:
                self._stream_text_buffers.pop(key, None)
        for key in tuple(self._open_stream_frames):
            if key[0] == chat_id:
                self._open_stream_frames.pop(key, None)
        for key in tuple(self._reasoning_text_buffers):
            if key[0] == chat_id:
                self._reasoning_text_buffers.pop(key, None)

    def _clear_all_stream_buffers(self) -> None:
        """Drop the text of every stream still open, in every chat.

        A stopped channel delivers no ``stream_end`` or ``turn_end`` for the
        turns it interrupts, so nothing else would free their text, and a
        later subscriber on the same channel object must not be handed it.
        """
        self._stream_text_buffers.clear()
        self._open_stream_frames.clear()
        self._reasoning_text_buffers.clear()

    async def _cleanup_connection(self, connection: ServerConnection) -> None:
        """Remove *connection* from every subscription set; safe to call multiple times."""
        self._retired_connections.add(connection)
        state = self._connection_outbound.get(connection)
        if state is not None:
            state.closing = True
            await self._stop_connection_writer(state)
        try:
            await self._commands.cleanup_connection(connection)
        finally:
            chats_before_detach = tuple(self._conn_chats.get(connection, ()))
            for chat_id in chats_before_detach:
                self._detach(connection, chat_id)
            self._conn_default.pop(connection, None)
            if self.rooms is not None:
                room_chats = [
                    chat_id
                    for chat_id in chats_before_detach
                    if self.rooms.is_collaborative(chat_id)
                ]
                self.rooms.forget_connection(connection)
                if room_chats:
                    from nanobot.channels.websocket.room_editorial import (
                        broadcast_room_presence,
                    )

                    for chat_id in room_chats:
                        # The roster must shrink when a participant leaves.
                        with suppress(Exception):
                            await broadcast_room_presence(self, chat_id)
            if self.work is not None:
                self.work.detach_connection(connection)
            self.gateway.endpoint.discard_connection(connection)
            if self._connection_outbound.get(connection) is state:
                self._connection_outbound.pop(connection, None)

    async def _hydrate_after_subscribe(self, chat_id: str) -> None:
        """Replay persisted or actively running per-chat state after subscribe."""
        await self._outbound.hydrate(chat_id)

    async def _send_event(
        self,
        connection: ServerConnection,
        event: str,
        **fields: Any,
    ) -> None:
        """Send a control event (attached, error, ...) to a single connection."""
        payload: dict[str, Any] = {"event": event}
        payload.update(fields)
        raw = json.dumps(payload, ensure_ascii=False)
        await self._safe_send_to(connection, raw, label=f" {event} ")

    @classmethod
    def default_config(cls) -> dict[str, Any]:
        return WebSocketConfig().model_dump(by_alias=True)

    def _build_ssl_context(self) -> ssl.SSLContext | None:
        cert = self.config.ssl_certfile.strip()
        key = self.config.ssl_keyfile.strip()
        if not cert and not key:
            return None
        if not cert or not key:
            raise ValueError(
                "ssl_certfile and ssl_keyfile must both be set for WSS, or both left empty"
            )
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(certfile=cert, keyfile=key)
        return ctx

    # -- HTTP dispatch ------------------------------------------------------

    async def _dispatch_http(self, connection: ServerConnection, request: WsRequest) -> Any:
        """Compatibility proxy for the externally composed gateway endpoint."""
        return await self.gateway.endpoint.process_request(
            connection,
            request,
            is_allowed=self.is_allowed,
        )

    def _authorize_websocket_handshake(
        self,
        connection: ServerConnection,
        query: dict[str, list[str]],
        headers: Any = None,
    ) -> Any:
        """Compatibility proxy for handshake tests and integrations.

        The room-token check lives on the endpoint
        (``WebUIGatewayEndpoint.room_token_consumer``), because that is what the
        listener actually calls; this proxy must not duplicate it or the two
        could drift.
        """
        return self.gateway.endpoint.authorize_websocket_handshake(
            connection,
            query,
            headers,
        )

    def check_api_token(self, request: Any) -> bool:
        """Expose the HTTP handler's API-token check to the aiohttp transport."""
        return self.gateway.http.check_api_token(request)

    def check_issue_route_secret(self, request: Any) -> bool:
        """Pre-buffer gate for ``/auth/*`` bodies (Ziggy-local, MIT-1010).

        The room control-plane handlers check this themselves, but only after
        the body has been read. Running the same constant-time compare before
        ``request.read()`` keeps an unauthenticated caller from making the
        gateway buffer ``max_message_bytes`` per in-flight request. Fails
        closed when no secret is configured, matching the handlers' own 503.
        """
        secret = self.config.token_issue_secret.strip()
        if not secret:
            return False
        return _issue_route_secret_matches(getattr(request, "headers", {}), secret)

    # -- Work event stream (Ziggy-local, MIT-1010) --------------------------

    @property
    def runtime_model_name(self) -> str:
        """Model name stamped on a task the Work app creates over the socket."""
        from nanobot.webui.ws_http import _resolve_bootstrap_model_name

        return _resolve_bootstrap_model_name(self.gateway.http.runtime_model_name)

    async def broadcast_work_event(self, event: Any) -> None:
        """Fan a Work event out to its subscribers; a no-op without a store."""
        if self.work is not None:
            await self.work.broadcast_event(event)

    def store_work_attachments(self, media: list[Any]) -> tuple[list[str], str | None]:
        """Persist ``work.create`` attachments through the WebUI ingress path."""
        return self._media.store_inbound_attachments(media)

    # -- Shared rooms -------------------------------------------------------

    def room_credential(self, connection: Any) -> RoomCredential | None:
        """The room credential bound to *connection*, if it is a guest socket."""
        if self.rooms is None:
            return None
        return self.rooms.connection_credential(connection)

    def effective_room_credential(self, connection: Any, chat_id: str) -> RoomCredential | None:
        """Guest credential if present, else the owner's implicit room credential.

        The owner fallback is deliberately *not* narrowed to trusted-WebUI
        sockets. A nanobot runtime is single-tenant: any connection that
        completed the handshake without a room credential holds a tenant
        credential, and the tenant is the owner. Gating on
        ``is_webui_connection`` would instead break the owner, because
        ``/auth/token`` -- the route ziggy-control and the iOS app use -- issues
        ``audience="client"`` and only ``/webui/bootstrap`` issues ``"webui"``
        (``webui/ws_http.py``). The owner would silently lose their own room.

        The fallback is safe because an owner credential only ever authorizes
        the room named by ``chat_id``, which the caller already resolved.
        """
        if self.rooms is None:
            return None
        return self.rooms.connection_credential(connection) or self.rooms.owner_credential(
            chat_id
        )

    def room_turn_metadata(self, connection: Any, chat_id: str) -> dict[str, Any]:
        """Metadata every inbound frame in a room must carry.

        Empty **only** when this is genuinely not a room turn. Inside a room it
        carries ``shared_room`` (which the agent loop reads) and
        ``INBOUND_META_ROOM_SCOPE`` (which ``ToolRegistry.prepare_call`` gates
        on), minted from a validated credential and never copied from the
        client envelope.

        A room whose authority cannot be established -- revoked, expired, or
        whose session metadata will not read -- returns a deny-everything scope
        rather than ``{}``. Returning ``{}`` there was a fail-open: no scope
        means no gate, so an expiring room briefly handed a guest an
        unrestricted turn.
        """
        if self.rooms is None:
            return {}
        if self.rooms.is_revoked(connection):
            return self._denied_room_metadata()
        guest = self.rooms.connection_credential(connection)
        if guest is not None and guest.chat_id != chat_id:
            # A guest addressing someone else's room: deny, never fall through
            # to the owner fallback below.
            return self._denied_room_metadata()
        if guest is None and not self.rooms.is_shared_room(chat_id):
            return {}
        if not self.rooms.is_active(chat_id):
            return self._denied_room_metadata()
        credential = self.effective_room_credential(connection, chat_id)
        if credential is None or credential.chat_id != chat_id:
            return self._denied_room_metadata()
        return room_scope_metadata(credential)

    @staticmethod
    def _denied_room_metadata() -> dict[str, Any]:
        """A room turn whose authority could not be established."""
        return {
            "shared_room": True,
            INBOUND_META_ROOM_SCOPE: dict(DENY_EVERYTHING_SCOPE),
        }

    async def forget_room_connection(self, connection: Any) -> None:
        """Drop a revoked room connection from every subscription set."""
        if self.rooms is not None:
            self.rooms.forget_connection(connection)
        await self._cleanup_connection(connection)

    def room_work_store(self) -> Any:
        from nanobot.channels.websocket.room_work import RoomWorkStore

        return RoomWorkStore(self.gateway.session_manager.workspace)

    # -- Work skill resolution (MIT-1827) -----------------------------------

    def _build_skills_loader(self, gateway: Any) -> Any:
        """The loader Work skill resolution uses, honoring disabled skills.

        Returns the gateway's live ``skills_loader`` when it has one, and a
        loader built from the same disabled set otherwise; ``None`` only for
        a transport without a session manager, where
        :meth:`WorkStreamHub._skills` falls back to a fresh loader.
        """
        loader = getattr(gateway.http, "skills_loader", None)
        if loader is not None:
            return loader
        if gateway.session_manager is None:
            return None
        from nanobot.agent.skills import SkillsLoader

        return SkillsLoader(
            gateway.session_manager.workspace,
            disabled_skills=set(getattr(gateway.http, "disabled_skills", None) or ()),
        )

    @property
    def skills_loader(self) -> Any:
        """The disabled-skills-aware loader Work turn metadata is built with.

        Read on every access rather than cached at startup (PR review round
        two, MIT-1827): the gateway's own ``skills_loader`` property rebuilds
        from the live ``disabled_skills`` set on each read, and the fallback
        built here must track that set too -- a skill disabled after startup
        has to be unknown to the next ``work.create``, not frozen at the
        snapshot this channel was constructed with.
        """
        loader = self._build_skills_loader(self.gateway)
        if loader is not None:
            return loader
        return self._work_skills_loader

    async def handle_room_editorial(
        self,
        action: str,
        *,
        room_id: str,
        chat_id: str,
        body: dict[str, Any],
    ) -> Any:
        from nanobot.channels.websocket.room_editorial import handle_room_editorial

        return await handle_room_editorial(
            self,
            action,
            room_id=room_id,
            chat_id=chat_id,
            body=body,
        )

    async def broadcast_room_event(self, chat_id: str, event: str, **fields: Any) -> None:
        for connection in self.webui_subscribers(chat_id):
            await self._send_event(connection, event, chat_id=chat_id, **fields)

    # -- Server lifecycle and connection ingress ---------------------------

    @staticmethod
    def _socket_is_accepting(sock: socket.socket) -> bool:
        """Return whether a bound socket still advertises a listen capability.

        ``SO_ACCEPTCONN`` is not portable: macOS/BSD raise ``OSError`` with
        ``ENOPROTOOPT`` ("Protocol not available") for this option even on a
        perfectly healthy listening socket. Treating that as "not serving"
        makes the listener look permanently degraded, so the caller retries
        forever and the channel never reaches a ready state. When the option
        is unavailable we fall back to the file-descriptor liveness check.
        """
        if sock.fileno() < 0:
            return False
        try:
            return bool(sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN))
        except OSError as exc:
            if exc.errno in (errno.ENOPROTOOPT, errno.EOPNOTSUPP):
                return True
            raise

    @classmethod
    def _listener_is_serving(cls, server: Server) -> bool:
        """Return whether every bound socket still has a live listen capability."""
        try:
            sockets = server.sockets
            return bool(sockets) and server.is_serving() and all(
                cls._socket_is_accepting(sock) for sock in sockets
            )
        except OSError:
            return False

    @staticmethod
    def _is_recoverable_listener_error(error: Exception, *, was_serving: bool) -> bool:
        if isinstance(error, _ListenerUnavailableError):
            return True
        if not isinstance(error, OSError):
            return False
        if was_serving:
            return True
        winerror = getattr(error, "winerror", None)
        return (
            error.errno in _RECOVERABLE_LISTENER_ERRNOS
            or winerror in _RECOVERABLE_LISTENER_WINERRORS
        )

    async def _wait_for_listener_loss(self, server: Server) -> None:
        """Wait for shutdown or raise when the serving socket disappears."""
        assert self._stop_event is not None
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=_LISTENER_CHECK_INTERVAL_S,
                )
            except TimeoutError:
                if not self._listener_is_serving(server):
                    raise _ListenerUnavailableError(
                        "WebSocket listener is no longer accepting connections"
                    )

    async def _close_server(self, server: Server, socket_path: str) -> None:
        server.close()
        try:
            await server.wait_closed()
        except OSError as exc:
            self.logger.warning("WebSocket server close failed: {}", exc)
        if socket_path:
            with suppress(FileNotFoundError):
                Path(socket_path).unlink()

    def _log_listener_ready(self, scheme: str) -> None:
        self.logger.info(
            "WebSocket server listening on {}",
            (
                f"unix:{self.config.unix_socket_path}{self.config.path}"
                if self.config.unix_socket_path
                else f"{scheme}://{self.config.host}:{self.config.port}{self.config.path}"
            ),
        )
        if self.config.token_issue_path:
            self.logger.info(
                "WebSocket token issue route: {}",
                (
                    f"unix:{self.config.unix_socket_path}"
                    f"{_normalize_config_path(self.config.token_issue_path)}"
                    if self.config.unix_socket_path
                    else (
                        f"{scheme}://{self.config.host}:{self.config.port}"
                        f"{_normalize_config_path(self.config.token_issue_path)}"
                    )
                ),
            )

    async def start(self) -> None:
        from nanobot.utils.logging_bridge import redirect_lib_logging

        redirect_lib_logging("websockets", level="WARNING")
        ws_logger = websockets_server_logger()

        stop_event = asyncio.Event()
        self._stop_event = stop_event

        await self._recover_chat_inbox()

        ssl_context = self._build_ssl_context()
        scheme = "wss" if ssl_context else "ws"

        async def process_request(
            connection: ServerConnection,
            request: WsRequest,
        ) -> Any:
            return await self._dispatch_http(connection, request)

        async def handler(connection: ServerConnection) -> None:
            await self._connection_loop(connection)

        if self.config.transport == "aiohttp":
            # Ziggy-local (MIT-1010): shared rooms need HTTP request bodies,
            # which upstream's listener cannot read. See transport.py.
            from nanobot.channels.websocket.transport import run_channel_server

            self._running = True
            self._log_listener_ready(scheme)

            async def aiohttp_runner() -> None:
                await run_channel_server(
                    self,
                    host=self.config.host,
                    port=self.config.port,
                    max_message_bytes=self.config.max_message_bytes,
                    ping_interval_s=self.config.ping_interval_s,
                    ssl_context=ssl_context,
                    stop_event=stop_event,
                    unix_socket_path=self.config.unix_socket_path,
                )

            task = asyncio.create_task(aiohttp_runner())
            self._server_task = task
            try:
                await task
            finally:
                self._running = False
                if self._server_task is task:
                    self._server_task = None
            return

        async def runner() -> None:
            socket_path = self.config.unix_socket_path
            failures = 0
            while not stop_event.is_set():
                server: Server | None = None
                was_serving = False
                started_at = 0.0
                try:
                    if socket_path:
                        path_obj = Path(socket_path)
                        path_obj.parent.mkdir(parents=True, exist_ok=True)
                        with suppress(FileNotFoundError):
                            path_obj.unlink()
                        server = await unix_serve(
                            handler,
                            socket_path,
                            process_request=process_request,
                            open_timeout=_WEBUI_HTTP_OPEN_TIMEOUT_S,
                            max_size=self.config.max_message_bytes,
                            ping_interval=self.config.ping_interval_s,
                            ping_timeout=self.config.ping_timeout_s,
                            logger=ws_logger,
                        )
                        with suppress(OSError):
                            path_obj.chmod(0o600)
                    else:
                        server = await serve(
                            handler,
                            self.config.host,
                            self.config.port,
                            process_request=process_request,
                            open_timeout=_WEBUI_HTTP_OPEN_TIMEOUT_S,
                            max_size=self.config.max_message_bytes,
                            ping_interval=self.config.ping_interval_s,
                            ping_timeout=self.config.ping_timeout_s,
                            ssl=ssl_context,
                            logger=ws_logger,
                        )

                    self._server = server
                    was_serving = True
                    if not self._listener_is_serving(server):
                        raise _ListenerUnavailableError(
                            "WebSocket listener did not enter a serving state"
                        )
                    self._running = True
                    started_at = asyncio.get_running_loop().time()
                    self._log_listener_ready(scheme)
                    await self._wait_for_listener_loss(server)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._running = False
                    if not self._is_recoverable_listener_error(
                        exc,
                        was_serving=was_serving,
                    ):
                        raise
                    uptime = (
                        asyncio.get_running_loop().time() - started_at
                        if started_at
                        else 0.0
                    )
                    if uptime >= _LISTENER_STABLE_AFTER_S:
                        failures = 0
                    delay = _LISTENER_RESTART_BACKOFF_S[
                        min(failures, len(_LISTENER_RESTART_BACKOFF_S) - 1)
                    ]
                    failures += 1
                    self.logger.warning(
                        "WebSocket listener failed ({}: {}); retrying in {:.1f}s",
                        type(exc).__name__,
                        exc,
                        delay,
                    )
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=delay)
                    except TimeoutError:
                        pass
                finally:
                    self._running = False
                    if server is not None:
                        await self._close_server(server, socket_path)
                    if self._server is server:
                        self._server = None

        task = asyncio.create_task(runner())
        self._server_task = task
        try:
            await task
        finally:
            self._running = False
            if self._server_task is task:
                self._server_task = None

    async def _connection_loop(self, connection: ServerConnection) -> None:
        self._retired_connections.discard(connection)
        request = connection.request
        path_part = request.path if request else "/"
        _, query = _parse_request_path(path_part)
        client_id_raw = _query_first(query, "client_id")
        client_id = client_id_raw.strip() if client_id_raw else ""
        if not client_id:
            client_id = f"anon-{uuid.uuid4().hex[:12]}"
        elif len(client_id) > 128:
            self.logger.warning("client_id too long ({} chars), truncating", len(client_id))
            client_id = client_id[:128]

        # Ziggy-local (MIT-1010): a guest socket opens straight into its room
        # rather than a fresh chat, so the `ready` frame names the room and the
        # client needs no separate attach.
        guest_credential = self.room_credential(connection)
        default_chat_id = (
            guest_credential.chat_id if guest_credential is not None else str(uuid.uuid4())
        )

        try:
            await connection.send(
                json.dumps(
                    {
                        "event": "ready",
                        "chat_id": default_chat_id,
                        "client_id": client_id,
                        **({"terminal": {
                            "protocolVersion": 1, "gatewayId": self.gateway.tokens.instance_id,
                        }} if _query_first(query, "terminal_protocol") == "1" else {}),
                    },
                    ensure_ascii=False,
                )
            )
            # Register only after ready is successfully sent to avoid out-of-order sends
            self._conn_default[connection] = default_chat_id
            self._attach(connection, default_chat_id)
            await self._hydrate_after_subscribe(default_chat_id)

            async for raw in connection:
                if isinstance(raw, bytes):
                    try:
                        raw = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        self.logger.warning("ignoring non-utf8 binary frame")
                        continue

                envelope = _parse_envelope(raw)
                if envelope is not None:
                    await self._dispatch_envelope(connection, client_id, envelope)
                    continue

                content = _parse_inbound_payload(raw)
                if content is None:
                    continue
                # Ziggy-local (MIT-1010). The legacy untyped-frame path below
                # dispatches straight to BaseChannel._handle_message with a
                # fresh chat_id and hand-built metadata -- it never consults the
                # connection's room credential, so it carries no
                # INBOUND_META_ROOM_SCOPE and every room-denied tool would be
                # allowed. A guest could therefore drive a fully unrestricted
                # turn simply by omitting "type" from its frame. Room
                # connections speak envelopes only.
                if guest_credential is not None:
                    await self._send_event(
                        connection,
                        "error",
                        chat_id=guest_credential.chat_id,
                        detail="shared room connections must send typed envelopes",
                    )
                    continue
                # WebSocket already authenticates at handshake time (token),
                # so pairing is not applicable. Treat as non-DM to avoid
                # sending pairing codes to an already-authenticated client.
                await self._commands.dispatch_legacy_message(
                    connection, client_id, default_chat_id, content,
                )
        except Exception as e:
            self.logger.debug("connection ended: {}", e)
        finally:
            await self._cleanup_connection(connection)

    # -- Inbound WebSocket envelopes ---------------------------------------

    async def _dispatch_envelope(
        self,
        connection: ServerConnection,
        client_id: str,
        envelope: dict[str, Any],
    ) -> None:
        """Delegate one typed envelope to the WebUI application router."""
        await self._dispatch_active_envelope(connection, client_id, envelope)

    async def _dispatch_active_envelope(
        self,
        connection: ServerConnection,
        client_id: str,
        envelope: dict[str, Any],
    ) -> None:
        if not self._register_connection_outbound(connection):
            return
        await self._commands.dispatch(connection, client_id, envelope)

    def _prune_webui_request_operations(self) -> None:
        """Compatibility hook for request-cache boundary tests."""
        self._commands.prune_request_operations()

    # -- Outbound WebSocket events -----------------------------------------

    async def stop(self) -> None:
        server_task = self._server_task
        if (
            not self._running
            and server_task is None
            and not self._connection_outbound
            and not self._outbound_retire_tasks
        ):
            self._clear_all_stream_buffers()
            return
        self._running = False
        if self._stop_event:
            self._stop_event.set()
        for connection in tuple(self._connection_outbound):
            await self._cleanup_connection(connection)
        if server_task:
            try:
                await server_task
            except asyncio.CancelledError:
                current_task = asyncio.current_task()
                if current_task is not None and current_task.cancelling():
                    raise
                self.logger.debug("server task was already cancelled during shutdown")
            except Exception as e:
                self.logger.warning("server task error during shutdown: {}", e)
            if self._server_task is server_task:
                self._server_task = None
        retire_tasks = tuple(self._outbound_retire_tasks)
        if retire_tasks:
            await asyncio.gather(*retire_tasks, return_exceptions=True)
        await self._commands.close()
        self._subs.clear()
        self._conn_chats.clear()
        self._conn_default.clear()
        self._clear_all_stream_buffers()
        if self.work is not None:
            self.work.clear()

    @staticmethod
    async def _stop_connection_writer(state: _ConnectionOutbound) -> None:
        task = state.writer
        current = asyncio.current_task()
        if task is not None and task is not current and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        while True:
            try:
                state.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        state.buffered_bytes = 0

    def _start_connection_writer(
        self,
        connection: ServerConnection,
        state: _ConnectionOutbound,
    ) -> None:
        if state.closing or (state.writer is not None and not state.writer.done()):
            return
        state.writer = asyncio.create_task(
            self._drain_connection_outbound(connection, state),
            name=f"websocket-outbound-{id(connection):x}",
        )

    async def _drain_connection_outbound(
        self,
        connection: ServerConnection,
        state: _ConnectionOutbound,
    ) -> None:
        current = asyncio.current_task()
        try:
            while not state.closing:
                try:
                    frame = state.queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                try:
                    async with asyncio.timeout(_OUTBOUND_SEND_TIMEOUT_S):
                        await connection.send(frame.raw)
                except asyncio.CancelledError:
                    raise
                except TimeoutError:
                    self.logger.warning("connection send timed out{}", frame.label)
                    self._schedule_connection_retirement(
                        connection,
                        state,
                        close_connection=True,
                        close_code=1013,
                        close_reason="outbound send timeout",
                    )
                    return
                except ConnectionClosed:
                    self.logger.warning("connection gone{}", frame.label)
                    self._schedule_connection_retirement(
                        connection,
                        state,
                        close_connection=False,
                    )
                    return
                except Exception:
                    self.logger.exception("send failed{}", frame.label)
                    self._schedule_connection_retirement(
                        connection,
                        state,
                        close_connection=True,
                        close_code=1011,
                        close_reason="outbound send failed",
                    )
                    return
                finally:
                    state.buffered_bytes = max(0, state.buffered_bytes - frame.utf8_bytes)
        finally:
            if state.writer is current:
                state.writer = None
            if not state.closing and not state.queue.empty():
                self._start_connection_writer(connection, state)

    def _schedule_connection_retirement(
        self,
        connection: ServerConnection,
        state: _ConnectionOutbound,
        *,
        close_connection: bool,
        close_code: int = 1000,
        close_reason: str = "",
    ) -> None:
        if state.closing:
            return
        state.closing = True
        task = asyncio.create_task(
            self._retire_connection(
                connection,
                close_connection=close_connection,
                close_code=close_code,
                close_reason=close_reason,
            ),
            name=f"websocket-retire-{id(connection):x}",
        )
        self._outbound_retire_tasks.add(task)
        task.add_done_callback(self._outbound_retire_tasks.discard)

    async def _retire_connection(
        self,
        connection: ServerConnection,
        *,
        close_connection: bool,
        close_code: int,
        close_reason: str,
    ) -> None:
        try:
            if close_connection:
                try:
                    async with asyncio.timeout(_OUTBOUND_CLOSE_TIMEOUT_S):
                        await connection.close(code=close_code, reason=close_reason)
                except TimeoutError:
                    self.logger.warning("timed out closing slow WebSocket connection")
                    with suppress(Exception):
                        connection.transport.abort()
                except ConnectionClosed:
                    pass
                except Exception:
                    self.logger.exception("failed to close WebSocket connection")
                    with suppress(Exception):
                        connection.transport.abort()
        finally:
            try:
                await self._cleanup_connection(connection)
            except Exception:
                self.logger.exception("failed to clean up WebSocket connection")

    async def _safe_send_to(
        self,
        connection: ServerConnection,
        raw: str,
        *,
        label: str = "",
    ) -> None:
        """Queue one frame without letting this connection block other clients."""
        if self._queue_frame(connection, raw, label=label):
            # Give an idle writer a chance to start without waiting for physical I/O.
            await asyncio.sleep(0)

    def _queue_frame(
        self,
        connection: ServerConnection,
        raw: str,
        *,
        label: str = "",
        optional: bool = False,
    ) -> bool:
        """Queue one frame in the current event-loop step.

        Returns False only when the connection has no live outbound queue. A
        frame that does not fit retires the connection, unless it is *optional*:
        then the frame alone is dropped.
        """
        state = self._connection_outbound.get(connection)
        if state is None or state.closing:
            return False
        utf8_bytes = len(raw.encode("utf-8"))
        if state.queue.full() or state.buffered_bytes + utf8_bytes > _OUTBOUND_QUEUE_MAX_BYTES:
            if optional:
                self.logger.warning(
                    "skipping optional WebSocket frame{}: outbound queue full "
                    "({} frames, {} bytes queued, {} bytes skipped)",
                    label,
                    state.queue.qsize(),
                    state.buffered_bytes,
                    utf8_bytes,
                )
                return True
            self.logger.warning(
                "disconnecting slow WebSocket connection: outbound queue full "
                "({} frames, {} bytes)",
                state.queue.qsize(),
                state.buffered_bytes,
            )
            self._schedule_connection_retirement(
                connection,
                state,
                close_connection=True,
                close_code=1013,
                close_reason="outbound queue full",
            )
            return True
        try:
            state.queue.put_nowait(_OutboundFrame(raw, utf8_bytes, label))
        except asyncio.QueueFull:
            self._schedule_connection_retirement(
                connection,
                state,
                close_connection=True,
                close_code=1013,
                close_reason="outbound queue full",
            )
            return True
        state.buffered_bytes += utf8_bytes
        self._start_connection_writer(connection, state)
        return True

    def _persist_turn_transcript_event(
        self,
        chat_id: str,
        event: dict[str, Any],
        *,
        metadata: dict[str, Any] | None,
        phase: str,
        include_source: bool = False,
        transcript_overrides: dict[str, Any] | None = None,
    ) -> bool:
        """Persist one canonical turn event and retain unsafe owners on failure."""
        if not self._temporary_chats.should_persist_transcript(chat_id):
            return True
        persisted = self._transcripts.prepare_and_append(
            chat_id,
            event,
            metadata=metadata,
            phase=phase,
            include_source=include_source,
            transcript_overrides=transcript_overrides,
        )
        return self._retain_turn_on_transcript_failure(
            chat_id,
            persisted=persisted,
            metadata=metadata,
            phase=phase,
        )

    @staticmethod
    def _retain_turn_on_transcript_failure(
        chat_id: str,
        *,
        persisted: bool,
        metadata: dict[str, Any] | None,
        phase: str,
    ) -> bool:
        if not persisted and phase in {"answer", "complete"} and (metadata or {}).get("webui") is True:
            owner = (metadata or {}).get(WEBSOCKET_TURN_OWNER_METADATA_KEY)
            mark_websocket_turn_transcript_persistence_failed(
                chat_id,
                owner if isinstance(owner, str) else None,
            )
        return persisted

    def _persist_turn_stream_event(
        self,
        chat_id: str,
        event: dict[str, Any],
        *,
        completed_text: str | None,
        metadata: dict[str, Any] | None,
        phase: str,
        include_source: bool = False,
    ) -> bool:
        """Persist the canonical end of a live stream, never its wire chunks."""
        if not self._temporary_chats.should_persist_transcript(chat_id):
            return True
        persisted = self._transcripts.prepare_and_append_stream_event(
            chat_id,
            event,
            completed_text=completed_text,
            metadata=metadata,
            phase=phase,
            include_source=include_source,
        )
        return self._retain_turn_on_transcript_failure(
            chat_id,
            persisted=persisted,
            metadata=metadata,
            phase=phase,
        )

    async def send(self, msg: OutboundMessage) -> None:
        await self._outbound.send(msg)

    def _is_recorded_explicit_final(
        self,
        msg: OutboundMessage,
        payload: dict[str, Any],
    ) -> bool:
        """Ziggy-local (MIT-1404): whether this final repeats a recorded stream_end.

        Only the explicit final ``message`` (no ``kind``) whose text matches the
        stream_end already written for the turn is skipped; an error or
        ask_user message carries different text and is still recorded.
        """
        if msg.metadata.get("explicit_final_message") is not True or "kind" in payload:
            return False
        streamed = self._explicit_final_stream_text.pop(msg.chat_id, None)
        if streamed is None or msg.media or msg.buttons:
            return False
        return streamed.strip() == str(payload.get("text") or "").strip()

    async def send_projected_message(
        self,
        msg: OutboundMessage,
        progress_event: ProgressEvent | None,
    ) -> None:
        """Serialize one ordinary outbound message selected by the projector."""
        conns = list(self._subs.get(msg.chat_id, ()))
        text = msg.content
        if msg.buttons:
            text = _append_buttons_as_text(text, msg.buttons)
        wire_text = self._media.rewrite_local_markdown_images(text)
        payload: dict[str, Any] = {
            "event": "message",
            "chat_id": msg.chat_id,
            "text": wire_text,
        }
        if msg.buttons:
            payload["buttons"] = [list(row) for row in msg.buttons if row]
            payload["button_prompt"] = msg.content
        ask_call_id = msg.metadata.get(ASK_USER_CALL_ID_OUTBOUND_META)
        if isinstance(ask_call_id, str) and ask_call_id:
            # MIT-2368: this message is the question of that parked call; its
            # buttons (if any) are that call's options.
            payload["ask_call_id"] = ask_call_id
        turn_id = msg.metadata.get(WEBUI_TURN_METADATA_KEY)
        if isinstance(turn_id, str) and turn_id:
            payload["turn_id"] = turn_id
        if msg.media:
            payload["media"] = msg.media
            urls: list[dict[str, str]] = []
            for entry in msg.media:
                signed = self._media.sign_or_stage_media_path(Path(entry))
                if signed is not None:
                    urls.append(signed)
            if urls:
                payload["media_urls"] = urls
        if msg.reply_to:
            payload["reply_to"] = msg.reply_to
        lat = msg.metadata.get("latency_ms")
        if isinstance(lat, (int, float)):
            payload["latency_ms"] = int(lat)
        if progress_event and progress_event.tool_events:
            payload["tool_events"] = project_tool_events(progress_event.tool_events)
        agent_ui = msg.metadata.get(OUTBOUND_META_AGENT_UI)
        if agent_ui is not None:
            payload["agent_ui"] = agent_ui
        # Mark intermediate agent breadcrumbs (tool-call hints, generic
        # progress strings) so WS clients can render them as subordinate
        # trace rows rather than conversational replies.
        if progress_event and progress_event.tool_hint:
            payload["kind"] = "tool_hint"
        elif progress_event:
            payload["kind"] = "progress"
        phase = "activity" if payload.get("kind") in ("tool_hint", "progress") else "answer"
        if not self._is_recorded_explicit_final(msg, payload):
            self._persist_turn_transcript_event(
                msg.chat_id,
                payload,
                metadata=msg.metadata,
                phase=phase,
                include_source=True,
                transcript_overrides={"text": text},
            )
        raw = json.dumps(payload, ensure_ascii=False)
        if not conns:
            return
        for connection in conns:
            await self._safe_send_to(connection, raw, label=" ")

    async def send_reasoning_delta(
        self,
        chat_id: str,
        delta: str,
        metadata: dict[str, Any] | None = None,
        *,
        stream_id: str | None = None,
    ) -> None:
        """Push one chunk of model reasoning. Mirrors ``send_delta`` shape so
        clients receive a stream that opens, updates in place, and closes —
        rendered above the active assistant bubble with a shimmer header
        until the matching ``reasoning_end`` arrives.
        """
        conns = list(self._subs.get(chat_id, ()))
        if not delta:
            return
        meta = metadata or {}
        body: dict[str, Any] = {
            "event": "reasoning_delta",
            "chat_id": chat_id,
            "text": delta,
        }
        if stream_id is not None:
            body["stream_id"] = stream_id
        stream_key = (chat_id, str(stream_id or ""))
        self._reasoning_text_buffers.setdefault(stream_key, []).append(delta)
        self._persist_turn_stream_event(
            chat_id,
            body,
            completed_text=None,
            metadata=meta,
            phase="reasoning",
        )
        raw = json.dumps(body, ensure_ascii=False)
        if not conns:
            return
        for connection in conns:
            await self._safe_send_to(connection, raw, label=" reasoning ")

    async def send_reasoning_end(
        self,
        chat_id: str,
        metadata: dict[str, Any] | None = None,
        *,
        stream_id: str | None = None,
    ) -> None:
        """Close the current reasoning stream segment for in-place renderers."""
        conns = list(self._subs.get(chat_id, ()))
        meta = metadata or {}
        body: dict[str, Any] = {
            "event": "reasoning_end",
            "chat_id": chat_id,
        }
        if stream_id is not None:
            body["stream_id"] = stream_id
        stream_key = (chat_id, str(stream_id or ""))
        reasoning_text = "".join(self._reasoning_text_buffers.pop(stream_key, []))
        self._persist_turn_stream_event(
            chat_id,
            body,
            completed_text=reasoning_text or None,
            metadata=meta,
            phase="reasoning",
        )
        raw = json.dumps(body, ensure_ascii=False)
        if not conns:
            return
        for connection in conns:
            await self._safe_send_to(connection, raw, label=" reasoning_end ")

    async def send_file_edit_events(
        self,
        chat_id: str,
        edits: list[dict[str, Any]],
        metadata: dict[str, Any] | None = None,
    ) -> None:
        conns = list(self._subs.get(chat_id, ()))
        payload: dict[str, Any] = {
            "event": "file_edit",
            "chat_id": chat_id,
            "edits": edits,
        }
        self._persist_turn_transcript_event(
            chat_id,
            payload,
            metadata=metadata,
            phase="activity",
        )
        raw = json.dumps(payload, ensure_ascii=False)
        if not conns:
            return
        for connection in conns:
            await self._safe_send_to(connection, raw, label=" file_edit ")

    async def send_delta(
        self,
        chat_id: str,
        delta: str,
        metadata: dict[str, Any] | None = None,
        *,
        stream_id: str | None = None,
        stream_end: bool = False,
        resuming: bool = False,
        merge_next: bool = False,
    ) -> None:
        conns = list(self._subs.get(chat_id, ()))
        meta = metadata or {}
        stream_key = (chat_id, str(stream_id or ""))
        completed_text: str | None = None
        if stream_end:
            body: dict[str, Any] = {"event": "stream_end", "chat_id": chat_id}
            buffered = (
                self._stream_text_buffers.setdefault(stream_key, [])
                if merge_next
                else self._stream_text_buffers.pop(stream_key, [])
            )
            if delta:
                buffered.append(delta)
            full_text = "".join(buffered)
            rewritten = self._media.rewrite_local_markdown_images(full_text)
            completed_text = rewritten
            if delta or rewritten != full_text:
                body["text"] = rewritten
            if merge_next:
                # The text so far is a transcript record from here on, and the
                # stream goes on: history serves it, a replay would repeat it.
                self._open_stream_frames[stream_key] = None
            else:
                self._open_stream_frames.pop(stream_key, None)
        else:
            body = {
                "event": "delta",
                "chat_id": chat_id,
                "text": delta,
            }
            self._stream_text_buffers.setdefault(stream_key, []).append(delta)
        if stream_id is not None:
            body["stream_id"] = stream_id
        if stream_end:
            # Ziggy-local (MIT-1404): always present so a client can tell a
            # final boundary (false) from a missing key.
            body["resuming"] = bool(resuming)
            if meta.get("explicit_final_message") is True and not resuming and not merge_next:
                if completed_text:
                    self._explicit_final_stream_text[chat_id] = completed_text
                else:
                    self._explicit_final_stream_text.pop(chat_id, None)
        if stream_end and merge_next:
            body["merge_next"] = True
        self._persist_turn_stream_event(
            chat_id,
            body,
            completed_text=completed_text,
            metadata=meta,
            phase="answer",
            include_source=True,
        )
        if not stream_end and self._open_stream_frames.get(stream_key, body) is not None:
            self._open_stream_frames[stream_key] = {
                key: value for key, value in body.items() if key != "text"
            }
        raw = json.dumps(body, ensure_ascii=False)
        if not conns:
            return
        for connection in conns:
            await self._safe_send_to(connection, raw, label=" stream ")

    async def send_payload(
        self,
        chat_id: str,
        payload: WebUIWirePayload,
        *,
        persistence: WebUIWirePersistence,
        metadata: dict[str, Any] | None = None,
        turn_owner: str | None = None,
    ) -> None:
        """Persist as requested, frame, and fan out one encoded WebUI payload."""
        conns = list(self._subs.get(chat_id, ()))
        body: dict[str, Any] = dict(payload)
        # MIT-2368: ``ask_state`` on ``turn_end`` is a live snapshot for the
        # owner. It is never journaled (a replayed snapshot would be stale)
        # and never sent to a room guest.
        owner_ask_state = body.pop("ask_state", None)
        if persistence == "turn_activity":
            self._persist_turn_transcript_event(
                chat_id,
                body,
                metadata=metadata,
                phase="activity",
            )
        elif persistence == "turn_complete":
            canonical_webui_turn = (metadata or {}).get("webui") is True
            prior_persistence_failure = (
                canonical_webui_turn
                and websocket_turn_transcript_persistence_failed(chat_id, turn_owner)
            )
            persisted = self._persist_turn_transcript_event(
                chat_id,
                body,
                metadata=metadata,
                phase="complete",
                transcript_overrides=(
                    {WEBUI_TRANSCRIPT_INCOMPLETE_KEY: True}
                    if prior_persistence_failure
                    else None
                ),
            )
            if persisted:
                # A successful completion either has a complete transcript or now
                # carries a durable incomplete marker. The HTTP replay path can
                # recover the latter from session history after a gateway restart.
                clear_websocket_turn_if_current(chat_id, turn_owner)
            self._clear_stream_buffers(chat_id)
        raw = json.dumps(body, ensure_ascii=False)
        if not conns:
            return
        owner_raw = (
            json.dumps({**body, "ask_state": owner_ask_state}, ensure_ascii=False)
            if owner_ask_state is not None
            else raw
        )
        for connection in conns:
            await self._safe_send_to(
                connection,
                raw if self._is_room_guest(connection) else owner_raw,
                label=f" {body['event']} ",
            )

    def _is_room_guest(self, connection: Any) -> bool:
        """Whether *connection* is a shared-room guest (or a revoked one)."""
        if self.rooms is None:
            return False
        return (
            self.rooms.connection_credential(connection) is not None
            or self.rooms.is_revoked(connection)
        )

    async def send_ask_state(self, chat_id: str, blob: dict[str, Any]) -> None:
        """MIT-2368: push the session's ``ask_state`` to the owner's connections only."""
        conns = [c for c in self._subs.get(chat_id, ()) if not self._is_room_guest(c)]
        if not conns:
            return
        body = {"event": "ask_state", "chat_id": chat_id, "ask_state": blob}
        raw = json.dumps(body, ensure_ascii=False)
        for connection in conns:
            await self._safe_send_to(connection, raw, label=" ask_state ")

    async def send_goal_state(self, chat_id: str, blob: dict[str, Any]) -> None:
        """Push persisted goal-state snapshot for *chat_id* (multi-chat isolation)."""
        conns = list(self._subs.get(chat_id, ()))
        if not conns:
            return
        body = {"event": "goal_state", "chat_id": chat_id, "goal_state": blob}
        raw = json.dumps(body, ensure_ascii=False)
        for connection in conns:
            await self._safe_send_to(connection, raw, label=" goal_state ")

    async def send_goal_status(
        self,
        chat_id: str,
        status: str,
        *,
        started_at: float | None = None,
        turn_id: str | None = None,
    ) -> None:
        """Notify subscribed clients that a turn started or finished (wall-clock hint)."""
        conns = list(self._subs.get(chat_id, ()))
        if not conns:
            return
        body: dict[str, Any] = {
            "event": "goal_status",
            "chat_id": chat_id,
            "status": status,
        }
        if status == "running" and started_at is not None:
            body["started_at"] = started_at
        if turn_id:
            body["turn_id"] = turn_id
        raw = json.dumps(body, ensure_ascii=False)
        for connection in conns:
            await self._safe_send_to(connection, raw, label=" goal_status ")

    async def send_session_updated(self, chat_id: str, *, scope: str | None = None) -> None:
        """Notify WebUI clients that a session row should refresh."""
        conns = list(self._conn_chats)
        if not conns:
            return
        body: dict[str, Any] = {"event": "session_updated", "chat_id": chat_id}
        if scope:
            body["scope"] = scope
        raw = json.dumps(body, ensure_ascii=False)
        for connection in conns:
            await self._safe_send_to(connection, raw, label=" session_updated ")

    async def send_user_input(
        self,
        chat_id: str,
        *,
        content: str,
        created_at_ms: int,
        provenance: dict[str, Any],
    ) -> None:
        """Project user input produced outside a WebSocket connection."""
        conns = list(self._subs.get(chat_id, ()))
        if not conns:
            return
        body: dict[str, Any] = {
            "event": "user_message",
            "chat_id": chat_id,
            "text": content,
            "created_at_ms": created_at_ms,
            "starts_turn": False,
        }
        if provenance:
            body["provenance"] = provenance
        raw = json.dumps(body, ensure_ascii=False)
        for connection in conns:
            await self._safe_send_to(connection, raw, label=" user_message ")

    async def send_runtime_model_updated(
        self,
        *,
        model_name: Any,
        model_preset: Any = None,
    ) -> None:
        """Broadcast runtime model changes to every open websocket connection."""
        conns = list(self._conn_chats)
        if not conns or not isinstance(model_name, str) or not model_name.strip():
            return
        body: dict[str, Any] = {
            "event": "runtime_model_updated",
            "model_name": model_name.strip(),
        }
        if isinstance(model_preset, str) and model_preset.strip():
            body["model_preset"] = model_preset.strip()
        raw = json.dumps(body, ensure_ascii=False)
        for connection in conns:
            await self._safe_send_to(connection, raw, label=" runtime_model_updated ")

    async def send_turn_model_updated(
        self,
        chat_id: str,
        *,
        model_name: Any,
        model_preset: Any = None,
        context_window_tokens: Any = None,
        fallback: bool = False,
        requested_model: Any = None,
        fallback_reason: Any = None,
    ) -> None:
        """Notify one chat's subscribers which model is handling its current request."""
        conns = list(self._subs.get(chat_id, ()))
        if (
            not conns
            or not isinstance(model_name, str)
            or not model_name.strip()
        ):
            return
        body = encode_turn_model_updated(
            chat_id,
            model_name=model_name,
            model_preset=model_preset,
            context_window_tokens=context_window_tokens,
            fallback=fallback,
            requested_model=requested_model,
            fallback_reason=fallback_reason,
        )
        raw = json.dumps(body, ensure_ascii=False)
        for connection in conns:
            await self._safe_send_to(connection, raw, label=" turn_model_updated ")
