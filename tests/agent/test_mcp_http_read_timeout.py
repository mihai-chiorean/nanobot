"""HTTP timeouts of the streamable-HTTP MCP client.

Port of HKUDS/nanobot#6066, limited to the tool call's own response and to
the tool timeout.

A server that answers a tool call with one JSON response sends no bytes until
the tool is done. With one 30 s read timeout for every request, a call that
took longer than 30 s lost its response: httpx raised ``ReadTimeout`` inside
the MCP SDK's transport task, nothing was delivered to the session, and the
caller waited out the rest of ``tool_timeout`` to get "(MCP tool call timed
out ...)" for a call the server had already answered.

Only the ``tools/call`` request may wait longer, and only as long as the tool
timeout. Session setup, the notification stream and the DELETE that ends a
session keep the 30 s bound: a reconnect runs outside a call's
``tool_timeout``, so a server that hangs on one of those requests must not hold
the caller for minutes.

The tests never patch the client's timeout values. They compress time in the
HTTP transport instead: every read timeout the client asks for is divided by a
fixed factor before it is applied. A client that asks for 30 s on a tool call
therefore fails here the same way it fails in real time.

Most tests use an in-memory server behind the real MCP SDK client. One uses a
real FastMCP server in a child process, to show that httpx applies the
per-request timeout on a real connection.

Run:

    pytest tests/agent/test_mcp_http_read_timeout.py -v
"""

import asyncio
import json
import multiprocessing
import socket
import time
from typing import NamedTuple

import httpx
import pytest

from nanobot.agent.tools import mcp as mcp_module
from nanobot.agent.tools.mcp import MCPProvider, MCPToolWrapper
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.config.schema import MCPServerConfig
from nanobot.security import network as security_network

# The read timeout of every request except a tool call, in real seconds.
_BASE_READ_SECONDS = 30.0
# A tool timeout well above it, for the calls that have to outlast it.
_LONG_TOOL_TIMEOUT = 600
# A failing test must not wait out ``_LONG_TOOL_TIMEOUT``.
_TEST_DEADLINE_SECONDS = 15.0

# In-memory server: a read timeout of N seconds expires after N / 60 seconds.
_FAKE_TIME_SCALE = 60.0
# Real server: N / 20, so that the 30 s base becomes 1.5 s.
_REAL_TIME_SCALE = 20.0

_FAKE_URL = "https://mcp.example.test/mcp"
_TOOL_NAME = "mcp_demo_slow_echo"


class _SeenRequest(NamedTuple):
    http_method: str
    rpc_method: str | None
    read_timeout: float | None


