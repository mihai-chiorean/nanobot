"""Runs where web search is down: finish the work, do not loop on search engines.

A scheduled run called web_search seven times; every call failed. The model
then fetched search-engine results pages with web_fetch, 165 times in a row,
each with a different query and a growing offset
(``https://www.bing.com/search?q=<query>&format=rss&count=20&first=1151``).
Bing answered HTTP 200, so the failing-call guard never counted anything, and
the run hit the 200-step limit without starting the last steps of its job.

With the change, those fetches are refused before any request; refusals are
failures, so the failing-call guard ends a model that ignores them. web_search
stops calling the provider after two failures in a row, and its answers tell
the model to carry on without web research, so a model that does carry on
finishes its other work.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from agent.runner_helpers import make_run_spec
from nanobot.agent.runner import AgentRunner
from nanobot.agent.tools.base import Tool
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.agent.tools.web import WebFetchTool, WebSearchTool
from nanobot.config.schema import AgentDefaults, WebFetchConfig, WebSearchConfig
from nanobot.providers.base import LLMProvider, LLMResponse, LLMUsage, ToolCallRequest

_FAILING_TOOL_STOP_PREFIX = "This run stopped because a tool kept failing"
_FAILING_SITE_STOP_THRESHOLD = 15
_RETRY_HINT = "[Analyze the error above and try a different approach.]"
_RUN_ANSWER_START = "Error: web search is unavailable for the rest of this run"


def _usage() -> LLMUsage:
    return LLMUsage.reported(input_tokens=5, output_tokens=2)


def _provider(
    responses: list[LLMResponse], *, report: str | None = None,
) -> tuple[MagicMock, list[dict]]:
    """Replay *responses*; a request without tools gets *report*, if given."""
    provider = MagicMock(spec=LLMProvider)
    requests: list[dict] = []

    async def chat_stream_with_retry(*, messages, tools=None, **kwargs):
        requests.append({"messages": [dict(m) for m in messages], "tools": tools})
        if tools is None and report is not None:
            return _final(report)
        if not responses:
            raise AssertionError("provider called beyond the scripted responses")
        return responses.pop(0)

    provider.chat_stream_with_retry = chat_stream_with_retry
    provider.may_add_hosted_tools.return_value = False
    return provider, requests


def _call(index: int, name: str, arguments: dict[str, Any]) -> LLMResponse:
    return LLMResponse(
        content=None,
        tool_calls=[ToolCallRequest(id=f"call-{index}", name=name, arguments=arguments)],
        usage=_usage(),
    )


def _final(text: str) -> LLMResponse:
    return LLMResponse(content=text, tool_calls=[], usage=_usage())


class _SaveNote(Tool):
    """The job's real work: always succeeds."""

    saved: list[str]

    def __init__(self) -> None:
        self.saved = []

    @property
    def name(self) -> str:
        return "save_note"

    @property
    def description(self) -> str:
        return "save a note"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        }

    async def execute(self, **kwargs: Any) -> Any:
        self.saved.append(kwargs["text"])
        return "saved"


@pytest.fixture
def search_down(monkeypatch) -> list[str]:
    """ddgs fails every query the way it does today; returns the queries it got."""
    from ddgs.exceptions import DDGSException

    calls: list[str] = []

    class BrokenDDGS:
        def __init__(self, *args, **kwargs):
            pass

        def text(self, query, **kwargs):
            calls.append(query)
            raise DDGSException("No results found.")

    monkeypatch.setattr("ddgs.DDGS", BrokenDDGS)
    return calls


@pytest.fixture
def no_http(monkeypatch) -> list[str]:
    """Record (and refuse) every HTTP client or DNS lookup web_fetch attempts."""
    from nanobot.agent.tools import web as web_module

    attempts: list[str] = []

    class NoClient:
        def __init__(self, *args, **kwargs):
            attempts.append("http client")
            raise AssertionError("no HTTP request is expected")

    def no_dns(*args, **kwargs):
        attempts.append("dns")
        raise AssertionError("no DNS lookup is expected")

    monkeypatch.setattr("nanobot.agent.tools.web.httpx.AsyncClient", NoClient)
    monkeypatch.setattr(web_module, "_validate_url_safe", no_dns)
    monkeypatch.setattr(web_module, "_resolve_url_safe", no_dns)
    return attempts


@pytest.fixture
def bing_answers(monkeypatch) -> list[str]:
    """Search engines answer HTTP 200, as Bing did; returns every host contacted.

    Nothing leaves the process: HTTP goes to a mock transport and DNS to a
    stub that records the name.
    """
    import socket
    from urllib.request import getproxies_environment

    import httpx

    from nanobot.agent.tools import web as web_module

    contacted: list[str] = []
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setattr("nanobot.security.network.getproxies", getproxies_environment)

    def answer(request: httpx.Request) -> httpx.Response:
        contacted.append(f"http {request.url.host}")
        return httpx.Response(
            200,
            headers={"content-type": "application/rss+xml"},
            text="<rss><channel><item><title>A result</title></item></channel></rss>",
            request=request,
        )

    transport = httpx.MockTransport(answer)
    real_async_client = httpx.AsyncClient

    class TransportAsyncClient(real_async_client):
        def __init__(self, *args, **kwargs):
            for key in ("proxy", "transport", "mounts"):
                kwargs.pop(key, None)
            super().__init__(*args, transport=transport, **kwargs)

    def resolve(hostname, port, family=0, type_=0):
        contacted.append(f"dns {hostname}")
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", 0))]

    monkeypatch.setattr("nanobot.agent.tools.web.httpx.AsyncClient", TransportAsyncClient)
    monkeypatch.setattr(web_module, "_pinned_dns_transport", lambda: object())
    monkeypatch.setattr("nanobot.security.network.socket.getaddrinfo", resolve)
    return contacted


