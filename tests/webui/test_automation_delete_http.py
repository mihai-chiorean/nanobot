"""Owner-bearer ``POST /api/webui/automations/delete`` over plain HTTP (MIT-2367).

The Ziggy app lists chat reminders but could not delete one: over HTTP the
route answered 405 (WebUI mutations are WebSocket-only) and over the WebSocket
the app's ``/auth/token`` ("client") socket gets 403 for ``automation.delete``.

This route mirrors the MIT-1425 session delete (``test_session_delete_http``):
the owner API token only (``tokens.check_api_token``, never the trusted-proxy
marker, never a room credential or a WebSocket-only token), exact path, POST
only. It deletes less than the WS ``automation.delete`` action: only a cron
job with an ``agent_turn`` payload (what the app lists as a chat reminder).
Local triggers are never looked up, ``system_event`` and ``work_task`` jobs
are refused. Every other automation action and every other WebUI mutation
keeps its 405. All job names, prompts and chat ids here are made up.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from nanobot.bus.queue import MessageBus
from nanobot.channels.websocket.runtime import WebSocketChannel, WebSocketConfig
from nanobot.channels.websocket.transport import TransportRequest
from nanobot.cron.service import CronService
from nanobot.cron.types import CronJob, CronPayload, CronSchedule
from nanobot.session.manager import SessionManager
from nanobot.triggers.local_store import LocalTriggerStore
from nanobot.webui.gateway_services import build_gateway_services

PROXY_ASSERTION_HEADER = "X-Ziggy-Proxy-Assertion"
ROOM_ID = "room_" + "c" * 32
ROOM_CHAT = "00000000-0000-4000-8000-00000000d004"
PARTICIPANT_ID = "participant_" + "d" * 32
CHAT_ID = "00000000-0000-4000-8000-00000000e005"
PROTECTED_ID = "sys-check"
DELETE_PATH = "/api/webui/automations/delete"
WS_ONLY = b"WebUI mutations require an authenticated WebSocket"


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
    def __init__(
        self,
        channel: WebSocketChannel,
        cron: CronService,
        triggers: LocalTriggerStore,
        token: str,
        job_id: str,
    ):
        self.channel = channel
        self.cron = cron
        self.triggers = triggers
        self.token = token
        self.job_id = job_id

    def reloaded_ids(self) -> set[str]:
        """Job ids as a fresh service reads them from the store on disk."""
        fresh = CronService(self.cron.store_path)
        return {job.id for job in fresh.list_jobs(include_disabled=True)}


@pytest.fixture(autouse=True)
def _isolate_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("nanobot.config.paths.get_data_dir", lambda: tmp_path)


@pytest.fixture
def env(tmp_path: Path) -> Iterator[_Env]:
    """A proxied gateway (as ziggy-control fronts it) with one chat reminder."""
    sessions = SessionManager(tmp_path / "ws")
    cron = CronService(tmp_path / "cron" / "jobs.json")
    triggers = LocalTriggerStore(tmp_path)
    reminder = cron.add_job(
        name="Water the ferns",
        schedule=CronSchedule(kind="every", every_ms=3_600_000),
        message="Remind me to water the ferns.",
        session_key=f"websocket:{CHAT_ID}",
        origin_channel="websocket",
        origin_chat_id=CHAT_ID,
    )
    cron.register_system_job(
        CronJob(
            id=PROTECTED_ID,
            name="system check",
            schedule=CronSchedule(kind="every", every_ms=1_800_000),
            payload=CronPayload(kind="system_event", message="system check"),
        )
    )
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
        session_manager=sessions,
        static_dist_path=None,
        workspace_path=tmp_path,
        default_restrict_to_workspace=False,
        runtime_model_name=None,
        runtime_surface="browser",
        runtime_capabilities_overrides=None,
        cron_service=cron,
        local_trigger_store=triggers,
    )
    channel = WebSocketChannel(config, MessageBus(), gateway=gateway)
    token = channel.gateway.http.tokens.issue_api_token(60)
    yield _Env(channel, cron, triggers, token, reminder.id)


def _request(
    path: str = DELETE_PATH,
    *,
    body: bytes | dict[str, Any] | None = None,
    method: str = "POST",
    token: str | None = None,
    proxied: bool = False,
) -> TransportRequest:
    headers = _Headers()
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if proxied:
        headers[PROXY_ASSERTION_HEADER] = "vouched"
    raw = json.dumps(body).encode() if isinstance(body, dict) else (body or b"")
    return TransportRequest(method=method, path=path, headers=headers, body=raw, raw_path=path)


async def _dispatch(env: _Env, request: TransportRequest) -> Any:
    return await env.channel._dispatch_http(_Connection(), request)


def _listed_ids(env: _Env) -> set[str]:
    return {job.id for job in env.cron.list_jobs(include_disabled=True)}


# -- Owner token deletes a normal reminder ----------------------------------


@pytest.mark.asyncio
async def test_owner_bearer_deletes_reminder(env: _Env) -> None:
    response = await _dispatch(env, _request(body={"id": env.job_id}, token=env.token))

    assert response.status_code == 200, response.body
    assert json.loads(bytes(response.body)) == {"deleted": True, "id": env.job_id}
    assert env.job_id not in _listed_ids(env)
    assert env.job_id not in env.reloaded_ids()
    assert PROTECTED_ID in env.reloaded_ids()

    # The list route agrees.
    listed = await _dispatch(
        env, _request("/api/webui/automations", method="GET", token=env.token)
    )
    assert listed.status_code == 200
    ids = {job["id"] for job in json.loads(bytes(listed.body))["jobs"]}
    assert env.job_id not in ids and PROTECTED_ID in ids


@pytest.mark.asyncio
async def test_owner_bearer_deletes_while_service_runs(env: _Env) -> None:
    """A started service persists through ``_save_store`` instead of the action log."""
    await env.cron.start()
    try:
        response = await _dispatch(env, _request(body={"id": env.job_id}, token=env.token))
        assert response.status_code == 200, response.body
        assert env.job_id not in env.reloaded_ids()
    finally:
        env.cron.stop()


@pytest.mark.asyncio
async def test_app_client_token_deletes(env: _Env) -> None:
    """The app's ``/auth/token`` value (``issue_client_token``) is an owner API bearer."""
    client_token = env.channel.gateway.http.tokens.issue_client_token(60)

    response = await _dispatch(env, _request(body={"id": env.job_id}, token=client_token))

    assert response.status_code == 200, response.body
    assert env.job_id not in env.reloaded_ids()


