"""web_fetch refuses the results pages of general web search engines.

A scheduled run whose web_search kept failing (seven failures in a row) went
on to fetch search-engine results pages instead, 165 times in a row with a
new query and a growing offset each time, for example
``https://www.bing.com/search?q=<query>&format=rss&count=20&first=1151``. Bing
answered HTTP 200, so no failure guard saw anything, and the run used up its
200 steps. Those URLs also carry the query to an engine nobody configured,
which web_search's single pinned engine exists to prevent.

A results-page URL is refused before any network request (DNS included), as
a tool error in the JSON shape of every other fetch failure, and with text
that tells the model what to do instead. Ordinary pages on the same hosts are
still fetched, and a redirect that lands on a results page is refused there.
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

_QUERY = "python+asyncio+tutorial"

REFUSED = [
    # The exact shape from the scheduled run.
    f"https://www.bing.com/search?q={_QUERY}&format=rss&count=20&first=1151",
    f"https://bing.com/search?q={_QUERY}",
    f"https://cn.bing.com/search?q={_QUERY}",
    f"https://www.bing.com/news/search?q={_QUERY}",
    f"https://www.google.com/search?q={_QUERY}",
    f"https://google.com/search?q={_QUERY}&start=10",
    f"https://www.google.co.uk/search?q={_QUERY}",
    f"https://www.google.com/?q={_QUERY}",
    f"https://www.google.com/webhp?q={_QUERY}",
    f"https://news.google.com/rss/search?q={_QUERY}",
    f"https://duckduckgo.com/?q={_QUERY}",
    f"https://duckduckgo.com/html/?q={_QUERY}",
    f"https://html.duckduckgo.com/html/?q={_QUERY}",
    f"https://lite.duckduckgo.com/lite/?q={_QUERY}",
    f"https://search.brave.com/search?q={_QUERY}",
    f"https://search.brave.com/news?q={_QUERY}",
    f"https://www.ecosia.org/search?q={_QUERY}",
    f"https://search.yahoo.com/search?p={_QUERY}",
    f"https://uk.search.yahoo.com/search;_ylt=AwrExample?p={_QUERY}",
    f"https://yandex.ru/search/?text={_QUERY}",
    f"https://yandex.com/search/?text={_QUERY}",
    f"https://www.startpage.com/do/search?q={_QUERY}",
    f"https://www.startpage.com/sp/search?query={_QUERY}",
    f"https://www.mojeek.com/search?q={_QUERY}",
    f"https://www.baidu.com/s?wd={_QUERY}",
    f"https://www.baidu.com/s?word={_QUERY}",
    # Spellings the HTTP client or the server turn into the same request.
    f"https://WWW.BING.COM//Search/?q={_QUERY}",
    f"https://www.bing.com./search?q={_QUERY}",
    f"https://www.bing.com/%73earch?q={_QUERY}",
    f"https://www.bing.com/%53eArCh?q={_QUERY}",
    "https://www.bing.com/./search?q=python&format=rss&first=1151",
    "https://www.bing.com/%2E/search?q=python",
    "https://www.bing.com/%2e%2e/search?q=python",
    "https://www.bing.com/ignored/../search?q=python",
    "https://www.bing.com//search?q=python",
    "https://www\u3002bing.com/search?q=python",
    f"https://www.bing.com/search?%71={_QUERY}",
    # Reader proxies that would fetch a results page for us.
    f"https://r.jina.ai/https://www.bing.com/search?q={_QUERY}",
    f"https://r.jina.ai/www.google.com/search?q={_QUERY}",
    f"https://r.jina.ai/https%3A%2F%2Fduckduckgo.com%2F%3Fq%3D{_QUERY}",
]

ALLOWED = [
    "https://www.google.com/search/howsearchworks/",
    "https://www.bing.com/search",
    "https://www.bing.com/search?q=",
    "https://www.bing.com/search?form=QBLH",
    "https://www.google.com/search/about/",
    "https://www.bing.com/webmasters/help/webmaster-guidelines-30fba23a",
    "https://duckduckgo.com/about",
    "https://duckduckgo.com/",
    "https://www.google.com/intl/en/policies/",
    "https://www.google.com/",
    "https://www.google.com/url?q=https://example.com/page",
    "https://docs.google.com/document/d/1AbCdEf/edit",
    "https://news.google.com/rss/articles/CBMiExampleArticleId?oc=5",
    "https://search.brave.com/help/operators",
    "https://www.ecosia.org/blog",
    "https://www.yahoo.com/news/some-story.html",
    "https://www.mojeek.com/about",
    "https://google.blogspot.com/search?q=release",
    "https://example.com/search?q=python",
    "https://docs.python.org/3/search.html?q=asyncio",
    "https://r.jina.ai/https://docs.python.org/3/library/asyncio.html",
]


def _no_network(monkeypatch) -> list[str]:
    """Fail on any DNS lookup or HTTP client; return the record of attempts."""
    attempts: list[str] = []

    def resolve(*args, **kwargs):
        attempts.append(f"resolve {args[0] if args else ''}")
        raise AssertionError("web_fetch resolved a results-page URL")

    def validate(url):
        attempts.append(f"validate {url}")
        raise AssertionError("web_fetch validated (resolved) a results-page URL")

    class NoClient:
        def __init__(self, *args, **kwargs):
            attempts.append("http client")
            raise AssertionError("web_fetch opened an HTTP client for a results page")

    monkeypatch.setattr(web_module, "_resolve_url_safe", resolve)
    monkeypatch.setattr(web_module, "_validate_url_safe", validate)
    monkeypatch.setattr("nanobot.agent.tools.web.httpx.AsyncClient", NoClient)
    monkeypatch.setattr("nanobot.security.network.socket.getaddrinfo", resolve)
    return attempts


def _assert_results_page_refusal(result, url: str, *, redirected: bool = False) -> None:
    assert is_tool_error_result(result)
    assert result.retry_hint is False
    payload = json.loads(result)
    # The JSON shape of every other web_fetch failure.
    assert set(payload) == {"error", "url"}
    assert payload["url"] == url
    message = payload["error"]
    lead = "this URL leads to a" if redirected else "this URL is a"
    assert message.startswith(f"Not fetched: {lead} ")
    assert "web_fetch does not open search engine results pages." in message
    assert "nobody configured" not in message
    assert "Use web_search to search the web." in message
    assert (
        "If web_search is failing, web search is unavailable in this run: continue "
        "the task without it and say in your answer that web research was skipped."
    ) in message


@pytest.mark.asyncio
@pytest.mark.parametrize("url", REFUSED)
async def test_results_pages_are_refused_without_touching_the_network(monkeypatch, url):
    attempts = _no_network(monkeypatch)

    result = await WebFetchTool().execute(url=url)

    _assert_results_page_refusal(result, url)
    assert attempts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ALLOWED)
async def test_ordinary_pages_on_search_hosts_are_not_refused(monkeypatch, url):
    """The rule does not fire: the call goes on to URL validation."""
    validated: list[str] = []

    def validate(target):
        validated.append(target)
        return False, "stopped by the test before any request"

    monkeypatch.setattr(web_module, "_validate_url_safe", validate)

    result = await WebFetchTool().execute(url=url)

    assert validated == [url]
    payload = json.loads(result)
    assert payload["error"] == "URL validation failed: stopped by the test before any request"
    assert "Not fetched" not in payload["error"]


def _mock_web(monkeypatch, handler) -> list[httpx.Request]:
    """Route web_fetch's HTTP clients through *handler*; record every request."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setattr("nanobot.security.network.getproxies", getproxies_environment)
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    transport = httpx.MockTransport(record)
    real_async_client = httpx.AsyncClient

    class TransportAsyncClient(real_async_client):
        def __init__(self, *args, **kwargs):
            for key in ("proxy", "transport", "mounts"):
                kwargs.pop(key, None)
            super().__init__(*args, transport=transport, **kwargs)

    monkeypatch.setattr("nanobot.agent.tools.web.httpx.AsyncClient", TransportAsyncClient)
    monkeypatch.setattr(web_module, "_pinned_dns_transport", lambda: object())
    return seen