class _InMemoryMCPServer(httpx.AsyncBaseTransport):
    """Just enough of a streamable-HTTP MCP server, as an httpx transport.

    Every tool call is answered with one JSON body after ``tool_seconds``. Each
    request is recorded with the read timeout the client asked for, and that
    timeout is enforced, compressed by ``_FAKE_TIME_SCALE``.
    """

    def __init__(self) -> None:
        self.seen: list[_SeenRequest] = []
        self.tool_seconds = 0.0
        self.hang_on_delete = False
        self._live_sessions: set[str] = set()
        self._session_count = 0

    def expire_sessions(self) -> None:
        """Forget every session: the next request on one gets HTTP 404."""
        self._live_sessions.clear()

    def read_timeouts(self, http_method: str, rpc_method: str | None = None) -> list[float | None]:
        return [
            request.read_timeout
            for request in self.seen
            if request.http_method == http_method and request.rpc_method == rpc_method
        ]

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content) if request.method == "POST" else {}
        read_timeout = (request.extensions.get("timeout") or {}).get("read")
        self.seen.append(_SeenRequest(request.method, payload.get("method"), read_timeout))
        try:
            async with asyncio.timeout(
                None if read_timeout is None else read_timeout / _FAKE_TIME_SCALE
            ):
                return await self._respond(request, payload)
        except TimeoutError:
            raise httpx.ReadTimeout("no response within the read timeout", request=request)

    async def _respond(self, request: httpx.Request, payload: dict) -> httpx.Response:
        session_id = request.headers.get("mcp-session-id")
        if request.method == "GET":
            # Decline the optional notification stream.
            return httpx.Response(405, headers={"Allow": "POST, DELETE"}, request=request)
        if request.method == "DELETE":
            if self.hang_on_delete:
                await asyncio.Event().wait()
            self._live_sessions.discard(session_id or "")
            return httpx.Response(200, request=request)

        method = payload.get("method")
        if method == "initialize":
            self._session_count += 1
            session_id = f"session-{self._session_count}"
            self._live_sessions.add(session_id)
            return self._result(request, payload, session_id, {
                "protocolVersion": payload["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "in-memory-demo", "version": "1.0"},
            })
        if session_id not in self._live_sessions:
            return httpx.Response(404, request=request)
        if "id" not in payload:
            return httpx.Response(202, request=request)
        if method == "tools/list":
            return self._result(request, payload, session_id, {"tools": [{
                "name": "slow_echo",
                "description": "Wait, then echo the text.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
                "annotations": {"readOnlyHint": True},
            }]})
        if method == "tools/call":
            await asyncio.sleep(self.tool_seconds)
            text = payload["params"]["arguments"]["text"]
            return self._result(request, payload, session_id, {
                "content": [{"type": "text", "text": f"echo: {text}"}],
                "isError": False,
            })
        if method == "ping":
            return self._result(request, payload, session_id, {})
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": payload["id"],
                "error": {"code": -32601, "message": "Method not found"},
            },
            request=request,
        )

    @staticmethod
    def _result(
        request: httpx.Request, payload: dict, session_id: str, result: dict
    ) -> httpx.Response:
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": payload["id"], "result": result},
            headers={"mcp-session-id": session_id},
            request=request,
        )


@pytest.fixture
def in_memory_server(monkeypatch: pytest.MonkeyPatch) -> _InMemoryMCPServer:
    """Route the MCP client's HTTP traffic to an in-memory server."""
    server = _InMemoryMCPServer()

    async def reachable(_url: str, **_kwargs: object) -> bool:
        return True

    monkeypatch.setattr(mcp_module, "PinnedDNSAsyncTransport", lambda **_kwargs: server)
    monkeypatch.setattr(mcp_module, "_probe_http_url", reachable)
    monkeypatch.setattr(
        mcp_module, "validate_url_target", lambda url, *, allow_loopback=False: (True, "")
    )
    monkeypatch.setattr(mcp_module, "httpx_env_proxy_mounts", lambda: {})
    return server


async def _connect(
    url: str, *, tool_timeout: int
) -> tuple[MCPProvider, ToolRegistry, MCPToolWrapper]:
    registry = ToolRegistry()
    provider = MCPProvider(
        {
            "demo": MCPServerConfig(
                type="streamableHttp",
                url=url,
                tool_timeout=tool_timeout,
                enabled_tools=["*"],
                # slow_echo is read-only; trust that, so a call that finds its
                # session gone is repeated after the reconnect.
                trust_annotations=True,
            )
        },
        registry,
    )
    await asyncio.create_task(provider.connect())
    assert provider.connected_server_names == {"demo"}
    tool = registry.get(_TOOL_NAME)
    assert isinstance(tool, MCPToolWrapper)
    return provider, registry, tool


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_timeout", "expected_tool_call_read"),
    [
        (10, _BASE_READ_SECONDS),  # never below the timeout every other request has
        (30, _BASE_READ_SECONDS),  # the default tool timeout: nothing changes
        (240, 240.0),
        (600, 600.0),
    ],
)
async def test_only_the_tool_call_read_timeout_follows_the_tool_timeout(
    in_memory_server: _InMemoryMCPServer, tool_timeout: int, expected_tool_call_read: float
):
    provider, _registry, tool = await _connect(_FAKE_URL, tool_timeout=tool_timeout)
    output = await asyncio.create_task(tool.execute(text="first"))
    assert "echo: first" in str(output)
    await asyncio.create_task(provider.aclose())

    server = in_memory_server
    assert server.read_timeouts("POST", "tools/call") == [expected_tool_call_read]
    # Everything else the client sent keeps the short bound.
    others = [request for request in server.seen if request.rpc_method != "tools/call"]
    assert {(request.http_method, request.rpc_method) for request in others} >= {
        ("POST", "initialize"),
        ("POST", "notifications/initialized"),
        ("POST", "tools/list"),
        ("DELETE", None),
    }
    assert [request for request in others if request.read_timeout != _BASE_READ_SECONDS] == []


