"""Event types for the message bus."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from nanobot.events import AgentEvent

# Optional ``OutboundMessage.metadata`` key for structured, channel-agnostic UI
# payloads. Value is JSON-serializable with at least ``kind``; rich clients may
# render it and other channels may ignore unknown keys.
OUTBOUND_META_AGENT_UI = "_agent_ui"

# Internal-only inbound metadata minted by trusted transports and runtime
# services. Never accept these keys verbatim from an untrusted client.
INBOUND_META_RUNTIME_CONTROL = "_runtime_control"
INBOUND_META_USER_SHELL = "_user_shell"
# MIT-2406: stamped by the WebSocket channel's start-up inbox sweep on each
# message it republishes from the durable chat inbox. Only stamped messages
# are checked against what the session already holds; channel ingress strips
# the key from anything a client sends.
INBOUND_META_INBOX_REDELIVERY = "_inbox_redelivery"
# MIT-2407: a new chat's first-message model choice, checked by the WebSocket
# channel (``nanobot.webui.first_message_model``) and carried in the durable
# inbox receipt to the agent loop, which applies it when the message's turn
# creates the session and strips it from the message there. Channel ingress
# strips the key from anything a client sends.
INBOUND_META_FIRST_MESSAGE_CHAT_MODEL = "_ziggy_first_message_chat_model"
# Ziggy-local (MIT-1010). Present only on turns that belong to a shared room:
# guest frames arriving on a room-credentialled connection, and owner turns in a
# session whose metadata says ``shared_room``. Value is
# ``{"room_id", "chat_id", "participant_id", "role"}``.
#
# This is the replacement for the request-scoped session access grant upstream
# removed in ``6e9ae5bd`` together with ``Tool.available()``. It is minted only
# by the WebSocket runtime after it has validated a room credential, so it must
# never be accepted verbatim from a client envelope.
INBOUND_META_ROOM_SCOPE = "_room_scope"
RUNTIME_CONTROL_ACK = "_ack"
RUNTIME_CONTROL_IMAGE_GENERATION_RELOAD = "image_generation_reload"
RUNTIME_CONTROL_SESSION_DISCARD = "session_discard"


@dataclass
class InboundMessage:
    """Message received from a chat channel."""

    channel: str  # telegram, discord, slack, whatsapp
    sender_id: str  # User identifier
    chat_id: str  # Chat/channel identifier
    content: str  # Message text
    timestamp: datetime = field(default_factory=datetime.now)
    media: list[str] = field(default_factory=list)  # Media URLs
    metadata: dict[str, Any] = field(default_factory=dict)  # Channel-specific data
    session_key_override: str | None = None  # Optional override for thread-scoped sessions
    require_existing_session: bool = False
    input_role: Literal["user", "system"] | None = None

    @property
    def session_key(self) -> str:
        """Unique key for session identification."""
        return self.session_key_override or f"{self.channel}:{self.chat_id}"

    @property
    def is_user_input(self) -> bool:
        """Whether this message should enter the conversation as user input."""
        if self.input_role is not None:
            return self.input_role == "user"
        return self.channel != "system"


@dataclass
class OutboundMessage:
    """Message to send to a chat channel.

    ``event`` carries internal runtime/UI semantics. ``metadata`` is reserved
    for channel routing context (``message_id``, thread ids, etc.) and optional
    ``OUTBOUND_META_AGENT_UI`` blobs for rich clients.
    """

    channel: str
    chat_id: str
    content: str
    reply_to: str | None = None
    media: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    buttons: list[list[str]] = field(default_factory=list)
    event: "AgentEvent | None" = None
