"""A streamable-HTTP MCP tool call that outlasts the HTTP read timeout.

Port of HKUDS/nanobot#6066.

A server that answers a tool call with one JSON response sends no bytes until
the tool is done. The HTTP client's read timeout was fixed at 30 s while a tool
call may run for ``tool_timeout`` seconds, so a call that took longer than 30 s
lost its response: httpx raised ``ReadTimeout`` inside the MCP SDK's transport
task, nothing was delivered to the session, and the caller waited out the rest
of ``tool_timeout`` to get "(MCP tool call timed out ...)" for a call the
server had already answered. The transport was gone after that, so the next
call on the server failed too.

These tests start a real FastMCP streamable-HTTP server in a child process and
shorten the transport's base timeouts to one second, so that a tool sleeping a
few seconds stands in for one running past 30 s.

Run:

    pytest tests/agent/test_mcp_http_read_timeout.py -v
"""

import asyncio
import multiprocessing
import socket
import time

import httpx
import pytest

from nanobot.agent.tools import mcp as mcp_module
from nanobot.agent.tools.mcp import MCPProvider, MCPToolWrapper
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.config.schema import MCPServerConfig
from nanobot.security import network as security_network

# Stands in for the transport's base timeouts (30 s, and 300 s for reads).
_SHORT_HTTP_TIMEOUT_SECONDS = 1.0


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
def mcp_server_url():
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


@pytest.fixture(autouse=True)
def allow_loopback_mcp_urls(monkeypatch: pytest.MonkeyPatch):
    """The test server runs on 127.0.0.1; allow nanobot to talk to it."""
    class TestPinnedDNSAsyncTransport(security_network.PinnedDNSAsyncTransport):
        _resolver_lock = asyncio.Lock()

    monkeypatch.setattr(mcp_module, "PinnedDNSAsyncTransport", TestPinnedDNSAsyncTransport)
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


@pytest.fixture(autouse=True)
def short_http_timeouts(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(mcp_module, "_HTTP_TIMEOUT", _SHORT_HTTP_TIMEOUT_SECONDS)
    monkeypatch.setattr(mcp_module, "_HTTP_READ_TIMEOUT", _SHORT_HTTP_TIMEOUT_SECONDS)


async def _connect(url: str, *, tool_timeout: int) -> tuple[MCPProvider, ToolRegistry, MCPToolWrapper]:
    registry = ToolRegistry()
    provider = MCPProvider(
        {
            "slow": MCPServerConfig(
                type="streamableHttp",
                url=url,
                tool_timeout=tool_timeout,
                enabled_tools=["*"],
            )
        },
        registry,
    )
    await asyncio.create_task(provider.connect())
    assert provider.connected_server_names == {"slow"}
    tool = registry.get("mcp_slow_slow_echo")
    assert isinstance(tool, MCPToolWrapper)
    return provider, registry, tool


@pytest.mark.asyncio
async def test_tool_call_longer_than_base_read_timeout_returns_its_result(mcp_server_url):
    """The read timeout follows ``tool_timeout``: the answer arrives when the tool is done."""
    tool_timeout = 8
    tool_seconds = 2.5  # well past the 1 s base read timeout, well inside tool_timeout
    provider, registry, tool = await _connect(mcp_server_url, tool_timeout=tool_timeout)
    try:
        started = time.monotonic()
        output = await asyncio.create_task(tool.execute(text="first", seconds=tool_seconds))
        elapsed = time.monotonic() - started

        assert "echo: first" in str(output)
        assert "timed out" not in str(output)
        # Delivered when the tool finished, not when tool_timeout ran out.
        assert tool_seconds <= elapsed < tool_timeout - 2

        # The connection survived: the next call needs no reconnect.
        output = await asyncio.create_task(tool.execute(text="second", seconds=0))
        assert "echo: second" in str(output)
        assert registry.get("mcp_slow_slow_echo") is tool
    finally:
        await asyncio.create_task(provider.aclose())


@pytest.mark.asyncio
async def test_tool_call_longer_than_tool_timeout_still_times_out(mcp_server_url):
    """``tool_timeout`` stays the bound for a call: a longer read timeout does not extend it."""
    tool_timeout = 2
    provider, _registry, tool = await _connect(mcp_server_url, tool_timeout=tool_timeout)
    try:
        started = time.monotonic()
        output = await asyncio.create_task(tool.execute(text="late", seconds=3.5))
        elapsed = time.monotonic() - started

        assert str(output) == f"(MCP tool call timed out after {tool_timeout}s)"
        assert tool_timeout <= elapsed < tool_timeout + 1
    finally:
        await asyncio.create_task(provider.aclose())