def _registry() -> tuple[ToolRegistry, _SaveNote]:
    tools = ToolRegistry()
    tools.register(WebSearchTool(config=WebSearchConfig(provider="duckduckgo")))
    tools.register(WebFetchTool(config=WebFetchConfig(use_jina_reader=False)))
    note = _SaveNote()
    tools.register(note)
    return tools, note


def _spec(provider, tools, *, max_iterations: int = 200):
    return make_run_spec(
        provider,
        initial_messages=[{"role": "user", "content": "run the scheduled job"}],
        tools=tools,
        model="test-model",
        max_iterations=max_iterations,
        max_tool_result_chars=AgentDefaults().max_tool_result_chars,
    )


def _tool_messages(messages: list[dict]) -> list[dict]:
    return [m for m in messages if m.get("role") == "tool"]


@pytest.mark.asyncio
async def test_failed_searches_then_results_page_fetches_end_far_below_the_limit(
    search_down, bing_answers,
):
    """The scheduled run's shape: 7 failed searches, then results-page fetches.

    Bing answers every fetch with HTTP 200, as it did. Before the change the
    script below ran to the step limit: 7 searches, then 193 fetches, every one
    sent to Bing.
    """
    searches = [
        _call(n, "web_search", {"query": f"python asyncio tutorial {n}"}) for n in range(7)
    ]
    fetches = [
        _call(
            100 + n,
            "web_fetch",
            {"url": (
                f"https://www.bing.com/search?q=python+asyncio+tutorial+{n}"
                f"&format=rss&count=20&first={1 + 50 * n}"
            )},
        )
        for n in range(193)
    ]
    report = "Web research was skipped: search was unavailable."
    # The model would go on fetching to the limit; only the stop's report request
    # (sent without tools) gets an answer instead of the next fetch.
    provider, requests = _provider(searches + fetches, report=report)
    tools, _note = _registry()

    result = await AgentRunner().run(_spec(provider, tools))

    # Not one HTTP request or DNS lookup for a results page.
    assert bing_answers == [], f"{len(bing_answers)} DNS lookups and requests: {set(bing_answers)}"
    # Two provider calls, then web_search answers by itself.
    assert len(search_down) == 2
    # 7 searches, 15 refused fetches, then the one no-tools report: not 200 steps.
    assert len(requests) == 7 + _FAILING_SITE_STOP_THRESHOLD + 1
    assert requests[-1]["tools"] is None

    tool_messages = _tool_messages(result.messages)
    search_results = [str(m["content"]) for m in tool_messages if m["name"] == "web_search"]
    fetch_results = [str(m["content"]) for m in tool_messages if m["name"] == "web_fetch"]
    assert all(r.startswith("Error: web search is unavailable") for r in search_results)
    assert all(r.startswith(_RUN_ANSWER_START) for r in search_results[2:])
    assert len(fetch_results) == _FAILING_SITE_STOP_THRESHOLD
    assert all("Not fetched: this URL is a Bing search results page" in r for r in fetch_results)
    # Nothing tells the model to "try a different approach" after these.
    assert not any(_RETRY_HINT in r for r in search_results + fetch_results)

    # A model that ignores the refusals is ended by the failing-call guard.
    assert result.stop_reason == "incomplete_response"
    assert result.final_content is not None
    assert result.final_content.startswith(
        f"{_FAILING_TOOL_STOP_PREFIX}: `web_fetch` failed 15 times in a row for bing.com"
    )
    assert result.final_content.endswith(report)


@pytest.mark.asyncio
async def test_a_job_with_optional_research_finishes_its_other_steps(search_down, no_http):
    """Search is down for the whole run; the job's other steps still get done.

    The model keeps calling web_search at each step, as a job's instructions
    might tell it to, but also does the work. Search failures alone do not end
    the run, and after two of them the provider is not called again.
    """
    steps = 8
    script: list[LLMResponse] = []
    for step in range(steps):
        script.append(_call(2 * step, "web_search", {"query": f"python asyncio step {step}"}))
        script.append(_call(2 * step + 1, "save_note", {"text": f"step {step} done"}))
    answer = "All steps done. Web research was skipped: web search was unavailable."
    provider, requests = _provider(script + [_final(answer)])
    tools, note = _registry()

    result = await AgentRunner().run(_spec(provider, tools))

    assert result.stop_reason == "completed"
    assert result.final_content == answer
    assert note.saved == [f"step {step} done" for step in range(steps)]
    assert len(search_down) == 2
    assert len(requests) == 2 * steps + 1
    search_results = [
        str(m["content"]) for m in _tool_messages(result.messages) if m["name"] == "web_search"
    ]
    assert len(search_results) == steps
    assert all(r.startswith(_RUN_ANSWER_START) for r in search_results[2:])


@pytest.mark.asyncio
async def test_a_later_run_calls_the_provider_again(search_down, no_http):
    tools, _note = _registry()
    first, _ = _provider([
        _call(n, "web_search", {"query": f"python asyncio tutorial {n}"}) for n in range(4)
    ] + [_final("Web research was skipped.")])
    await AgentRunner().run(_spec(first, tools))
    assert len(search_down) == 2

    second, _ = _provider([
        _call(0, "web_search", {"query": "python asyncio tutorial"}),
        _final("Web research was skipped."),
    ])
    result = await AgentRunner().run(_spec(second, tools))

    assert len(search_down) == 3
    first_result = str(_tool_messages(result.messages)[0]["content"])
    assert first_result.startswith("Error: web search is unavailable (DuckDuckGo")
