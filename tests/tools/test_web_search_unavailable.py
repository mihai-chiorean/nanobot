"""A failed web_search says search is unavailable, and stops being retried.

A scheduled run's web_search failed seven times in a row, each answered with
the provider's error and the runtime's generic "try a different approach"
hint. The model took the hint and fetched search-engine results pages
instead, until the step limit.

Now every provider failure says that web search is unavailable, not to
rephrase or go through web_fetch, and to carry on without web research. After
two provider failures in a row in one run, further web_search calls in that
run are answered at once without calling the provider. A new run tries again.
"""

from __future__ import annotations

import httpx
import pytest

from nanobot.agent.hook import AgentHook, AgentHookContext
from nanobot.agent.tools.execution import execute_tool_calls
from nanobot.agent.tools.registry import ToolRegistry, is_tool_error_result
from nanobot.agent.tools.web import WebSearchTool
from nanobot.config.schema import WebSearchConfig
from nanobot.providers.base import ToolCallRequest

_GUIDANCE = (
    "Do not rephrase the query and search again, and do not open search-engine "
    "results pages with web_fetch. Continue the task without web research and say "
    "in your answer that web research was skipped."
)
_RUN_ANSWER = (
    "Error: web search is unavailable for the rest of this run: it failed 2 times "
    "in a row, so web_search no longer contacts the search provider in this run. "
    "Do not call web_search again in this run, and do not open search-engine "
    "results pages with web_fetch. Continue the task without web research and say "
    "in your answer that web research was skipped."
)
_RETRY_HINT = "[Analyze the error above and try a different approach.]"
# Pinned here, not imported: the number of provider calls is the behaviour
# under test.
_SEARCH_FAILURE_LIMIT = 2


class _ScriptedDDGS:
    """Stands in for ``ddgs.DDGS``: answers from a script, counts calls."""

    calls: list[str] = []
    script: list[object] = []

    def __init__(self, *args, **kwargs):
        pass

    def text(self, query, **kwargs):
        assert kwargs.get("backend") == "duckduckgo"
        type(self).calls.append(query)
        outcome = type(self).script.pop(0) if type(self).script else type(self).default
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    default: object = None


@pytest.fixture
def ddgs(monkeypatch):
    from ddgs.exceptions import DDGSException

    _ScriptedDDGS.calls = []
    _ScriptedDDGS.script = []
    _ScriptedDDGS.default = DDGSException("No results found.")
    monkeypatch.setattr("ddgs.DDGS", _ScriptedDDGS)
    return _ScriptedDDGS


def _ddg_tool() -> WebSearchTool:
    return WebSearchTool(config=WebSearchConfig(provider="duckduckgo"))


@pytest.mark.asyncio
async def test_ddgs_no_results_found_says_search_is_unavailable(ddgs):
    """ddgs's "No results found." from the one pinned engine is a failure."""
    result = await _ddg_tool().execute("python asyncio tutorial", count=3)

    assert is_tool_error_result(result)
    assert result.retry_hint is False
    assert result == (
        "Error: web search is unavailable (DuckDuckGo search failed: no readable "
        "results; with the single pinned engine this usually means DuckDuckGo refused "
        "the request or changed its results page, and it does not show that nothing "
        "matches the query). " + _GUIDANCE
    )


@pytest.mark.asyncio
async def test_a_ddgs_timeout_says_search_is_unavailable(ddgs):
    from ddgs.exceptions import TimeoutException

    ddgs.script = [TimeoutException("https://html.duckduckgo.com/html/ timed out")]

    result = await _ddg_tool().execute("python asyncio tutorial")

    assert result == (
        "Error: web search is unavailable (DuckDuckGo search failed: timed out). "
        + _GUIDANCE
    )


@pytest.mark.asyncio
async def test_an_http_provider_failure_gets_the_same_guidance(monkeypatch):
    async def server_error(self, url, **kw):
        response = httpx.Response(500, json={})
        response._request = httpx.Request("GET", url)
        return response

    monkeypatch.setattr(httpx.AsyncClient, "get", server_error)
    tool = WebSearchTool(config=WebSearchConfig(provider="brave", api_key="key"))

    result = await tool.execute(query="python asyncio tutorial")

    assert is_tool_error_result(result)
    assert result.startswith("Error: web search is unavailable (")
    assert result.endswith(_GUIDANCE)


