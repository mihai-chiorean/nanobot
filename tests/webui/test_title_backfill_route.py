"""Owner-bearer ``POST``/``GET /api/webui/sessions/backfill-titles`` (MIT-2256).

Same credential gate as ``GET /api/webui/models`` (``test_models_route``): the
owner API token only, never the trusted-proxy marker, a room credential or a
WebSocket-handshake token. ``POST`` starts one background task on the
gateway's own ``SessionManager`` (202), a second while it runs is 409, and
``GET`` reports counts only — never keys, titles or message text. All chat
text here is made up.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest

from nanobot.bus.queue import MessageBus
from nanobot.channels.websocket.runtime import WebSocketChannel, WebSocketConfig
from nanobot.channels.websocket.transport import TransportRequest
from nanobot.session.manager import SessionManager
from nanobot.webui.gateway_services import build_gateway_services

PROXY_ASSERTION_HEADER = "X-Ziggy-Scheduling-Class-Proxy"
ROOM_ID = "room_" + "e" * 32
ROOM_CHAT = "00000000-0000-4000-8000-00000000d005"
PARTICIPANT_ID = "participant_" + "f" * 32
BACKFILL_PATH = "/api/webui/sessions/backfill-titles"
TITLED_TEXT = "ATR acquisition diligence"
USER_TEXT = "can you help me work through the ATR deal diligence"


class _Headers(dict):
    """Minimal aiohttp-like headers: case-insensitive ``get``."""

    def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
        for name, value in self.items():
            if name.lower() == key.lower():
                return value
        return default


class _Connection:
    remote_address = ("127.0.0.1", 41000)

    def respond(self, status: int, text: str) -> Any:
        return (status, text)


class _FakeTitleProvider:
    def __init__(self, content: str = TITLED_TEXT) -> None:
        self.content = content
        self.calls: list[list[dict[str, Any]]] = []

    async def chat_stream_with_retry(
        self, messages: list[dict[str, Any]], **kwargs: Any
    ) -> Any:
        from nanobot.providers.base import LLMResponse

        self.calls.append(messages)
        return LLMResponse(content=self.content, tool_calls=[], finish_reason="stop")


class _Runtime:
    def __init__(self, provider: Any) -> None:
        self.provider = provider
        self.model = "test-model"


def _config() -> WebSocketConfig:
    return WebSocketConfig.model_validate(
        {
            "enabled": True,
            "allowFrom": ["*"],
            "host": "127.0.0.1",
            "port": 18999,
            "path": "/ws",
            "websocketRequiresToken": False,
            "tokenIssueSecret": "tenant-issue-secret",
            "sharedRoomsEnabled": True,
            "trustedProxyAuth": {
                "trustedPeerCidrs": ["127.0.0.1/32"],
                "assertionHeader": PROXY_ASSERTION_HEADER,
            },
        }
    )


def _build(
    tmp_path: Path,
    sessions: SessionManager,
    resolve_session_runtime: Any,
) -> WebSocketChannel:
    gateway = build_gateway_services(
        config=_config(),
        bus=MessageBus(),
        session_manager=sessions,
        static_dist_path=None,
        workspace_path=tmp_path,
        default_restrict_to_workspace=False,
        runtime_model_name=None,
        runtime_surface="browser",
        runtime_capabilities_overrides=None,
        resolve_session_runtime=resolve_session_runtime,
    )
    return WebSocketChannel(_config(), MessageBus(), gateway=gateway)


def _add_session(sessions: SessionManager, key: str) -> None:
    session = sessions.get_or_create(key)
    session.add_message("user", USER_TEXT)
    session.add_message("assistant", "answer")
    sessions.save(session, fsync=True)


class SimpleNamespace:
    """Attribute bag (types.SimpleNamespace without the import)."""

    pass


def _request(
    *,
    method: str = "GET",
    body: bytes | dict[str, Any] | None = None,
    token: str | None = None,
    proxied: bool = False,
) -> TransportRequest:
    headers = _Headers()
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if proxied:
        headers[PROXY_ASSERTION_HEADER] = "vouched"
    raw = json.dumps(body).encode() if isinstance(body, dict) else (body or b"")
    return TransportRequest(
        method=method, path=BACKFILL_PATH, headers=headers, body=raw, raw_path=BACKFILL_PATH
    )


async def _dispatch(env: Any, request: TransportRequest) -> Any:
    return await env.channel._dispatch_http(_Connection(), request)


def _json(response: Any) -> dict[str, Any]:
    return json.loads(bytes(response.body))


async def _wait_idle(env: Any, timeout: float = 5.0) -> dict[str, Any]:
    """Await the run's completion without blocking the loop the task needs."""
    deadline = time.monotonic() + timeout
    status: dict[str, Any] = {}
    while time.monotonic() < deadline:
        status = env.channel.gateway.http.title_backfill.status()
        if status["state"] == "idle":
            return status
        await asyncio.sleep(0.01)
    raise AssertionError(f"backfill did not finish: {status}")


