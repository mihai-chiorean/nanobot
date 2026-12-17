"""Owner-bearer ``GET /api/webui/models``: the gateway's model list for the app.

Same credential gate as ``POST /api/webui/automations/delete``
(``test_automation_delete_http``): the owner API token only, never the
trusted-proxy marker, a room credential or a WebSocket-handshake token. The
route answers 404 when the active provider has no ``inferenceGateway`` flag,
and never 5xx because of the gateway. Gateway answers come from the gateway's
own fixture file; every host and token here is made up.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from models_route_support import (
    GATEWAY_BASE,
    GATEWAY_TOKEN,
    Clock,
    FakeGateway,
    connect_error,
)

from nanobot.bus.queue import MessageBus
from nanobot.channels.websocket.runtime import WebSocketChannel, WebSocketConfig
from nanobot.channels.websocket.transport import TransportRequest
from nanobot.providers.gateway_models import (
    CACHE_TTL_S,
    GatewayModelsClient,
    find_gateway_models,
    reset_gateway_models_registry,
)
from nanobot.providers.openai_compat_provider import OpenAICompatProvider
from nanobot.providers.registry import find_by_name
from nanobot.session.manager import SessionManager
from nanobot.webui.gateway_services import build_gateway_services

PROXY_ASSERTION_HEADER = "X-Ziggy-Proxy-Assertion"
ROOM_ID = "room_" + "c" * 32
ROOM_CHAT = "00000000-0000-4000-8000-00000000d004"
PARTICIPANT_ID = "participant_" + "d" * 32
MODELS_PATH = "/api/webui/models"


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


class _Env:
    def __init__(self, tmp_path: Path) -> None:
        self.clock = Clock()
        self.gateway = FakeGateway()
        self.client: GatewayModelsClient | None = self.gateway.client(self.clock)
        config = WebSocketConfig.model_validate(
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
        gateway = build_gateway_services(
            config=config,
            bus=MessageBus(),
            session_manager=SessionManager(tmp_path / "ws"),
            static_dist_path=None,
            workspace_path=tmp_path,
            default_restrict_to_workspace=False,
            runtime_model_name=None,
            runtime_surface="browser",
            runtime_capabilities_overrides=None,
            gateway_models=lambda: self.client,
        )
        self.channel = WebSocketChannel(config, MessageBus(), gateway=gateway)
        self.token = self.channel.gateway.http.tokens.issue_api_token(60)


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr("nanobot.config.paths.get_data_dir", lambda: tmp_path)
    reset_gateway_models_registry()
    yield
    reset_gateway_models_registry()


@pytest.fixture
def env(tmp_path: Path) -> _Env:
    return _Env(tmp_path)


def _request(
    *,
    token: str | None = None,
    method: str = "GET",
    proxied: bool = False,
    if_none_match: str | None = None,
    path: str = MODELS_PATH,
) -> TransportRequest:
    headers = _Headers()
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if proxied:
        headers[PROXY_ASSERTION_HEADER] = "vouched"
    if if_none_match is not None:
        headers["If-None-Match"] = if_none_match
    return TransportRequest(method=method, path=path, headers=headers, body=b"", raw_path=path)


async def _get(env: _Env, **kwargs: Any) -> Any:
    return await env.channel._dispatch_http(_Connection(), _request(**kwargs))


def _json(response: Any) -> dict[str, Any]:
    return json.loads(bytes(response.body))


def _etag(response: Any) -> str:
    return response.headers["ETag"]


# -- Payload -----------------------------------------------------------------


async def test_owner_gets_the_live_list(env: _Env) -> None:
    response = await _get(env, token=env.token)

    assert response.status_code == 200, response.body
    assert response.headers["Content-Type"].startswith("application/json")
    assert response.headers["Cache-Control"] == "no-cache"
    payload = _json(response)
    assert set(payload) == {"models", "default_model", "checked_at", "source"}
    assert payload["source"] == "live"
    assert payload["default_model"] == "chat"
    assert payload["checked_at"] == "2030-01-01T00:00:00Z"
    assert [m["id"] for m in payload["models"]] == [
        "chat",
        "code",
        "fast",
        "vision",
        "GLM-5.3-Flash",
        "qwen4-35b-a3b",
        "inkling-2-mini",
        "gemma-4-26b-a4b",
    ]
    assert all("object" not in m and "owned_by" not in m for m in payload["models"])
    # The gateway was asked with the provider's key.
    (request,) = env.gateway.requests
    assert request.headers["Authorization"] == f"Bearer {GATEWAY_TOKEN}"


async def test_etag_is_the_hash_of_the_body_without_checked_at(env: _Env) -> None:
    response = await _get(env, token=env.token)
    payload = _json(response)
    del payload["checked_at"]
    hashed = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    assert _etag(response) == '"' + hashlib.sha256(hashed).hexdigest() + '"'


async def test_default_model_is_null_without_a_default_entry(env: _Env) -> None:
    env.gateway.fail = lambda request: httpx.Response(
        200, json={"object": "list", "data": [{"id": "m1", "default": False}]}
    )
    payload = _json(await _get(env, token=env.token))
    assert payload["default_model"] is None
    assert [m["id"] for m in payload["models"]] == ["m1"]


# -- 304 at both hops ----------------------------------------------------------


async def test_client_304_with_a_matching_etag(env: _Env) -> None:
    first = await _get(env, token=env.token)
    etag = _etag(first)

    for value in (etag, f"W/{etag}", f'"other", {etag}', "*"):
        again = await _get(env, token=env.token, if_none_match=value)
        assert again.status_code == 304, value
        assert bytes(again.body) == b""
        assert _etag(again) == etag

    other_tag = '"' + "0" * 64 + '"'
    stale = await _get(env, token=env.token, if_none_match=other_tag)
    assert stale.status_code == 200
    assert _json(stale) == _json(first)


async def test_etag_survives_a_gateway_304_refresh(env: _Env) -> None:
    first = await _get(env, token=env.token)
    env.clock.advance(CACHE_TTL_S)

    second = await _get(env, token=env.token, if_none_match=_etag(first))

    # The runtime revalidated with the gateway, which answered 304...
    assert len(env.gateway.requests) == 2
    assert env.gateway.requests[1].headers["If-None-Match"] == env.gateway.etag
    # ...so the list is unchanged and the client's ETag still matches.
    assert second.status_code == 304
    assert _etag(second) == _etag(first)

    full = await _get(env, token=env.token)
    assert _json(full)["checked_at"] == "2030-01-01T00:00:10Z"
    assert _etag(full) == _etag(first)


async def test_a_changed_list_changes_the_etag(env: _Env) -> None:
    first = await _get(env, token=env.token)
    env.gateway.key = "models.one_paused"
    env.clock.advance(CACHE_TTL_S)

    second = await _get(env, token=env.token, if_none_match=_etag(first))

    assert second.status_code == 200
    assert _etag(second) != _etag(first)
    paused = {m["id"]: m["status"] for m in _json(second)["models"]}
    assert paused["qwen4-35b-a3b"] == "paused"


# -- Gateway trouble never becomes a 5xx ---------------------------------------


async def test_gateway_down_gives_cached_then_unavailable(env: _Env) -> None:
    live = await _get(env, token=env.token)
    env.gateway.fail = connect_error
    env.clock.advance(CACHE_TTL_S)

    cached = await _get(env, token=env.token)

    assert cached.status_code == 200
    payload = _json(cached)
    assert payload["source"] == "cached"
    assert payload["models"] == _json(live)["models"]
    assert payload["checked_at"] == "2030-01-01T00:00:00Z"
    assert _etag(cached) != _etag(live)


async def test_gateway_never_reached_is_unavailable(env: _Env) -> None:
    env.gateway.fail = connect_error

    response = await _get(env, token=env.token)

    assert response.status_code == 200
    assert _json(response) == {
        "models": [],
        "default_model": None,
        "checked_at": None,
        "source": "unavailable",
    }


async def test_a_raising_client_still_answers(env: _Env) -> None:
    class Broken(GatewayModelsClient):
        async def get(self) -> Any:
            raise RuntimeError("boom")

    env.client = Broken(GATEWAY_BASE, GATEWAY_TOKEN)

    response = await _get(env, token=env.token)

    assert response.status_code == 200
    assert _json(response)["source"] == "unavailable"


# -- Flag off: 404 --------------------------------------------------------------


@pytest.mark.parametrize("flag", [False, True])
async def test_404_unless_the_provider_is_a_gateway(env: _Env, flag: bool) -> None:
    provider = OpenAICompatProvider(
        api_key="k",
        api_base=GATEWAY_BASE,
        default_model="code",
        spec=find_by_name("custom"),
        inference_gateway=flag,
    )
    env.client = find_gateway_models(provider)

    response = await _get(env, token=env.token)

    if flag:
        assert env.client is not None
        assert response.status_code == 200
    else:
        assert response.status_code == 404
        assert env.gateway.requests == []


async def test_404_without_a_models_source(tmp_path: Path) -> None:
    config = WebSocketConfig.model_validate({"enabled": True, "allowFrom": ["*"]})
    gateway = build_gateway_services(
        config=config,
        bus=MessageBus(),
        session_manager=None,
        static_dist_path=None,
        workspace_path=tmp_path,
        default_restrict_to_workspace=False,
        runtime_model_name=None,
        runtime_surface="browser",
        runtime_capabilities_overrides=None,
    )
    channel = WebSocketChannel(config, MessageBus(), gateway=gateway)
    token = channel.gateway.http.tokens.issue_api_token(60)

    response = await channel._dispatch_http(_Connection(), _request(token=token))

    assert response.status_code == 404


# -- Credentials -----------------------------------------------------------------


async def test_missing_token_is_401(env: _Env) -> None:
    response = await _get(env)
    assert response.status_code == 401
    assert bytes(response.body) == b"Unauthorized"
    assert env.gateway.requests == []


@pytest.mark.parametrize("token", ["nbwt_not-issued", "tenant-issue-secret"])
async def test_wrong_token_is_401(env: _Env, token: str) -> None:
    response = await _get(env, token=token)
    assert response.status_code == 401
    assert env.gateway.requests == []


async def test_401_comes_before_the_404(env: _Env) -> None:
    env.client = None
    response = await _get(env)
    assert response.status_code == 401


async def test_app_client_token_is_accepted(env: _Env) -> None:
    client_token = env.channel.gateway.http.tokens.issue_client_token(60)
    response = await _get(env, token=client_token)
    assert response.status_code == 200


@pytest.mark.parametrize("audience", ["webui", "client"])
async def test_websocket_handshake_only_token_is_401(env: _Env, audience: str) -> None:
    ws_token = env.channel.gateway.http.tokens.issue_token(60, audience=audience)
    response = await _get(env, token=ws_token)
    assert response.status_code == 401


async def test_trusted_proxy_without_owner_token_is_401(env: _Env) -> None:
    request = _request(proxied=True)
    response = await env.channel._dispatch_http(_Connection(), request)
    assert getattr(request, "_nanobot_trusted_proxy_authenticated", False) is True
    assert response.status_code == 401
    assert env.gateway.requests == []


async def test_room_credential_is_401(env: _Env) -> None:
    assert env.channel.rooms is not None
    room_token, _credential = env.channel.rooms.mint(
        room_id=ROOM_ID,
        chat_id=ROOM_CHAT,
        participant_id=PARTICIPANT_ID,
        display_name="Guest",
        role="participant",
    )

    for proxied in (False, True):
        response = await _get(env, token=room_token, proxied=proxied)
        assert response.status_code == 401
    assert env.gateway.requests == []


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
async def test_other_methods_are_405(env: _Env, method: str) -> None:
    response = await _get(env, token=env.token, method=method)
    assert response.status_code == 405
    assert env.gateway.requests == []


# -- Wiring ----------------------------------------------------------------------


async def test_channel_manager_hands_the_models_source_to_the_route(tmp_path: Path) -> None:
    from nanobot.channels.manager import ChannelManager
    from nanobot.config.schema import Config

    clock = Clock()
    client = FakeGateway().client(clock)
    config = Config.model_validate(
        {
            "agents": {"defaults": {"workspace": str(tmp_path)}},
            "channels": {"websocket": {"enabled": True, "allowFrom": ["*"]}},
        }
    )
    manager = ChannelManager(
        config,
        MessageBus(),
        webui_static_dist=False,
        config_path=tmp_path / "config.json",
        webui_gateway_models=lambda: client,
    )
    channel = manager.get_channel("websocket")
    assert isinstance(channel, WebSocketChannel)
    token = channel.gateway.http.tokens.issue_api_token(60)

    response = await channel._dispatch_http(_Connection(), _request(token=token))

    assert response.status_code == 200
    assert _json(response)["source"] == "live"


# -- Unencodable gateway text never breaks the route ------------------------------


def _poisoned_body() -> bytes:
    from models_route_support import GATEWAY_FIXTURES

    raw = json.loads(json.dumps(GATEWAY_FIXTURES["models.all_online"]["response"]))
    bad = "\ud800"
    for entry in raw["data"]:
        for field in (
            "display_name",
            "description",
            "status",
            "status_code",
            "status_reason",
            "speed_class",
        ):
            entry[field] = f"x{bad}"
        entry["status_until"] = f"2030-01-01{bad}00:00:00"
        if entry["virtual"]:
            entry["resolves_to"] = f"y{bad}"
            entry["fallbacks"] = [f"z{bad}", "GLM-5.3-Flash"]
    vision = [entry["id"] for entry in raw["data"]].index("vision")
    raw["data"][vision]["id"] = f"vision{bad}"
    return json.dumps(raw).encode()


async def test_unencodable_gateway_text_keeps_the_route_up_and_recovers(env: _Env) -> None:
    env.gateway.fail = lambda request: httpx.Response(200, content=_poisoned_body())

    first = await _get(env, token=env.token)
    again = await _get(env, token=env.token)

    for response in (first, again):
        assert response.status_code == 200
        payload = _json(response)
        assert payload["source"] == "live"
        assert "vision" not in [m["id"] for m in payload["models"]]

    env.gateway.fail = None
    env.clock.advance(CACHE_TTL_S)
    recovered = await _get(env, token=env.token)

    assert recovered.status_code == 200
    assert "vision" in [m["id"] for m in _json(recovered)["models"]]


async def test_a_serialisation_failure_answers_unavailable(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    import nanobot.webui.ws_http as ws_http

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed")

    monkeypatch.setattr(ws_http, "encode_models_payload", boom)

    response = await _get(env, token=env.token)

    assert response.status_code == 200
    payload = _json(response)
    assert payload["models"] == [] and payload["source"] == "unavailable"
    assert payload["default_model"] is None and payload["checked_at"] is None
    assert response.headers["ETag"]


async def test_a_poisoned_timestamp_does_not_500_the_route(env: _Env) -> None:
    """The reviewer's case: only ``status_until`` carries a lone surrogate."""
    from models_route_support import GATEWAY_FIXTURES

    raw = json.loads(json.dumps(GATEWAY_FIXTURES["models.all_online"]["response"]))
    raw["data"][0]["status_until"] = "2030-01-01\ud80000:00:00"
    env.gateway.fail = lambda request: httpx.Response(200, content=json.dumps(raw).encode())

    for _ in range(2):
        response = await _get(env, token=env.token)
        assert response.status_code == 200
        assert _json(response)["models"][0]["status_until"] is None