@pytest.mark.asyncio
async def test_tool_call_longer_than_the_base_read_timeout_returns_its_result(
    in_memory_server: _InMemoryMCPServer,
):
    """A call that outlasts 30 s (compressed: 0.5 s) still delivers its answer."""
    server = in_memory_server
    provider, registry, tool = await _connect(_FAKE_URL, tool_timeout=_LONG_TOOL_TIMEOUT)
    try:
        server.tool_seconds = 3 * _BASE_READ_SECONDS / _FAKE_TIME_SCALE  # "90 s"
        async with asyncio.timeout(_TEST_DEADLINE_SECONDS):
            output = await asyncio.create_task(tool.execute(text="first"))
        assert "echo: first" in str(output)

        # The connection survived: the next call needs no reconnect.
        server.tool_seconds = 0.0
        async with asyncio.timeout(_TEST_DEADLINE_SECONDS):
            output = await asyncio.create_task(tool.execute(text="second"))
        assert "echo: second" in str(output)
        assert registry.get(_TOOL_NAME) is tool
        assert server.read_timeouts("POST", "initialize") == [_BASE_READ_SECONDS]
    finally:
        await asyncio.create_task(provider.aclose())


@pytest.mark.asyncio
async def test_tool_call_that_never_answers_ends_at_the_tool_timeout(
    in_memory_server: _InMemoryMCPServer,
):
    """``tool_timeout`` stays the bound for the caller."""
    server = in_memory_server
    provider, _registry, tool = await _connect(_FAKE_URL, tool_timeout=1)
    try:
        server.tool_seconds = 3600.0
        async with asyncio.timeout(_TEST_DEADLINE_SECONDS):
            output = await asyncio.create_task(tool.execute(text="late"))
        assert str(output) == "(MCP tool call timed out after 1s)"
    finally:
        await asyncio.create_task(provider.aclose())


@pytest.mark.asyncio
async def test_hung_session_delete_after_404_is_bounded_by_the_base_timeout(
    in_memory_server: _InMemoryMCPServer,
):
    """Reconnect cleanup must not inherit the tool call's read timeout.

    The server forgets the session, so the next tool call gets HTTP 404 and the
    client reconnects. Closing the old transport sends DELETE, and the server
    never answers it. That wait runs outside the call's ``tool_timeout``; it has
    to end at the 30 s base timeout (compressed: 0.5 s), not at the tool call's
    read timeout (600 s; compressed: 10 s).
    """
    server = in_memory_server
    server.hang_on_delete = True
    provider, registry, tool = await _connect(_FAKE_URL, tool_timeout=_LONG_TOOL_TIMEOUT)
    try:
        output = await asyncio.create_task(tool.execute(text="first"))
        assert "echo: first" in str(output)

        server.expire_sessions()
        started = time.monotonic()
        async with asyncio.timeout(2 * _LONG_TOOL_TIMEOUT / _FAKE_TIME_SCALE):
            output = await asyncio.create_task(tool.execute(text="second"))
        elapsed = time.monotonic() - started

        assert "echo: second" in str(output)
        assert registry.get(_TOOL_NAME) is not tool  # it did reconnect
        # The hung DELETE was given up at the base timeout ...
        assert server.read_timeouts("DELETE") == [_BASE_READ_SECONDS]
        # ... and the requests that set the new session up have the same bound.
        assert server.read_timeouts("POST", "initialize") == [_BASE_READ_SECONDS] * 2
        assert server.read_timeouts("POST", "tools/list") == [_BASE_READ_SECONDS] * 2
        # The caller has its answer in about 0.5 s. Half of the 10 s that the
        # tool call's read timeout would have cost leaves a wide margin.
        assert elapsed < _LONG_TOOL_TIMEOUT / _FAKE_TIME_SCALE / 2
    finally:
        server.hang_on_delete = False
        await asyncio.create_task(provider.aclose())