# -- Refusals by the shared delete action -----------------------------------


@pytest.mark.asyncio
async def test_protected_job_is_refused(env: _Env) -> None:
    response = await _dispatch(env, _request(body={"id": PROTECTED_ID}, token=env.token))

    assert response.status_code == 403, response.body
    assert bytes(response.body) == b"system automation is protected"
    assert PROTECTED_ID in env.reloaded_ids()


@pytest.mark.asyncio
async def test_unknown_id_is_404(env: _Env) -> None:
    response = await _dispatch(env, _request(body={"id": "nope0000"}, token=env.token))

    assert response.status_code == 404, response.body
    assert bytes(response.body) == b"automation not found"
    assert env.job_id in env.reloaded_ids()


@pytest.mark.asyncio
async def test_repeat_delete_is_404(env: _Env) -> None:
    first = await _dispatch(env, _request(body={"id": env.job_id}, token=env.token))
    assert first.status_code == 200, first.body

    second = await _dispatch(env, _request(body={"id": env.job_id}, token=env.token))

    assert second.status_code == 404, second.body
    assert bytes(second.body) == b"automation not found"


# -- Narrower than the WS action: agent_turn cron jobs only -----------------


@pytest.mark.asyncio
async def test_work_task_job_is_refused(env: _Env) -> None:
    work_job = env.cron.add_job(
        name="Nightly report",
        schedule=CronSchedule(kind="cron", expr="0 2 * * *"),
        message="Write the example report.",
        session_key=f"websocket:{CHAT_ID}",
        origin_channel="websocket",
        origin_chat_id=CHAT_ID,
        payload_kind="work_task",
    )

    response = await _dispatch(env, _request(body={"id": work_job.id}, token=env.token))

    assert response.status_code == 403, response.body
    assert bytes(response.body) == b"only chat reminders can be deleted here"
    assert work_job.id in env.reloaded_ids()


@pytest.mark.asyncio
async def test_local_trigger_id_is_404_and_trigger_kept(env: _Env) -> None:
    trigger = env.triggers.create(
        name="Build finished",
        channel="websocket",
        chat_id=CHAT_ID,
        session_key=f"websocket:{CHAT_ID}",
    )
    delivery = env.triggers.enqueue(trigger.id, "The example build is done.")
    assert delivery.path is not None and delivery.path.exists()

    response = await _dispatch(env, _request(body={"id": trigger.id}, token=env.token))

    assert response.status_code == 404, response.body
    assert bytes(response.body) == b"automation not found"
    assert LocalTriggerStore(env.triggers.workspace_path).get(trigger.id) is not None
    assert delivery.path.exists()


