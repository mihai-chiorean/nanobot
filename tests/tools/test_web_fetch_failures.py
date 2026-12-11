"""A failed ``web_fetch`` is a tool error that says whether to try again.

Before this, every failure came back as an ordinary string such as
``{"error": "Client error '404 Not Found' for url ...", "url": ...}`` (an
empty ``error`` for a timeout). The runtime recorded the call as ``ok``, and
the model could not tell "try again" from "this will never work": one chat
turn fetched 396 guessed URLs on one site, 369 of them HTTP 404, until the
200-step limit.
"""

from __future__ import annotations

import json
import socket
from unittest.mock import patch
from urllib.request import getproxies_environment

import httpx
import pytest

from nanobot.agent.tools import web as web_module
from nanobot.agent.tools.registry import is_tool_error_result
from nanobot.agent.tools.web import WebFetchTool
from nanobot.config.schema import WebFetchConfig

_URL = "https://example.com/paper/1234"


@pytest.fixture(autouse=True)
def _hermetic_network(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setattr("nanobot.security.network.getproxies", getproxies_environment)


def _resolve_public(hostname, port, family=0, type_=0):
    return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", 0))]


async def _fetch(monkeypatch: pytest.MonkeyPatch, handler) -> str:
    """Run one fetch of ``_URL`` against *handler* with no real network."""
    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    class TransportAsyncClient(real_async_client):
        def __init__(self, *args, **kwargs):
            kwargs.pop("proxy", None)
            kwargs.pop("transport", None)
            kwargs.pop("mounts", None)
            super().__init__(*args, transport=transport, **kwargs)

    monkeypatch.setattr("nanobot.agent.tools.web.httpx.AsyncClient", TransportAsyncClient)
    monkeypatch.setattr(web_module, "_pinned_dns_transport", lambda: object())
    tool = WebFetchTool(config=WebFetchConfig(use_jina_reader=False))
    with patch("nanobot.security.network.socket.getaddrinfo", _resolve_public):
        return await tool.execute(url=_URL)


def _status(code: int):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(code, request=request, text="<html>nope</html>")

    return handler


@pytest.mark.asyncio
async def test_a_missing_page_is_a_tool_error_that_says_not_to_guess(monkeypatch):
    result = await _fetch(monkeypatch, _status(404))

    assert is_tool_error_result(result)
    data = json.loads(result)
    assert data["url"] == _URL
    assert data["status"] == 404
    assert data["error"].startswith("HTTP 404 Not Found: this page does not exist.")
    assert "do not guess other URLs on this site" in data["error"]
    # The old text: httpx's own sentence and its documentation link.
    assert "Client error" not in data["error"]
    assert "developer.mozilla.org" not in data["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [401, 403])
async def test_a_refused_request_says_the_tool_is_anonymous_and_names_a_browser(
    monkeypatch, code
):
    result = await _fetch(monkeypatch, _status(code))

    assert is_tool_error_result(result)
    data = json.loads(result)
    assert data["status"] == code
    assert "the site refused this request" in data["error"]
    assert "web_fetch is anonymous (no login, no cookies)" in data["error"]
    assert "use a browser tool when one is available" in data["error"]


@pytest.mark.asyncio
async def test_a_rate_limited_request_says_to_stop_fetching_the_site(monkeypatch):
    result = await _fetch(monkeypatch, _status(429))

    assert is_tool_error_result(result)
    data = json.loads(result)
    assert data["status"] == 429
    assert "Stop fetching from this site for the rest of this turn" in data["error"]


@pytest.mark.asyncio
async def test_a_server_error_allows_one_later_retry(monkeypatch):
    result = await _fetch(monkeypatch, _status(503))

    assert is_tool_error_result(result)
    data = json.loads(result)
    assert data["status"] == 503
    assert "One later retry may work; do not retry in a loop." in data["error"]


@pytest.mark.asyncio
async def test_a_timeout_is_named_instead_of_an_empty_error(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        # httpx timeouts stringify to "", which is what the model used to see.
        raise httpx.ReadTimeout("", request=request)

    result = await _fetch(monkeypatch, handler)

    assert is_tool_error_result(result)
    data = json.loads(result)
    assert data["error"].startswith("Timed out: the site did not answer within 30 s.")
    assert "status" not in data


@pytest.mark.asyncio
async def test_a_blocked_address_is_a_tool_error_with_the_same_text():
    tool = WebFetchTool(config=WebFetchConfig(use_jina_reader=False))

    result = await tool.execute(url="http://169.254.169.254/latest/meta-data/")

    assert is_tool_error_result(result)
    data = json.loads(result)
    assert data["error"].startswith("URL validation failed:")


@pytest.mark.asyncio
async def test_a_successful_fetch_is_not_a_tool_error(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "text/plain"},
            text="hello",
        )

    result = await _fetch(monkeypatch, handler)

    assert not is_tool_error_result(result)
    data = json.loads(result)
    assert data["status"] == 200
    assert "hello" in data["text"]