def _resolve_public(hostname, port, family=0, type_=0):
    return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", 0))]


_RESULTS_PAGE = f"https://www.bing.com/search?q={_QUERY}&format=rss"


def _redirect_to_results_page(request: httpx.Request) -> httpx.Response:
    if request.url.host == "short.example.org":
        return httpx.Response(302, headers={"location": _RESULTS_PAGE}, request=request)
    return httpx.Response(200, text="<rss></rss>", request=request)


@pytest.mark.asyncio
async def test_a_redirect_to_a_results_page_is_refused_before_it_is_followed(monkeypatch):
    seen = _mock_web(monkeypatch, _redirect_to_results_page)
    url = "https://short.example.org/r/abc"

    with patch("nanobot.security.network.socket.getaddrinfo", _resolve_public):
        result = await WebFetchTool(config=WebFetchConfig(use_jina_reader=False)).execute(url=url)

    _assert_results_page_refusal(result, url, redirected=True)
    assert [request.url.host for request in seen] == ["short.example.org"]


@pytest.mark.asyncio
async def test_the_readability_path_refuses_the_redirect_too(monkeypatch):
    """The second redirect walker (used when the preflight fails) checks every hop."""
    seen = _mock_web(monkeypatch, _redirect_to_results_page)

    with patch("nanobot.security.network.socket.getaddrinfo", _resolve_public):
        async with httpx.AsyncClient() as client:
            response, error = await web_module._get_with_safe_redirects(
                client, "https://short.example.org/r/abc",
            )

    assert response is None
    assert error is not None
    assert error.startswith("Not fetched: this URL leads to a Bing search results page.")
    assert [request.url.host for request in seen] == ["short.example.org"]


