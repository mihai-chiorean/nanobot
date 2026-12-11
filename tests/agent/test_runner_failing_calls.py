"""Failing-call guard: a tool that keeps failing ends the run early.

Production, 2026-12-10: after ``web_search`` returned nothing, one chat turn
fetched 396 guessed URLs on one site, two per model step. 27 answered, then
367 in a row were HTTP 404, until the 200-step limit thirteen minutes later.
Every URL was different, so neither the repeated-lookup throttle (same URL)
nor the repeated-exec guard (same command, same output) applied. Saved
sessions hold seven more runs of the same shape: 91 to 198 consecutive
failures of web_fetch on one site or of web_search, each to the step limit.

The guard counts consecutive failed calls of web_fetch and web_search only,
per tool and per tool and site. The result that reaches the note threshold
(5 on one site, 10 for a tool) says plainly that this will not work in this
run; at 15 and 20 the run ends with a fixed reason and one bounded no-tools
report, the same way the repeated-exec stop does. Every other tool is left
alone: a missing file or a refused command is an answer, not a malfunction.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent.runner_helpers import make_run_spec
from nanobot.agent.runner import AgentRunner
from nanobot.agent.tools.base import Tool, ToolResult
from nanobot.agent.tools.filesystem import ReadFileTool
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.config.schema import AgentDefaults
from nanobot.providers.base import LLMProvider, LLMResponse, LLMUsage, ToolCallRequest

_MAX_TOOL_RESULT_CHARS = AgentDefaults().max_tool_result_chars
# Pinned here, not imported: the thresholds and the stop line's first words
# are the behaviour under test (the cron failure class keys on the prefix).
_FAILING_SITE_NOTE_THRESHOLD = 5
_FAILING_SITE_STOP_THRESHOLD = 15
_FAILING_TOOL_NOTE_THRESHOLD = 10
_FAILING_TOOL_STOP_THRESHOLD = 20
_FAILING_TOOL_STOP_PREFIX = "This run stopped because a tool kept failing"
_SITE_NOTE = "times in a row for papers.example.org in this run"
_TOOL_NOTE = "times in a row in this run. Stop calling it this way"
_REPORT_MARKER = "Tools are now disabled"
_NOT_FOUND = '{"error": "HTTP 404 Not Found: this page does not exist.", "status": 404}'
_BROWSER_TOOL = "mcp_ziggy_browser_read_page"


def _usage() -> LLMUsage:
    return LLMUsage.reported(input_tokens=5, output_tokens=2)


def _provider(responses: list[LLMResponse]) -> tuple[MagicMock, list[dict]]:
    """Provider stub replaying *responses* in order while recording requests."""
    provider = MagicMock(spec=LLMProvider)
    requests: list[dict] = []

    async def chat_stream_with_retry(*, messages, tools=None, **kwargs):
        requests.append({
            "messages": [dict(message) for message in messages],
            "tools": tools,
            "retry_mode": kwargs.get("retry_mode"),
        })
        if not responses:
            raise AssertionError("provider called beyond the scripted responses")
        return responses.pop(0)

    provider.chat_stream_with_retry = chat_stream_with_retry
    provider.may_add_hosted_tools.return_value = False
    return provider, requests


def _registry(outcome, *, definitions: list[dict] | None = None) -> MagicMock:
    """Tool registry whose ``execute`` returns ``outcome(name, params)``."""
    tools = MagicMock()
    tools.get_definitions.return_value = definitions or []

    async def execute(name, params):
        return outcome(name, params)

    tools.execute = AsyncMock(side_effect=execute)
    return tools


def _spec(
    provider: MagicMock,
    tools: Any,
    *,
    max_iterations: int = 60,
    max_tool_result_chars: int = _MAX_TOOL_RESULT_CHARS,
    workspace: Any = None,
):
    return make_run_spec(
        provider,
        initial_messages=[{"role": "user", "content": "find the papers"}],
        tools=tools,
        model="test-model",
        max_iterations=max_iterations,
        max_tool_result_chars=max_tool_result_chars,
        workspace=workspace,
    )


def _calls(index: int, *calls: tuple[str, dict]) -> LLMResponse:
    return LLMResponse(
        content=None,
        tool_calls=[
            ToolCallRequest(id=f"call-{index}-{n}", name=name, arguments=arguments)
            for n, (name, arguments) in enumerate(calls)
        ],
        usage=_usage(),
    )


def _fetch(index: int, host: str = "papers.example.org") -> LLMResponse:
    """One web_fetch of a URL that is different on every step."""
    return _calls(index, ("web_fetch", {"url": f"https://{host}/abs/{index}"}))


def _final(text: str) -> LLMResponse:
    return LLMResponse(content=text, tool_calls=[], usage=_usage())


def _tool_results(request: dict) -> list[str]:
    return [str(m.get("content", "")) for m in request["messages"] if m.get("role") == "tool"]


def _always_fails(_name, _params):
    return ToolResult.error(_NOT_FOUND)


class _FakeFetchTool(Tool):
    """``web_fetch`` stand-in for a real registry: /missing/ URLs fail, others answer."""

    @property
    def name(self) -> str:
        return "web_fetch"

    @property
    def description(self) -> str:
        return "fetch a URL"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        }

    @property
    def read_only(self) -> bool:
        return True

    async def execute(self, **kwargs: Any) -> Any:
        if "/missing/" in kwargs["url"]:
            return ToolResult.error(_NOT_FOUND)
        return '{"status": 200, "text": "page"}'


@pytest.mark.asyncio
async def test_failures_on_one_site_get_a_plain_note_then_stop_the_run():
    """Different URL every time, same site, every call fails: note at 5, stop at 15."""
    report = "Found: nothing usable.\nNot reached: papers.example.org.\nNext: search instead."
    provider, requests = _provider(
        [_fetch(index) for index in range(1, 40)][: _FAILING_SITE_STOP_THRESHOLD]
        + [_final(report)]
    )
    tools = _registry(_always_fails)

    result = await AgentRunner().run(_spec(provider, tools))

    # Fifteen failing calls, then one no-tools report request: not 60 steps.
    assert tools.execute.await_count == _FAILING_SITE_STOP_THRESHOLD
    assert len(requests) == _FAILING_SITE_STOP_THRESHOLD + 1
    assert requests[-1]["tools"] is None
    assert requests[-1]["retry_mode"] == "single"
    assert _REPORT_MARKER in requests[-1]["messages"][-1]["content"]

    # The fifth failed result carries the note; the first four do not.
    seen_after_four = _tool_results(requests[_FAILING_SITE_NOTE_THRESHOLD - 1])
    assert not any(_SITE_NOTE in text for text in seen_after_four)
    seen_after_five = _tool_results(requests[_FAILING_SITE_NOTE_THRESHOLD])
    assert f"`web_fetch` has now failed 5 {_SITE_NOTE}" in seen_after_five[-1]
    assert "papers.example.org cannot be read with `web_fetch` in this run" in seen_after_five[-1]
    assert "stop calling it for this site, including with other URLs" in seen_after_five[-1]

    assert result.stop_reason == "incomplete_response"
    assert result.final_content is not None
    assert result.final_content.startswith(
        f"{_FAILING_TOOL_STOP_PREFIX}: `web_fetch` failed 15 times in a row for "
        "papers.example.org, and was called again after being told that site could "
        "not be read."
    )
    assert result.final_content.endswith(report)
    assert result.error == result.final_content
    assert result.messages[-1] == {"role": "assistant", "content": result.final_content}


@pytest.mark.asyncio
async def test_the_site_note_names_the_browser_tool_when_one_is_offered():
    provider, requests = _provider(
        [_fetch(index) for index in range(1, _FAILING_SITE_NOTE_THRESHOLD + 1)]
        + [_final("stopping here")]
    )
    tools = _registry(
        _always_fails,
        definitions=[
            {"type": "function", "function": {"name": "web_fetch"}},
            {"type": "function", "function": {"name": _BROWSER_TOOL}},
        ],
    )

    result = await AgentRunner().run(_spec(provider, tools))

    note = _tool_results(requests[-1])[-1]
    assert (
        f"If the site needs a login or blocks plain requests, `{_BROWSER_TOOL}` can "
        "open it; that does not help for pages that do not exist."
    ) in note
    # The model stopped on its own after the note: an ordinary completed turn.
    assert result.stop_reason == "completed"
    assert result.final_content == "stopping here"


@pytest.mark.asyncio
async def test_no_browser_tool_is_named_when_none_is_offered():
    provider, requests = _provider(
        [_fetch(index) for index in range(1, _FAILING_SITE_NOTE_THRESHOLD + 1)]
        + [_final("stopping here")]
    )
    tools = _registry(
        _always_fails,
        definitions=[{"type": "function", "function": {"name": "web_fetch"}}],
    )

    await AgentRunner().run(_spec(provider, tools))

    note = _tool_results(requests[-1])[-1]
    assert _SITE_NOTE in note
    assert "browser" not in note


@pytest.mark.asyncio
async def test_a_success_resets_the_streak_and_a_new_one_needs_the_full_thresholds():
    """Five failures (note), one success, then a fresh streak: note at its 5th, stop at its 15th."""
    succeed_on = _FAILING_SITE_NOTE_THRESHOLD + 1
    steps = succeed_on + _FAILING_SITE_STOP_THRESHOLD
    provider, requests = _provider(
        [_fetch(index) for index in range(1, steps + 1)] + [_final("Not reached.")]
    )
    calls = {"n": 0}

    def outcome(_name, _params):
        calls["n"] += 1
        if calls["n"] == succeed_on:
            return '{"status": 200, "text": "page"}'
        return ToolResult.error(_NOT_FOUND)

    tools = _registry(outcome)

    result = await AgentRunner().run(_spec(provider, tools))

    # The first streak reached the note, and the model was sent it.
    first_note = _tool_results(requests[_FAILING_SITE_NOTE_THRESHOLD])[-1]
    assert f"`web_fetch` has now failed 5 {_SITE_NOTE}" in first_note
    # The success started the count again: four fresh failures carry no note.
    fresh = succeed_on + _FAILING_SITE_NOTE_THRESHOLD
    assert "has now failed" not in _tool_results(requests[fresh - 1])[-1]
    # The fifth fresh failure is "5 in a row", not 10.
    assert f"`web_fetch` has now failed 5 {_SITE_NOTE}" in _tool_results(requests[fresh])[-1]
    # Without the reset the run would end ten calls after the first note
    # (call 16); it ends at the fresh streak's fifteenth failure (call 21).
    assert tools.execute.await_count == steps
    assert result.stop_reason == "incomplete_response"
    assert result.final_content is not None
    assert result.final_content.startswith(
        f"{_FAILING_TOOL_STOP_PREFIX}: `web_fetch` failed 15 times in a row for "
        "papers.example.org"
    )


@pytest.mark.asyncio
async def test_a_run_that_mixes_successes_and_failures_is_never_stopped():
    """Fourteen failures then a success, three times over: three notes, no stop."""
    streak = _FAILING_SITE_STOP_THRESHOLD - 1
    steps = 3 * (streak + 1)
    provider, requests = _provider(
        [_fetch(index) for index in range(1, steps + 1)] + [_final("report")]
    )
    calls = {"n": 0}

    def mostly_fails(_name, _params):
        calls["n"] += 1
        if calls["n"] % (streak + 1) == 0:
            return '{"status": 200, "text": "page"}'
        return ToolResult.error(_NOT_FOUND)

    tools = _registry(mostly_fails)

    result = await AgentRunner().run(_spec(provider, tools))

    assert tools.execute.await_count == steps
    assert result.stop_reason == "completed"
    assert result.final_content == "report"
    # The guard was counting: each streak got as far as "14 in a row".
    seen = _tool_results(requests[-1])
    assert sum(f"has now failed 14 {_SITE_NOTE}" in text for text in seen) == 3
    assert not any("has now failed 15" in text for text in seen)


@pytest.mark.asyncio
async def test_other_tools_succeeding_does_not_hide_a_failing_tool():
    """web_fetch fails every time while write_file succeeds in between."""
    responses: list[LLMResponse] = []
    for index in range(1, _FAILING_SITE_STOP_THRESHOLD + 1):
        responses.append(_fetch(index))
        responses.append(_calls(100 + index, ("write_file", {"path": "notes.md", "content": "x"})))
    provider, requests = _provider(responses)

    def outcome(name, _params):
        return ToolResult.error(_NOT_FOUND) if name == "web_fetch" else "written"

    tools = _registry(outcome)

    result = await AgentRunner().run(_spec(provider, tools))

    # The fifteenth failed fetch stops the run before the write that would follow.
    assert tools.execute.await_count == 2 * _FAILING_SITE_STOP_THRESHOLD - 1
    assert result.stop_reason == "incomplete_response"
    assert result.final_content is not None
    assert result.final_content.startswith(_FAILING_TOOL_STOP_PREFIX)


@pytest.mark.asyncio
async def test_parallel_failures_get_the_note_before_any_stop():
    """Sixteen failing fetches in one reply pass both thresholds at once."""
    batch = [("web_fetch", {"url": f"https://papers.example.org/abs/{n}"}) for n in range(16)]
    provider, requests = _provider([_calls(1, *batch), _calls(2, batch[0]), _final("unused")])
    tools = _registry(_always_fails)

    result = await AgentRunner().run(_spec(provider, tools))

    # The first reply is not stopped: the model had not seen the note yet.
    assert len(requests) >= 2
    first_results = _tool_results(requests[1])
    assert sum(_SITE_NOTE in text for text in first_results) == 1
    assert f"failed 16 {_SITE_NOTE}" in first_results[-1]
    # It was told, and called the site again: now the run ends.
    assert tools.execute.await_count == 17
    assert result.stop_reason == "incomplete_response"
    assert result.final_content is not None
    assert "`web_fetch` failed 17 times in a row for papers.example.org" in result.final_content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "alternative",
    [
        (_BROWSER_TOOL, "https://papers.example.org/abs"),
        ("web_fetch", "https://mirror.example.net/abs"),
    ],
    ids=["browser", "another-site"],
)
async def test_a_model_that_heeds_the_note_is_not_stopped_for_the_old_streak(alternative):
    """Sixteen parallel failures, the note, then the model switches and succeeds."""
    tool, base = alternative
    batch = [("web_fetch", {"url": f"https://papers.example.org/abs/{n}"}) for n in range(16)]
    provider, requests = _provider(
        [_calls(1, *batch)]
        + [_calls(index, (tool, {"url": f"{base}/{index}"})) for index in range(2, 6)]
        + [_final("Read through the alternative.")]
    )

    def outcome(name, params):
        if name == "web_fetch" and "papers.example.org" in params["url"]:
            return ToolResult.error(_NOT_FOUND)
        return '{"status": 200, "text": "page"}'

    tools = _registry(outcome)

    result = await AgentRunner().run(_spec(provider, tools))

    assert f"failed 16 {_SITE_NOTE}" in _tool_results(requests[1])[-1]
    # No further failure on that site: its streak ends nothing.
    assert tools.execute.await_count == 20
    assert result.stop_reason == "completed"
    assert result.final_content == "Read through the alternative."


@pytest.mark.asyncio
async def test_a_success_through_repaired_arguments_resets_the_site_count():
    """14 failures, a success sent as {"arguments": {"url": ...}}, one failure: no stop."""
    tools = ToolRegistry()
    tools.register(_FakeFetchTool())
    site = "https://papers.example.org"
    provider, requests = _provider(
        [_calls(index, ("web_fetch", {"url": f"{site}/missing/{index}"})) for index in range(1, 15)]
        + [_calls(15, ("web_fetch", {"arguments": {"url": f"{site}/abs/15"}}))]
        + [_calls(16, ("web_fetch", {"url": f"{site}/missing/16"}))]
        + [_final("Read one page.")]
    )

    result = await AgentRunner().run(_spec(provider, tools))

    statuses = [event["status"] for event in result.tool_events]
    assert statuses == ["error"] * 14 + ["ok", "error"]
    # The call after the success is the first of a new streak: no note, no stop.
    assert "has now failed" not in _tool_results(requests[-1])[-1]
    assert result.stop_reason == "completed"
    assert result.final_content == "Read one page."


@pytest.mark.asyncio
@pytest.mark.parametrize("persisted", [False, True], ids=["truncated", "saved-preview"])
async def test_the_note_survives_an_oversized_error_body(tmp_path, persisted):
    """A 40,000-character error is cut to 16,000 or saved with a head preview."""
    provider, requests = _provider(
        [_fetch(index) for index in range(1, _FAILING_SITE_STOP_THRESHOLD + 1)]
        + [_final("Not reached.")]
    )
    tools = _registry(lambda _n, _p: ToolResult.error("E" * 40_000))

    result = await AgentRunner().run(
        _spec(provider, tools, workspace=tmp_path if persisted else None)
    )

    # The body was cut, and the model was still sent the whole note with the
    # fifth failure.
    fifth = _tool_results(requests[_FAILING_SITE_NOTE_THRESHOLD])[-1]
    assert len(fifth) < 40_000
    assert f"`web_fetch` has now failed 5 {_SITE_NOTE}" in fifth
    assert "The run will be stopped if these calls keep failing.]" in fifth
    assert result.stop_reason == "incomplete_response"
    assert tools.execute.await_count == _FAILING_SITE_STOP_THRESHOLD


@pytest.mark.asyncio
async def test_a_note_the_model_was_never_sent_cannot_end_the_run():
    """With a result budget too small for the note, no streak may stop the run."""
    steps = 2 * _FAILING_SITE_STOP_THRESHOLD
    provider, requests = _provider(
        [_fetch(index) for index in range(1, steps + 1)] + [_final("gave up")]
    )
    tools = _registry(_always_fails)

    result = await AgentRunner().run(_spec(provider, tools, max_tool_result_chars=80))

    # Every note was cut before the model saw it whole.
    assert not any(
        "will be stopped if these calls keep failing" in text
        for request in requests
        for text in _tool_results(request)
    )
    assert tools.execute.await_count == steps
    assert result.stop_reason == "completed"
    assert result.final_content == "gave up"


@pytest.mark.asyncio
async def test_an_inventory_of_optional_files_that_do_not_exist_completes(tmp_path):
    """25 daily files, none there: each miss is an answer, with the real read tool."""
    tools = ToolRegistry()
    tools.register(ReadFileTool(workspace=tmp_path, allowed_dir=tmp_path))
    days = 25
    provider, requests = _provider(
        [
            _calls(day, ("read_file", {"path": f"journal/2026-11-{day:02d}.md"}))
            for day in range(1, days + 1)
        ]
        + [_final("No entries in the first 25 days.")]
    )

    result = await AgentRunner().run(_spec(provider, tools))

    assert [event["status"] for event in result.tool_events] == ["error"] * days
    assert not any("has now failed" in text for text in _tool_results(requests[-1]))
    assert result.stop_reason == "completed"
    assert result.final_content == "No entries in the first 25 days."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "arguments", "error"),
    [
        ("exec", {"command": "test -f build/out"}, "Error: Command blocked by safety guard"),
        ("mcp_notes_search", {"limit": "ten"}, "Error: Invalid parameters: limit must be integer"),
        ("write_file", {"path": "notes.md", "content": "x"}, "Error: approval denied"),
    ],
    ids=["exec", "mcp-validation", "approval-denied"],
)
async def test_failures_of_other_tools_never_stop_the_run(tool, arguments, error):
    """Only web_fetch and web_search are watched; 25 failures elsewhere end nothing."""
    failures = 25
    provider, requests = _provider(
        [_calls(index, (tool, {**arguments, "n": index})) for index in range(1, failures + 1)]
        + [_final("done")]
    )
    tools = _registry(lambda _n, _p: ToolResult.error(error))

    result = await AgentRunner().run(_spec(provider, tools))

    assert tools.execute.await_count == failures
    assert not any("has now failed" in text for text in _tool_results(requests[-1]))
    assert result.stop_reason == "completed"
    assert result.final_content == "done"


@pytest.mark.asyncio
async def test_failures_across_sites_use_the_higher_tool_level_thresholds():
    """A new site every call never trips the per-site count; the tool count does."""
    provider, requests = _provider(
        [_fetch(index, host=f"site{index}.example.org") for index in range(1, 40)][
            :_FAILING_TOOL_STOP_THRESHOLD
        ]
    )
    tools = _registry(_always_fails)

    result = await AgentRunner().run(_spec(provider, tools))

    assert tools.execute.await_count == _FAILING_TOOL_STOP_THRESHOLD
    before_note = _tool_results(requests[_FAILING_TOOL_NOTE_THRESHOLD - 1])
    assert not any("has now failed" in text for text in before_note)
    after_note = _tool_results(requests[_FAILING_TOOL_NOTE_THRESHOLD])
    assert f"`web_fetch` has now failed 10 {_TOOL_NOTE}" in after_note[-1]
    assert result.stop_reason == "incomplete_response"
    assert result.final_content is not None
    assert result.final_content.startswith(
        f"{_FAILING_TOOL_STOP_PREFIX}: `web_fetch` failed 20 times in a row, and was "
        "called again after being told to stop."
    )


@pytest.mark.asyncio
async def test_a_search_that_keeps_failing_is_stopped_at_the_tool_level_threshold():
    """web_search has no site: a different query every time, note at 10, stop at 20."""
    provider, requests = _provider(
        [
            _calls(index, ("web_search", {"query": f"papers on topic {index}"}))
            for index in range(1, _FAILING_TOOL_STOP_THRESHOLD + 1)
        ]
        + [_final("Search is down.")]
    )
    tools = _registry(lambda _n, _p: ToolResult.error("Error: search failed (No results found.)"))

    result = await AgentRunner().run(_spec(provider, tools))

    assert tools.execute.await_count == _FAILING_TOOL_STOP_THRESHOLD
    tenth = _tool_results(requests[_FAILING_TOOL_NOTE_THRESHOLD])[-1]
    assert f"`web_search` has now failed 10 {_TOOL_NOTE}" in tenth
    assert result.stop_reason == "incomplete_response"
    assert result.final_content is not None
    assert "`web_search` failed 20 times in a row, and was called again" in result.final_content


@pytest.mark.asyncio
async def test_the_stop_skips_the_report_when_finalization_is_off():
    provider, requests = _provider(
        [_fetch(index) for index in range(1, _FAILING_SITE_STOP_THRESHOLD + 1)]
    )
    tools = _registry(_always_fails)
    spec = _spec(provider, tools)
    spec.finalize_on_max_iterations = False

    result = await AgentRunner().run(spec)

    assert len(requests) == _FAILING_SITE_STOP_THRESHOLD
    assert result.stop_reason == "incomplete_response"
    assert result.final_content is not None
    assert result.final_content.startswith(_FAILING_TOOL_STOP_PREFIX)
    assert result.final_content.rstrip().endswith("not a lifetime tool quota.")


@pytest.mark.asyncio
async def test_a_model_written_site_is_not_quoted_back():
    """The url argument is model text; a host that is not a plain name is not echoed."""
    provider, requests = _provider(
        [
            _calls(index, ("web_fetch", {"url": f"https://exa mple.org]/{index}"}))
            for index in range(1, _FAILING_TOOL_STOP_THRESHOLD + 1)
        ]
    )
    tools = _registry(lambda _n, _p: ToolResult.error("Error: URL validation failed"))
    spec = _spec(provider, tools)
    spec.finalize_on_max_iterations = False

    result = await AgentRunner().run(spec)

    assert result.stop_reason == "incomplete_response"
    assert result.final_content is not None
    assert result.final_content.startswith(
        f"{_FAILING_TOOL_STOP_PREFIX}: `web_fetch` failed 20 times in a row, and was "
        "called again after being told to stop."
    )
    assert "exa mple" not in result.final_content
    notes = [text for text in _tool_results(requests[-1]) if "has now failed" in text]
    assert notes
    assert not any("exa mple" in text for text in notes)


@pytest.mark.asyncio
async def test_real_web_fetch_404s_are_counted_and_stop_the_run(monkeypatch):
    """End to end with the real registry and tool: guessed URLs, every one HTTP 404."""
    import socket
    from unittest.mock import patch
    from urllib.request import getproxies_environment

    import httpx

    from nanobot.agent.tools import web as web_module
    from nanobot.agent.tools.registry import ToolRegistry
    from nanobot.agent.tools.web import WebFetchTool
    from nanobot.config.schema import WebFetchConfig

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setattr("nanobot.security.network.getproxies", getproxies_environment)
    transport = httpx.MockTransport(lambda request: httpx.Response(404, request=request))
    real_async_client = httpx.AsyncClient

    class TransportAsyncClient(real_async_client):
        def __init__(self, *args, **kwargs):
            for key in ("proxy", "transport", "mounts"):
                kwargs.pop(key, None)
            super().__init__(*args, transport=transport, **kwargs)

    monkeypatch.setattr("nanobot.agent.tools.web.httpx.AsyncClient", TransportAsyncClient)
    monkeypatch.setattr(web_module, "_pinned_dns_transport", lambda: object())

    def resolve_public(hostname, port, family=0, type_=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", 0))]

    tools = ToolRegistry()
    tools.register(WebFetchTool(config=WebFetchConfig(use_jina_reader=False)))
    # Two guessed URLs per reply, as in the production turn.
    replies = [
        _calls(
            index,
            ("web_fetch", {"url": f"https://papers.example.org/abs/{index}a"}),
            ("web_fetch", {"url": f"https://papers.example.org/abs/{index}b"}),
        )
        for index in range(1, 30)
    ]
    provider, requests = _provider(replies[:8] + [_final("Not reached: papers.example.org.")])

    with patch("nanobot.security.network.socket.getaddrinfo", resolve_public):
        result = await AgentRunner().run(_spec(provider, tools, max_iterations=200))

    # Eight replies (sixteen failed fetches) and the report: not 200 steps.
    assert len(requests) == 9
    third_reply_results = _tool_results(requests[3])
    assert "HTTP 404 Not Found: this page does not exist." in third_reply_results[-1]
    assert f"`web_fetch` has now failed 6 {_SITE_NOTE}" in third_reply_results[-1]
    assert [event["status"] for event in result.tool_events] == ["error"] * 16
    assert result.stop_reason == "incomplete_response"
    assert result.final_content is not None
    assert result.final_content.startswith(
        f"{_FAILING_TOOL_STOP_PREFIX}: `web_fetch` failed 16 times in a row for "
        "papers.example.org"
    )
    assert result.final_content.endswith("Not reached: papers.example.org.")