@pytest.mark.asyncio
async def test_id_shared_by_trigger_and_reminder_deletes_only_the_reminder(env: _Env) -> None:
    trigger = env.triggers.create(
        name="Shared id trigger",
        channel="websocket",
        chat_id=CHAT_ID,
        session_key=f"websocket:{CHAT_ID}",
    )
    delivery = env.triggers.enqueue(trigger.id, "Queued example message.")
    # A cron agent_turn job constructed by hand with the trigger's id. The WS
    # action would resolve this id to the trigger first.
    env.cron.register_system_job(
        CronJob(
            id=trigger.id,
            name="Same-id reminder",
            schedule=CronSchedule(kind="every", every_ms=3_600_000),
            payload=CronPayload(
                kind="agent_turn",
                message="Example reminder.",
                session_key=f"websocket:{CHAT_ID}",
                origin_channel="websocket",
                origin_chat_id=CHAT_ID,
            ),
        )
    )
    assert trigger.id in env.reloaded_ids()

    response = await _dispatch(env, _request(body={"id": trigger.id}, token=env.token))

    assert response.status_code == 200, response.body
    assert trigger.id not in env.reloaded_ids()
    assert LocalTriggerStore(env.triggers.workspace_path).get(trigger.id) is not None
    assert delivery.path is not None and delivery.path.exists()


# -- Credentials: exactly the session-delete gate ---------------------------


@pytest.mark.asyncio
async def test_missing_token_is_401(env: _Env) -> None:
    response = await _dispatch(env, _request(body={"id": env.job_id}))

    assert response.status_code == 401, response.body
    assert bytes(response.body) == b"Unauthorized"
    assert env.job_id in env.reloaded_ids()


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"{not json", b"x" * 8192, b'{"id": ""}'])
async def test_credentials_are_checked_before_the_body(env: _Env, body: bytes) -> None:
    response = await _dispatch(env, _request(body=body))

    assert response.status_code == 401, response.body
    assert bytes(response.body) == b"Unauthorized"


@pytest.mark.asyncio
async def test_wrong_token_is_401(env: _Env) -> None:
    response = await _dispatch(env, _request(body={"id": env.job_id}, token="nbwt_not-issued"))

    assert response.status_code == 401, response.body
    assert env.job_id in env.reloaded_ids()


@pytest.mark.asyncio
async def test_tenant_issue_secret_is_not_an_api_token(env: _Env) -> None:
    response = await _dispatch(
        env, _request(body={"id": env.job_id}, token="tenant-issue-secret")
    )

    assert response.status_code == 401, response.body
    assert env.job_id in env.reloaded_ids()


@pytest.mark.asyncio
async def test_expired_token_is_401(env: _Env) -> None:
    expired = env.channel.gateway.http.tokens.issue_api_token(-1)

    response = await _dispatch(env, _request(body={"id": env.job_id}, token=expired))

    assert response.status_code == 401, response.body
    assert env.job_id in env.reloaded_ids()


@pytest.mark.asyncio
@pytest.mark.parametrize("audience", ["webui", "client"])
async def test_websocket_handshake_only_token_is_401(env: _Env, audience: str) -> None:
    """A handshake token from ``issue_token`` is not in the API-token pool."""
    ws_token = env.channel.gateway.http.tokens.issue_token(60, audience=audience)

    response = await _dispatch(env, _request(body={"id": env.job_id}, token=ws_token))

    assert response.status_code == 401, response.body
    assert env.job_id in env.reloaded_ids()


@pytest.mark.asyncio
async def test_trusted_proxy_without_owner_token_is_401(env: _Env) -> None:
    proxied = _request(body={"id": env.job_id}, proxied=True)

    response = await _dispatch(env, proxied)

    assert getattr(proxied, "_nanobot_trusted_proxy_authenticated", False) is True
    assert response.status_code == 401, response.body
    assert env.job_id in env.reloaded_ids()


@pytest.mark.asyncio
async def test_room_credential_is_401(env: _Env) -> None:
    assert env.channel.rooms is not None
    room_token, _credential = env.channel.rooms.mint(
        room_id=ROOM_ID,
        chat_id=ROOM_CHAT,
        participant_id=PARTICIPANT_ID,
        display_name="Guest",
        role="participant",
    )

    response = await _dispatch(env, _request(body={"id": env.job_id}, token=room_token))

    assert response.status_code == 401, response.body
    assert env.job_id in env.reloaded_ids()