@pytest.mark.asyncio
async def test_a_redirect_to_an_ordinary_page_on_a_search_host_is_followed(monkeypatch):
    target = "https://www.bing.com/webmasters/help"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "short.example.org":
            return httpx.Response(302, headers={"location": target}, request=request)
        return httpx.Response(200, text="plain help page", request=request)

    seen = _mock_web(monkeypatch, handler)

    with patch("nanobot.security.network.socket.getaddrinfo", _resolve_public):
        result = await WebFetchTool(config=WebFetchConfig(use_jina_reader=False)).execute(
            url="https://short.example.org/r/help",
        )

    assert not is_tool_error_result(result)
    assert json.loads(result)["finalUrl"] == target
    assert "www.bing.com" in [request.url.host for request in seen]


@pytest.mark.asyncio
async def test_a_results_page_reached_through_jina_is_refused_and_not_returned(monkeypatch):
    """Jina may follow a redirect the local preflight never saw.

    The page answers the local preflight with HTTP 200, but Jina reports that
    it ended on a Bing results page. That request has already happened; the
    run must get a refused failure, not the results to loop on.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "r.jina.ai":
            return httpx.Response(
                200,
                json={"data": {
                    "url": _RESULTS_PAGE,
                    "title": "python asyncio tutorial - Search",
                    "content": "1. A result\n2. Another result",
                }},
                request=request,
            )
        return httpx.Response(200, text="<html><body>hello</body></html>", request=request)

    seen = _mock_web(monkeypatch, handler)
    url = "https://short.example.org/r/abc"

    with patch("nanobot.security.network.socket.getaddrinfo", _resolve_public):
        result = await WebFetchTool(config=WebFetchConfig(use_jina_reader=True)).execute(url=url)

    _assert_results_page_refusal(result, url, redirected=True)
    assert "Another result" not in result
    assert "r.jina.ai" in [request.url.host for request in seen]