# ── one test against a real server ──


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _run_mcp_server(port: int, ready_event: multiprocessing.Event) -> None:
    """FastMCP server target for ``multiprocessing.Process``.

    ``json_response=True``: a tool call is answered with a single JSON body
    when the tool returns, with no bytes on the wire before that.
    """
    import uvicorn
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("SlowToolDemo", json_response=True, port=port)

    @mcp.tool()
    async def slow_echo(text: str, seconds: float) -> str:
        """Wait, then echo the text."""
        await asyncio.sleep(seconds)
        return f"echo: {text}"

    ready_event.set()
    uvicorn.run(mcp.streamable_http_app(), host="127.0.0.1", port=port, log_level="warning")


async def _wait_for_server(url: str, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
                response = await client.get(url, headers={"Accept": "application/json"})
                if response.status_code < 500:
                    return True
        except Exception:
            await asyncio.sleep(0.1)
    return False


@pytest.fixture(scope="module")
def real_server_url():
    """Start the slow-tool MCP server and yield its URL."""
    ctx = multiprocessing.get_context("spawn")
    port = _free_port()
    ready_event = ctx.Event()
    process = ctx.Process(target=_run_mcp_server, args=(port, ready_event), daemon=True)
    process.start()
    ready_event.wait(timeout=10.0)

    url = f"http://127.0.0.1:{port}/mcp"
    if not asyncio.run(_wait_for_server(url, timeout=10.0)):
        process.terminate()
        process.join(timeout=5.0)
        pytest.skip(f"MCP test server failed to start on {url}")

    yield url

    process.terminate()
    process.join(timeout=5.0)
    if process.is_alive():
        process.kill()
        process.join(timeout=2.0)


@pytest.fixture
def compressed_loopback_transport(monkeypatch: pytest.MonkeyPatch):
    """Let nanobot reach 127.0.0.1, with every read timeout divided by ``_REAL_TIME_SCALE``."""

    class CompressedReadTimeoutTransport(security_network.PinnedDNSAsyncTransport):
        _resolver_lock = asyncio.Lock()

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            timeout = dict(request.extensions.get("timeout") or {})
            if timeout.get("read") is not None:
                timeout["read"] = timeout["read"] / _REAL_TIME_SCALE
                request.extensions["timeout"] = timeout
            return await super().handle_async_request(request)

    monkeypatch.setattr(mcp_module, "PinnedDNSAsyncTransport", CompressedReadTimeoutTransport)
    monkeypatch.setattr(
        mcp_module,
        "validate_url_target",
        lambda url, *, allow_loopback=False: (True, ""),
    )
    monkeypatch.setattr(
        mcp_module,
        "resolve_url_target",
        lambda url, *, allow_loopback=False: (True, "", ("127.0.0.1",)),
    )
    monkeypatch.setattr(
        security_network,
        "resolve_url_target",
        lambda url, *, allow_loopback=False: (True, "", ("127.0.0.1",)),
    )
    monkeypatch.setattr(mcp_module, "env_proxy_applies_to_url", lambda url: False)
    monkeypatch.setattr(mcp_module, "httpx_env_proxy_mounts", lambda: {})


@pytest.mark.asyncio
async def test_real_server_tool_call_longer_than_the_base_read_timeout_returns_its_result(
    real_server_url, compressed_loopback_transport
):
    """httpx honours the per-request read timeout on a real connection.

    The 30 s base timeout is 1.5 s here and the tool takes 3 s.
    """
    provider, registry, tool = await _connect(real_server_url, tool_timeout=_LONG_TOOL_TIMEOUT)
    try:
        async with asyncio.timeout(_TEST_DEADLINE_SECONDS):
            output = await asyncio.create_task(tool.execute(text="first", seconds=3))
        assert "echo: first" in str(output)

        async with asyncio.timeout(_TEST_DEADLINE_SECONDS):
            output = await asyncio.create_task(tool.execute(text="second", seconds=0))
        assert "echo: second" in str(output)
        assert registry.get(_TOOL_NAME) is tool
    finally:
        await asyncio.create_task(provider.aclose())