# -- Methods and other paths keep the base-branch answers -------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE", "PATCH"])
async def test_other_methods_keep_ws_only_405(env: _Env, method: str) -> None:
    response = await _dispatch(
        env,
        _request(f"{DELETE_PATH}?id={env.job_id}", method=method, token=env.token),
    )

    assert response.status_code == 405, response.body
    assert bytes(response.body) == WS_ONLY
    assert env.job_id in env.reloaded_ids()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/api/webui/automations/enable",
        "/api/webui/automations/disable",
        "/api/webui/automations/run",
        "/api/webui/automations/update",
        "/api/webui/skills/delete",
    ],
)
async def test_other_mutations_keep_ws_only_405(env: _Env, path: str) -> None:
    response = await _dispatch(
        env,
        _request(f"{path}?id={env.job_id}", body={"id": env.job_id}, token=env.token),
    )

    assert response.status_code == 405, response.body
    assert bytes(response.body) == WS_ONLY
    job = env.cron.get_job(env.job_id)
    assert job is not None and job.enabled is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        # (A single trailing slash is not a near miss: the router strips it
        # from every path before matching, as for all other routes.)
        "/api/webui/automations/delete/extra",
        "/api/webui/automations/delete/enable",
        "/api/webui/automations/deleted",
    ],
)
async def test_near_miss_paths_are_not_routed(env: _Env, path: str) -> None:
    response = await _dispatch(env, _request(path, body={"id": env.job_id}, token=env.token))

    assert response.status_code == 404, response.body
    assert bytes(response.body) == b"API route not found"
    assert env.job_id in env.reloaded_ids()


# -- Body validation ---------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b"{not json", b"invalid JSON body"),
        (b"[\"array\"]", b"invalid JSON body"),
        (b"[" * 2048 + b"]" * 2048, b"invalid JSON body"),
        (b"\xff\xfe", b"invalid JSON body"),
        (b"", b"missing or invalid automation id"),
        ({}, b"missing or invalid automation id"),
        ({"id": ""}, b"missing or invalid automation id"),
        ({"id": "   "}, b"missing or invalid automation id"),
        ({"id": 12345}, b"missing or invalid automation id"),
        ({"id": None}, b"missing or invalid automation id"),
        ({"id": "x" * 257}, b"missing or invalid automation id"),
    ],
)
async def test_malformed_body_is_400(env: _Env, body: Any, message: bytes) -> None:
    response = await _dispatch(env, _request(body=body, token=env.token))

    assert response.status_code == 400, response.body
    assert bytes(response.body) == message
    assert env.job_id in env.reloaded_ids()


@pytest.mark.asyncio
async def test_recursion_error_while_decoding_is_400(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deep nesting can exhaust the decoder's recursion limit inside 4096 bytes.

    On CPython 3.12 the C decoder parses 2048 nested arrays (the deepest that
    fits the size cap) without error, so the RecursionError is forced here; the
    real deep body is covered in ``test_malformed_body_is_400``.
    """

    def _too_deep(*_args: Any, **_kwargs: Any) -> Any:
        raise RecursionError("maximum recursion depth exceeded while decoding a JSON array")

    monkeypatch.setattr("nanobot.webui.ws_http.json.loads", _too_deep)

    response = await _dispatch(env, _request(body=b"[[[]]]", token=env.token))

    assert response.status_code == 400, response.body
    assert bytes(response.body) == b"invalid JSON body"
    monkeypatch.undo()
    assert env.job_id in env.reloaded_ids()


@pytest.mark.asyncio
async def test_oversized_body_is_413(env: _Env) -> None:
    body = {"id": env.job_id, "pad": "x" * 8192}

    response = await _dispatch(env, _request(body=body, token=env.token))

    assert response.status_code == 413, response.body
    assert env.job_id in env.reloaded_ids()


@pytest.mark.asyncio
async def test_query_id_cannot_select_the_job(env: _Env) -> None:
    """Only the body names the job; a query ``id`` is ignored."""
    response = await _dispatch(
        env,
        _request(f"{DELETE_PATH}?id={env.job_id}", body={}, token=env.token),
    )

    assert response.status_code == 400, response.body
    assert env.job_id in env.reloaded_ids()
