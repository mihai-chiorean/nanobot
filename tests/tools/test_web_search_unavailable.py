"""A failed web_search says search is unavailable, and stops hammering the provider.

A scheduled run's web_search failed seven times in a row, each answered with
the provider's error and the runtime's generic "try a different approach"
hint. The model took the hint and fetched search-engine results pages
instead, until the step limit.

Now a provider failure says that web search is unavailable, not to rephrase
or go through web_fetch, and to carry on without web research. ddgs's
"No results found." is ambiguous (a page with zero matches, or a request
DuckDuckGo did not answer), so on its own it stays a normal "no results".

Within one run a breaker opens after 2 hard failures in a row, or after 4
ambiguous empty answers in a row, with no success in between. While open,
web_search answers without calling the provider, except for one probe once
60 seconds have passed since the last real call; a probe that succeeds
closes it. A new run starts closed.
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
_OPEN_TAIL = (
    "web_search now answers without contacting the provider, apart from a check at "
    "most once a minute. Do not call web_search again in this run, and do not open "
    "search-engine results pages with web_fetch. Continue the task without web "
    "research and say in your answer that web research was skipped."
)
_OPEN_AFTER_FAILURES = (
    "Error: web search is unavailable in this run: the search provider failed 2 "
    "times in a row. " + _OPEN_TAIL
)
_NO_RESULTS_NOTE = "If every search in this run returns nothing, web search may be down."
_RETRY_HINT = "[Analyze the error above and try a different approach.]"
# Pinned here, not imported: the thresholds are the behaviour under test.
_HARD_FAILURE_LIMIT = 2
_NO_RESULTS_LIMIT = 4
_PROBE_INTERVAL_S = 60.0
_HIT = [{"title": "Asyncio docs", "href": "https://docs.python.org/3/library/asyncio.html", "body": "asyncio"}]


def _no_results():
    """What ddgs really does when no engine produced a result: it raises."""
    from ddgs.exceptions import DDGSException

    return DDGSException("No results found.")


def _refused():
    """A hard failure: the request itself failed."""
    from ddgs.exceptions import DDGSException

    return DDGSException("https://html.duckduckgo.com/html/ 403 Forbidden")


class _ScriptedDDGS:
    """Stands in for ``ddgs.DDGS``: answers from a script, counts calls."""

    calls: list[str] = []
    script: list[object] = []
    default: object = None

    def __init__(self, *args, **kwargs):
        pass

    def text(self, query, **kwargs):
        assert kwargs.get("backend") == "duckduckgo"
        if not query:
            # ddgs's own check, before any request.
            from ddgs.exceptions import DDGSException

            raise DDGSException("query is mandatory.")
        type(self).calls.append(query)
        outcome = type(self).script.pop(0) if type(self).script else type(self).default
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


@pytest.fixture
def ddgs(monkeypatch):
    _ScriptedDDGS.calls = []
    _ScriptedDDGS.script = []
    _ScriptedDDGS.default = _refused()
    monkeypatch.setattr("ddgs.DDGS", _ScriptedDDGS)
    return _ScriptedDDGS


@pytest.fixture
def clock(monkeypatch):
    """The breaker's clock, frozen until a test moves it."""
    now = {"t": 1_000.0}
    try:
        from nanobot.agent.tools import search_unavailable
    except ImportError:
        # Without the breaker there is no clock to replace; the tests then
        # fail on what they assert, which is how they show the change matters.
        return now
    monkeypatch.setattr(search_unavailable, "_monotonic", lambda: now["t"], raising=False)
    return now


def _ddg_tool() -> WebSearchTool:
    return WebSearchTool(config=WebSearchConfig(provider="duckduckgo"))


@pytest.mark.asyncio
async def test_ddgs_no_results_found_is_a_plain_no_results_with_a_hint(ddgs):
    """Ambiguous on its own: zero matches and a refused request look the same."""
    ddgs.script = [_no_results()]

    result = await _ddg_tool().execute("python asyncio tutorial", count=3)

    assert not is_tool_error_result(result)
    assert result == f"No results for: python asyncio tutorial\n\n{_NO_RESULTS_NOTE}"