@pytest.fixture
def env2(tmp_path: Path) -> Any:
    """A wired channel with one fake provider and its issued owner token."""
    sessions = SessionManager(tmp_path / "ws")
    provider = _FakeTitleProvider()

    def resolve_session_runtime(session: Any) -> Any:
        return _Runtime(provider)

    channel = _build(tmp_path, sessions, resolve_session_runtime)
    token = channel.gateway.http.tokens.issue_api_token(60)
    ns = SimpleNamespace()
    ns.channel = channel
    ns.sessions = sessions
    ns.provider = provider
    ns.token = token
    return ns


# -- Happy path ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_post_starts_run_and_get_reports_counts_only(env2: Any) -> None:
    _add_session(env2.sessions, "websocket:a")
    _add_session(env2.sessions, "websocket:b")
    _add_session(env2.sessions, "websocket:titled", )
    titled = env2.sessions.get_or_create("websocket:titled")
    titled.metadata["title"] = "Existing name"
    env2.sessions.save(titled, fsync=True)

    response = await _dispatch(
        env2, _request(method="POST", body={"limit": 200, "dry_run": False}, token=env2.token)
    )

    assert response.status_code == 202, response.body
    assert _json(response) == {"state": "running"}

    status = await _wait_idle(env2)
    assert status == {
        "state": "idle",
        "last_outcome": "completed",
        "scanned": 3,
        "candidates": 2,
        "titled": 2,
        "rejected": 0,
        "failed": 0,
        "skipped": 0,
    }
    stored = env2.sessions.read_session_file("websocket:a")
    assert isinstance(stored, dict)
    assert stored["metadata"]["title"] == TITLED_TEXT

    # GET after the run: the same counts, state idle, and nothing else.
    get_response = await _dispatch(env2, _request(method="GET", token=env2.token))
    assert get_response.status_code == 200
    payload = _json(get_response)
    assert set(payload) == {
        "state",
        "last_outcome",
        "scanned",
        "candidates",
        "titled",
        "rejected",
        "failed",
        "skipped",
    }
    # Owner data never appears: no keys, no titles, no message text.
    assert TITLED_TEXT not in bytes(get_response.body).decode()
    assert USER_TEXT not in bytes(get_response.body).decode()
    assert "websocket:a" not in bytes(get_response.body).decode()
    assert "Existing name" not in bytes(get_response.body).decode()


@pytest.mark.asyncio
async def test_post_twice_is_202_then_409(env2: Any) -> None:
    import asyncio

    release = asyncio.Event()

    class _Blocking(_FakeTitleProvider):
        async def chat_stream_with_retry(self, messages: Any, **kwargs: Any) -> Any:
            from nanobot.providers.base import LLMResponse

            self.calls.append(messages)
            await release.wait()
            return LLMResponse(content=self.content, tool_calls=[], finish_reason="stop")

    env2.provider.__class__ = _Blocking
    _add_session(env2.sessions, "websocket:a")

    first = await _dispatch(
        env2, _request(method="POST", body={"limit": 200}, token=env2.token)
    )
    assert first.status_code == 202
    # While the run is active (provider blocked), a second POST is 409.
    second = await _dispatch(
        env2, _request(method="POST", body={"limit": 200}, token=env2.token)
    )
    assert second.status_code == 409
    release.set()
    await _wait_idle(env2)


@pytest.mark.asyncio
async def test_post_after_a_completed_run_starts_another(env2: Any) -> None:
    _add_session(env2.sessions, "websocket:a")

    first = await _dispatch(env2, _request(method="POST", body={}, token=env2.token))
    assert first.status_code == 202
    assert (await _wait_idle(env2))["titled"] == 1

    _add_session(env2.sessions, "websocket:b")
    second = await _dispatch(env2, _request(method="POST", body={}, token=env2.token))
    assert second.status_code == 202, second.body
    status = await _wait_idle(env2)
    # The second run's own counts: "a" is titled already, "b" is new.
    assert status["candidates"] == 1
    assert status["titled"] == 1
    assert status["last_outcome"] == "completed"