@pytest.mark.asyncio
async def test_a_genuine_empty_result_is_not_an_error(monkeypatch, ddgs):
    async def empty(self, url, **kw):
        response = httpx.Response(200, json={"web": {"results": []}})
        response._request = httpx.Request("GET", url)
        return response

    monkeypatch.setattr(httpx.AsyncClient, "get", empty)
    brave = WebSearchTool(config=WebSearchConfig(provider="brave", api_key="key"))
    result = await brave.execute(query="python asyncio tutorial")
    assert result == "No results for: python asyncio tutorial"
    assert not is_tool_error_result(result)

    # An empty list from ddgs (it raises instead today) is not a failure either.
    ddgs.script = [[]]
    result = await _ddg_tool().execute("python asyncio tutorial")
    assert result == "No results for: python asyncio tutorial"
    assert not is_tool_error_result(result)


@pytest.mark.asyncio
async def test_an_argument_error_is_not_reported_as_search_down():
    tool = WebSearchTool(config=WebSearchConfig(provider="volcengine", api_key="key"))

    result = await tool.execute(query="python asyncio tutorial", timeRange="Yesterday")

    assert is_tool_error_result(result)
    assert result.startswith("Error: timeRange must be")
    assert "unavailable" not in result


def _search_registry() -> ToolRegistry:
    tools = ToolRegistry()
    tools.register(_ddg_tool())
    return tools


async def _run_searches(tools, queries, counts):
    """One model reply per query, through the runner's execution path."""
    results, events = [], []
    for index, query in enumerate(queries):
        batch_results, batch_events, fatal = await execute_tool_calls(
            tools,
            [ToolCallRequest(id=f"s{index}", name="web_search", arguments={"query": query})],
            concurrent=False,
            external_lookup_counts=counts,
            workspace_violation_counts={},
            hook=AgentHook(),
            context=AgentHookContext(iteration=index, messages=[]),
        )
        assert fatal is None
        results.extend(batch_results)
        events.extend(batch_events)
    return results, events


_QUERIES = [f"python asyncio tutorial part {n}" for n in range(1, 7)]


@pytest.mark.asyncio
async def test_after_two_failures_the_provider_is_not_called_again_in_the_run(ddgs):
    counts: dict[str, int] = {}

    results, events = await _run_searches(_search_registry(), _QUERIES, counts)

    assert len(ddgs.calls) == _SEARCH_FAILURE_LIMIT
    assert ddgs.calls == _QUERIES[:2]
    for result in results[:2]:
        assert result.startswith("Error: web search is unavailable (DuckDuckGo")
        assert _RETRY_HINT not in result
    for result in results[2:]:
        assert result == _RUN_ANSWER
    assert [event["status"] for event in events] == ["error"] * len(_QUERIES)
    assert events[-1]["detail"] == "web search unavailable for the rest of this run"


@pytest.mark.asyncio
async def test_a_later_run_tries_the_provider_again(ddgs):
    tools = _search_registry()
    await _run_searches(tools, _QUERIES, {})
    assert len(ddgs.calls) == 2

    ddgs.script = [[{"title": "Asyncio docs", "href": "https://docs.python.org/3/library/asyncio.html", "body": "asyncio"}]]
    results, events = await _run_searches(tools, ["python asyncio tutorial"], {})

    assert len(ddgs.calls) == 3
    assert events[0]["status"] == "ok"
    assert results[0].startswith("Results for: python asyncio tutorial")


@pytest.mark.asyncio
async def test_a_success_between_failures_starts_the_count_again(ddgs):
    from ddgs.exceptions import DDGSException

    hit = [{"title": "Asyncio docs", "href": "https://docs.python.org/3/library/asyncio.html", "body": "asyncio"}]
    ddgs.script = [DDGSException("No results found."), hit, DDGSException("No results found."), hit]

    results, _events = await _run_searches(_search_registry(), _QUERIES[:4], {})

    assert len(ddgs.calls) == 4
    assert [result.startswith("Results for:") for result in results] == [False, True, False, True]


@pytest.mark.asyncio
async def test_repeated_argument_errors_do_not_open_the_breaker():
    tools = ToolRegistry()
    tools.register(WebSearchTool(config=WebSearchConfig(provider="volcengine", api_key="key")))
    counts: dict[str, int] = {}

    for index in range(3):
        results, _events, _fatal = await execute_tool_calls(
            tools,
            [ToolCallRequest(
                id=f"v{index}",
                name="web_search",
                arguments={"query": f"python asyncio tutorial {index}", "timeRange": "Yesterday"},
            )],
            concurrent=False,
            external_lookup_counts=counts,
            workspace_violation_counts={},
            hook=AgentHook(),
            context=AgentHookContext(iteration=index, messages=[]),
        )
        assert "timeRange must be" in results[0]
        assert "for the rest of this run" not in results[0]