@pytest.mark.asyncio
async def test_a_ddgs_failure_says_search_is_unavailable(ddgs):
    result = await _ddg_tool().execute("python asyncio tutorial", count=3)

    assert is_tool_error_result(result)
    assert result.retry_hint is False
    assert result == (
        "Error: web search is unavailable (DuckDuckGo search failed: "
        "https://html.duckduckgo.com/html/ 403 Forbidden). " + _GUIDANCE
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
async def test_a_structured_empty_result_is_a_plain_no_results(monkeypatch):
    async def empty(self, url, **kw):
        response = httpx.Response(200, json={"web": {"results": []}})
        response._request = httpx.Request("GET", url)
        return response

    monkeypatch.setattr(httpx.AsyncClient, "get", empty)
    brave = WebSearchTool(config=WebSearchConfig(provider="brave", api_key="key"))

    result = await brave.execute(query="python asyncio tutorial")

    assert result == "No results for: python asyncio tutorial"
    assert not is_tool_error_result(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["", "   "])
async def test_an_empty_query_is_an_argument_error_and_reaches_no_provider(ddgs, query):
    result = await _ddg_tool().execute(query)

    assert is_tool_error_result(result)
    assert result.startswith("Error: the search query is empty.")
    assert "unavailable" not in result
    assert ddgs.calls == []


@pytest.mark.asyncio
async def test_ddgs_query_is_mandatory_is_an_argument_error(ddgs):
    """ddgs's local check, if it ever sees a query this tool let through."""
    from ddgs.exceptions import DDGSException

    ddgs.script = [DDGSException("query is mandatory.")]

    result = await _ddg_tool().execute("python asyncio tutorial")

    assert result == "Error: the search query is empty."
    assert "unavailable" not in result


@pytest.mark.asyncio
async def test_an_argument_error_is_not_reported_as_search_down():
    tool = WebSearchTool(config=WebSearchConfig(provider="volcengine", api_key="key"))

    result = await tool.execute(query="python asyncio tutorial", timeRange="Yesterday")

    assert is_tool_error_result(result)
    assert result.startswith("Error: timeRange must be")
    assert "unavailable" not in result


def _registry(tool: WebSearchTool | None = None) -> ToolRegistry:
    tools = ToolRegistry()
    tools.register(tool or _ddg_tool())
    return tools


async def _run_searches(tools, queries, counts, arguments=None):
    """One model reply per query, through the runner's execution path."""
    results, events = [], []
    for index, query in enumerate(queries):
        batch_results, batch_events, fatal = await execute_tool_calls(
            tools,
            [ToolCallRequest(
                id=f"s{index}",
                name="web_search",
                arguments={"query": query, **(arguments or {})},
            )],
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


_QUERIES = [f"python asyncio tutorial part {n}" for n in range(1, 9)]


@pytest.mark.asyncio
async def test_after_two_hard_failures_the_provider_is_not_called_again(ddgs, clock):
    results, events = await _run_searches(_registry(), _QUERIES[:6], {})

    assert ddgs.calls == _QUERIES[:_HARD_FAILURE_LIMIT]
    for result in results[:2]:
        assert result.startswith("Error: web search is unavailable (DuckDuckGo")
        assert _RETRY_HINT not in result
    assert results[2:] == [_OPEN_AFTER_FAILURES] * 4
    assert [event["status"] for event in events] == ["error"] * 6
    assert events[-1]["detail"] == "web search unavailable in this run"


@pytest.mark.asyncio
async def test_two_queries_with_no_results_do_not_switch_search_off(ddgs, clock):
    """Two over-specific queries find nothing; a broader third one still runs."""
    ddgs.script = [_no_results(), _no_results(), _HIT]

    results, events = await _run_searches(_registry(), _QUERIES[:3], {})

    assert ddgs.calls == _QUERIES[:3]
    assert [event["status"] for event in events] == ["ok", "ok", "ok"]
    assert results[2].startswith("Results for: python asyncio tutorial part 3")


@pytest.mark.asyncio
async def test_four_empty_answers_in_a_row_open_the_breaker(ddgs, clock):
    ddgs.default = _no_results()

    results, events = await _run_searches(_registry(), _QUERIES[:7], {})

    assert ddgs.calls == _QUERIES[:_NO_RESULTS_LIMIT]
    assert all(r.endswith(_NO_RESULTS_NOTE) for r in results[:4])
    assert [event["status"] for event in events] == ["ok"] * 4 + ["error"] * 3
    assert results[4] == (
        "Error: web search is unavailable in this run: the search provider returned "
        "nothing for 4 different searches in a row. " + _OPEN_TAIL
    )


@pytest.mark.asyncio
async def test_a_success_resets_both_counts(ddgs, clock):
    ddgs.script = [
        _refused(), _no_results(), _no_results(), _no_results(), _HIT,
        _refused(), _no_results(), _no_results(), _no_results(), _HIT,
    ]

    _results, events = await _run_searches(_registry(), [f"q {n}" for n in range(10)], {})

    assert len(ddgs.calls) == 10
    assert events[4]["status"] == "ok" and events[9]["status"] == "ok"


@pytest.mark.asyncio
async def test_a_probe_goes_through_after_a_minute_and_a_success_closes(ddgs, clock):
    counts: dict[str, int] = {}
    tools = _registry()
    await _run_searches(tools, _QUERIES[:2], counts)  # two failures: open
    assert len(ddgs.calls) == 2

    clock["t"] += _PROBE_INTERVAL_S - 1
    results, _ = await _run_searches(tools, ["too early"], counts)
    assert len(ddgs.calls) == 2
    assert results[0] == _OPEN_AFTER_FAILURES

    clock["t"] += 1
    ddgs.script = [_HIT, _HIT]
    results, events = await _run_searches(tools, ["probe", "after the probe"], counts)
    assert ddgs.calls[2:] == ["probe", "after the probe"]
    assert [event["status"] for event in events] == ["ok", "ok"]


@pytest.mark.asyncio
async def test_a_failed_probe_is_answered_as_unavailable_and_waits_another_minute(
    ddgs, clock,
):
    counts: dict[str, int] = {}
    tools = _registry()
    await _run_searches(tools, _QUERIES[:2], counts)

    clock["t"] += _PROBE_INTERVAL_S
    results, events = await _run_searches(tools, ["probe", "right after"], counts)

    assert ddgs.calls[2:] == ["probe"]
    assert events[0]["status"] == "error"
    assert results[0] == (
        "Error: web search is unavailable in this run: the search provider failed 3 "
        "times in a row. " + _OPEN_TAIL
    )
    assert results[1].startswith("Error: web search is unavailable in this run")


@pytest.mark.asyncio
async def test_an_empty_probe_while_open_is_answered_as_unavailable(ddgs, clock):
    ddgs.default = _no_results()
    counts: dict[str, int] = {}
    tools = _registry()
    await _run_searches(tools, _QUERIES[:4], counts)

    clock["t"] += _PROBE_INTERVAL_S
    results, events = await _run_searches(tools, ["probe"], counts)

    assert ddgs.calls[-1] == "probe"
    assert events[0]["status"] == "error"
    assert results[0].startswith(
        "Error: web search is unavailable in this run: the search provider returned "
        "nothing for 5 different searches in a row."
    )


@pytest.mark.asyncio
async def test_a_later_run_tries_the_provider_again(ddgs, clock):
    tools = _registry()
    await _run_searches(tools, _QUERIES[:4], {})
    assert len(ddgs.calls) == 2

    ddgs.script = [_HIT]
    results, events = await _run_searches(tools, ["python asyncio tutorial"], {})

    assert len(ddgs.calls) == 3
    assert events[0]["status"] == "ok"
    assert results[0].startswith("Results for: python asyncio tutorial")


@pytest.mark.asyncio
async def test_argument_errors_do_not_open_the_breaker(ddgs, clock):
    counts: dict[str, int] = {}
    tools = _registry()
    await _run_searches(tools, ["", "  ", ""], counts)
    ddgs.script = [_HIT]

    results, _ = await _run_searches(tools, ["python asyncio tutorial"], counts)

    assert ddgs.calls == ["python asyncio tutorial"]
    assert results[0].startswith("Results for:")

    volcengine = _registry(
        WebSearchTool(config=WebSearchConfig(provider="volcengine", api_key="key"))
    )
    volc_counts: dict[str, int] = {}
    for n in range(3):
        results, _ = await _run_searches(
            volcengine, [f"python asyncio tutorial {n}"], volc_counts, {"timeRange": "Yesterday"},
        )
        assert "timeRange must be" in results[0]
        assert "in this run" not in results[0]