# -- Credentials ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_unauthenticated_errors_are_401_not_404_405_413(
    env2: Any, tmp_path: Path
) -> None:
    """The credential check comes first: an unauthenticated caller learns
    nothing about methods, body limits or whether a runner is wired."""
    oversized = b"{" + b" " * 8192 + b"}"
    requests = [
        _request(method="DELETE"),
        _request(method="PUT", body={}),
        _request(method="POST", body=oversized),
        _request(method="DELETE", proxied=True),
        _request(method="POST", body=oversized, proxied=True),
        _request(method="DELETE", token="nbwt_not-issued"),
        _request(method="POST", body=oversized, token="nbwt_not-issued"),
    ]
    for request in requests:
        response = await _dispatch(env2, request)
        assert response.status_code == 401, (request.method, response.status_code)

    gateway = build_gateway_services(
        config=_config(),
        bus=MessageBus(),
        session_manager=SessionManager(tmp_path / "no-runner"),
        static_dist_path=None,
        workspace_path=tmp_path,
        default_restrict_to_workspace=False,
        runtime_model_name=None,
        runtime_surface="browser",
        runtime_capabilities_overrides=None,
    )
    channel = WebSocketChannel(_config(), MessageBus(), gateway=gateway)
    for request in (
        _request(method="GET"),
        _request(method="POST", body={}),
        _request(method="DELETE", proxied=True),
    ):
        response = await channel._dispatch_http(_Connection(), request)
        assert response.status_code == 401, (request.method, response.status_code)


@pytest.mark.asyncio
async def test_missing_token_is_401(env2: Any) -> None:
    for method in ("GET", "POST"):
        response = await _dispatch(env2, _request(method=method, body={} if method == "POST" else None))
        assert response.status_code == 401
        assert bytes(response.body) == b"Unauthorized"


@pytest.mark.asyncio
async def test_trusted_proxy_without_owner_token_is_401(env2: Any) -> None:
    """AGENTS-mandated control: trusted-proxy mark + no Authorization -> 401."""
    for method in ("GET", "POST"):
        request = _request(method=method, body={} if method == "POST" else None, proxied=True)
        response = await _dispatch(env2, request)
        assert getattr(request, "_nanobot_trusted_proxy_authenticated", False) is True
        assert response.status_code == 401


@pytest.mark.asyncio
async def test_room_credential_is_401(env2: Any) -> None:
    assert env2.channel.rooms is not None
    room_token, _credential = env2.channel.rooms.mint(
        room_id=ROOM_ID,
        chat_id=ROOM_CHAT,
        participant_id=PARTICIPANT_ID,
        display_name="Guest",
        role="participant",
    )
    for proxied in (False, True):
        response = await _dispatch(
            env2,
            _request(method="POST", body={"limit": 5}, token=room_token, proxied=proxied),
        )
        assert response.status_code == 401


@pytest.mark.asyncio
async def test_wrong_token_is_401(env2: Any) -> None:
    response = await _dispatch(env2, _request(method="GET", token="nbwt_not-issued"))
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_app_client_token_is_accepted(env2: Any) -> None:
    client_token = env2.channel.gateway.http.tokens.issue_client_token(60)
    response = await _dispatch(env2, _request(method="GET", token=client_token))
    assert response.status_code == 200


# -- Validation ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_invalid_body_is_400(env2: Any) -> None:
    raw_bodies: list[bytes | dict[str, Any]] = [
        b"not json",
        {"limit": "many"},
        {"limit": 0},
        {"dry_run": "yes"},
    ]
    for body in raw_bodies:
        response = await _dispatch(
            env2, _request(method="POST", body=body, token=env2.token)
        )
        assert response.status_code == 400, body
    # A JSON array body is also invalid (the handler wants an object).
    response = await _dispatch(
        env2,
        _request(method="POST", body=b"[1, 2]", token=env2.token),
    )
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_other_methods_are_405(env2: Any) -> None:
    response = await _dispatch(env2, _request(method="DELETE", token=env2.token))
    assert response.status_code == 405


@pytest.mark.asyncio
async def test_404_without_a_runner(tmp_path: Path) -> None:
    gateway = build_gateway_services(
        config=_config(),
        bus=MessageBus(),
        session_manager=SessionManager(tmp_path / "ws"),
        static_dist_path=None,
        workspace_path=tmp_path,
        default_restrict_to_workspace=False,
        runtime_model_name=None,
        runtime_surface="browser",
        runtime_capabilities_overrides=None,
    )
    channel = WebSocketChannel(_config(), MessageBus(), gateway=gateway)
    token = channel.gateway.http.tokens.issue_api_token(60)
    response = await channel._dispatch_http(
        _Connection(), _request(method="GET", token=token)
    )
    assert response.status_code == 404


# -- Dry run via the route -------------------------------------------------------


@pytest.mark.asyncio
async def test_dry_run_titles_nothing(env2: Any) -> None:
    _add_session(env2.sessions, "websocket:dry")

    response = await _dispatch(
        env2, _request(method="POST", body={"dry_run": True}, token=env2.token)
    )
    assert response.status_code == 202
    status = await _wait_idle(env2)
    assert status["candidates"] == 1
    assert status["titled"] == 0
    assert env2.provider.calls == []
    stored = env2.sessions.read_session_file("websocket:dry")
    assert isinstance(stored, dict)
    assert "title" not in stored["metadata"]
