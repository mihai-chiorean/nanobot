"""Golden requests for ordinary, unrestricted turns (MIT-1827, step 0).

These goldens pin what an ordinary turn sends to model providers today, before
any turn-authority code exists (docs/design/turn-authority.md, sections 4, 5
and step 0 of section 8). Every later step must leave them unchanged: an
unrestricted turn has to send exactly the same requests as before.

Two kinds of golden live in ``fixtures/unrestricted_goldens/``:

* ``provider_<path>.json``: the final request body each provider class puts on
  the wire for a plain WebUI turn through a real ``AgentLoop`` and the title
  call that follows it. It is captured at the HTTP layer (the
  ``inference_gateway_capture`` seam patches the httpx transports), after every
  merge of configured ``extra_body``, default hosted tools and hosted-search
  rewrites. Bedrock goes through boto3, so its capture is the keyword
  arguments handed to the injected Converse client.
* ``loop_<shape>.json``: for each turn shape (plain, one tool call, queued
  join, ask-user resume, recovery Continue after a restart, title after a
  turn), every call the loop makes into the provider: the entry point, the
  tool names in order, their count, ``tool_choice`` and the messages (the
  agent's own system prompt is abbreviated there; the provider goldens pin it).

Bodies are recorded from the JSON the client sent, so whitespace on the wire is
not compared; everything that reaches the model is.

Only what is inherently unstable is normalized, by ``normalize``: the
temporary directory, wall-clock timestamps, random ids and the runtime line
naming this machine's OS and Python. Everything else is compared as the exact
JSON text, so key order and list order count. A mismatch fails with a unified
diff.

What these goldens show about today's code (MIT-1827 relies on it): the
title call passes ``tools=None``, yet every provider path with configured or
default hosted tools still sends those hosted tools with it; Codex replaces
the function tools with configured ``extra_body.tools``; Bedrock merges
``extra_body`` into ``additionalModelRequestFields``.

Regenerate after an intended change with::

    UPDATE_GOLDENS=1 python -m pytest tests/providers/test_unrestricted_request_goldens.py

The switch is off by default and must never be set in CI; a test enforces it.
Review the regenerated diff before committing it.
"""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import json
import os
import platform
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from inference_gateway_capture import capture_requests

from nanobot.agent import memory_embed
from nanobot.agent.loop import AgentLoop
from nanobot.agent.tools.base import Tool, tool_parameters
from nanobot.agent.tools.schema import tool_parameters_schema
from nanobot.bus.events import InboundMessage
from nanobot.bus.queue import MessageBus
from nanobot.providers.base import LLMProvider, LLMResponse, ToolCallRequest
from nanobot.providers.bedrock_provider import BedrockProvider
from nanobot.providers.oauth_model_catalog import OAuthModelCatalogSnapshot
from nanobot.providers.openai_codex_provider import OpenAICodexProvider
from nanobot.providers.openai_compat_provider import OpenAICompatProvider
from nanobot.providers.registry import ProviderModelSpec, find_by_name
from nanobot.providers.xai_grok_provider import XAIGrokProvider
from nanobot.session.recovery import RecoveryCoordinator
from nanobot.session.webui_turns import WebuiTurnCoordinator

GOLDEN_DIR = Path(__file__).parent / "fixtures" / "unrestricted_goldens"
UPDATE_ENV = "UPDATE_GOLDENS"


@pytest.fixture(autouse=True)
def _disable_memory_embeddings(monkeypatch: pytest.MonkeyPatch) -> None:
    """The embedder singleton is process-wide and needs model weights offline."""
    monkeypatch.delenv(memory_embed.DOWNLOAD_ENV, raising=False)
    memory_embed.set_embedder(None)
    yield
    memory_embed.reset_embedder()


# --------------------------------------------------------------------------
# Normalizer and comparison
# --------------------------------------------------------------------------

_RUNTIME_SYSTEM = platform.system()
RUNTIME_LINE = (
    f"{'macOS' if _RUNTIME_SYSTEM == 'Darwin' else _RUNTIME_SYSTEM} "
    f"{platform.machine()}, Python {platform.python_version()}"
)
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_ISO_TIME = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?"
)


def normalize(value: Any, tmp_path: Path) -> Any:
    """Replace only what changes from run to run or machine to machine."""
    roots = sorted({str(tmp_path), str(tmp_path.resolve())}, key=len, reverse=True)

    def text(raw: str) -> str:
        for root in roots:
            raw = raw.replace(root, "<TMP>")
        raw = raw.replace(RUNTIME_LINE, "<RUNTIME>")
        raw = _UUID.sub("<UUID>", raw)
        return _ISO_TIME.sub("<TIME>", raw)

    def walk(item: Any) -> Any:
        if isinstance(item, str):
            return text(item)
        if isinstance(item, list):
            return [walk(entry) for entry in item]
        if isinstance(item, dict):
            return {text(key): walk(entry) for key, entry in item.items()}
        return item

    return walk(value)


def render(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False) + "\n"


def assert_golden(name: str, actual: Any) -> None:
    path = GOLDEN_DIR / f"{name}.json"
    rendered = render(actual)
    if os.environ.get(UPDATE_ENV) == "1":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(rendered, encoding="utf-8")
        return
    assert path.exists(), f"missing golden {path}; run with {UPDATE_ENV}=1 to record it"
    expected = path.read_text(encoding="utf-8")
    if rendered != expected:
        diff = "".join(
            difflib.unified_diff(
                expected.splitlines(keepends=True),
                rendered.splitlines(keepends=True),
                fromfile=f"golden/{path.name}",
                tofile="actual",
            )
        )
        pytest.fail(f"request golden {path.name} changed:\n{diff}", pytrace=False)


def test_update_switch_is_never_set_in_ci() -> None:
    if os.environ.get("CI"):
        assert not os.environ.get(UPDATE_ENV), f"{UPDATE_ENV} must not be set in CI"


def test_every_golden_file_has_a_test() -> None:
    expected = {f"provider_{path.name}" for path in PROVIDER_PATHS} | {
        f"loop_{shape}" for shape in LOOP_SHAPES
    }
    recorded = {path.stem for path in GOLDEN_DIR.glob("*.json")}
    assert recorded == expected


# --------------------------------------------------------------------------
# Shared turn helpers
# --------------------------------------------------------------------------

USER_TEXT = "what is on the reading list for the fake project"


async def run_session(loop: AgentLoop, msg: InboundMessage) -> None:
    """Submit input and wait for its session worker (as tests/agent/session_helpers.py).

    That helper is not importable from this directory, which is not a package.
    """
    loop._enqueue_session_message(msg)
    await asyncio.gather(*loop._active_tasks[loop._effective_session_key(msg)])


def _attach_title_coordinator(loop: AgentLoop, bus: MessageBus) -> None:
    WebuiTurnCoordinator(
        bus=bus,
        sessions=loop.sessions,
        schedule_background=loop.schedule_background,
    ).subscribe()


async def _drain_background(loop: AgentLoop) -> None:
    pending = [task for task in loop._background_tasks if not task.done()]
    if pending:
        await asyncio.gather(*pending)


async def _plain_webui_turn_with_title(tmp_path: Path, provider: LLMProvider) -> None:
    """A plain WebUI turn and the title call scheduled right after it."""
    bus = MessageBus()
    loop = AgentLoop(bus=bus, provider=provider, workspace=tmp_path)
    _attach_title_coordinator(loop, bus)
    await run_session(
        loop,
        InboundMessage(
            channel="websocket",
            sender_id="u1",
            chat_id="golden",
            content=USER_TEXT,
        ),
    )
    await _drain_background(loop)


# --------------------------------------------------------------------------
# Provider paths: the full body each provider class sends
# --------------------------------------------------------------------------


def _responses_stream(url: str, payload: dict[str, Any]) -> tuple[str, bytes] | None:
    """Answer Responses API requests with a minimal completed event stream."""
    if not url.endswith("/responses"):
        return None
    events = [
        {"type": "response.output_text.delta", "delta": "Fake answer"},
        {
            "type": "response.completed",
            "response": {
                "id": "resp_fake",
                "object": "response",
                "status": "completed",
                "model": payload.get("model", "fake"),
                "output": [
                    {
                        "type": "message",
                        "id": "msg_fake",
                        "role": "assistant",
                        "status": "completed",
                        "content": [
                            {"type": "output_text", "text": "Fake answer", "annotations": []}
                        ],
                    }
                ],
                "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
            },
        },
    ]
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    return "text/event-stream", body.encode()


class _FakeConverseClient:
    """Stands in for boto3's bedrock-runtime client; records each request."""

    def __init__(self) -> None:
        self.stream_calls: list[dict[str, Any]] = []

    def converse(self, **kwargs: Any) -> dict[str, Any]:  # pragma: no cover - unused
        raise AssertionError("the loop streams")

    def converse_stream(self, **kwargs: Any) -> dict[str, Any]:
        self.stream_calls.append(kwargs)
        return {
            "stream": iter(
                [
                    {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": "Fake answer"}}},
                    {"messageStop": {"stopReason": "end_turn"}},
                ]
            )
        }


def _fake_catalog(*, backend_search: bool) -> Callable[..., OAuthModelCatalogSnapshot]:
    def catalog(*_args: Any, **_kwargs: Any) -> OAuthModelCatalogSnapshot:
        return OAuthModelCatalogSnapshot(
            models=(
                ProviderModelSpec(
                    id="xai-grok/grok-fake",
                    label="Grok fake",
                    supports_backend_search=backend_search,
                ),
            ),
            source="remote",
            fetched_at=1,
        )

    return catalog


@dataclass(frozen=True)
class ProviderPath:
    name: str
    build: Callable[[pytest.MonkeyPatch], tuple[LLMProvider, Any]]


def _compat(spec: str, *, api_base: str | None, model: str, extra_body: Any = None):
    def build(_monkeypatch: pytest.MonkeyPatch) -> tuple[LLMProvider, Any]:
        return (
            OpenAICompatProvider(
                api_key="fake-key",
                api_base=api_base,
                default_model=model,
                spec=find_by_name(spec),
                extra_body=extra_body,
                provider_name=spec,
            ),
            None,
        )

    return build


def _xai(*, backend_search: bool, extra_body: Any = None):
    def build(monkeypatch: pytest.MonkeyPatch) -> tuple[LLMProvider, Any]:
        monkeypatch.setattr(
            "nanobot.providers.xai_grok_provider.get_xai_oauth_token",
            lambda **_kwargs: SimpleNamespace(access="fake-access"),
        )
        monkeypatch.setattr(
            "nanobot.providers.xai_grok_provider.get_xai_grok_model_catalog",
            _fake_catalog(backend_search=backend_search),
        )
        return XAIGrokProvider(default_model="xai-grok/grok-fake", extra_body=extra_body), None

    return build


def _codex(*, extra_body: Any = None):
    def build(monkeypatch: pytest.MonkeyPatch) -> tuple[LLMProvider, Any]:
        monkeypatch.setattr(
            "nanobot.providers.openai_codex_provider.get_codex_token",
            lambda **_kwargs: SimpleNamespace(account_id="fake-account", access="fake-access"),
        )
        return (
            OpenAICodexProvider(default_model="openai-codex/gpt-fake", extra_body=extra_body),
            None,
        )

    return build


def _bedrock(*, extra_body: Any = None):
    def build(_monkeypatch: pytest.MonkeyPatch) -> tuple[LLMProvider, Any]:
        client = _FakeConverseClient()
        provider = BedrockProvider(
            region="us-east-1",
            default_model="bedrock/fake.model-v1",
            client=client,
            extra_body=extra_body,
        )
        return provider, client

    return build


PROVIDER_PATHS: tuple[ProviderPath, ...] = (
    # Chat Completions with nothing configured.
    ProviderPath(
        "openai_compat_chat",
        _compat("custom", api_base="http://llm.invalid/v1", model="fake-chat-model"),
    ),
    # Chat Completions with configured extra_body tools and fields.
    ProviderPath(
        "openai_compat_chat_extra_body_tools",
        _compat(
            "custom",
            api_base="http://llm.invalid/v1",
            model="fake-chat-model",
            extra_body={
                "tools": [{"type": "openrouter:web_search"}],
                "fake_setting": "kept",
            },
        ),
    ),
    # Responses with configured extra_body tools (hosted web search included).
    ProviderPath(
        "openai_compat_responses_extra_body_tools",
        _compat(
            "openai",
            api_base=None,
            model="gpt-5-fake",
            extra_body={
                "tools": [
                    {"type": "web_search"},
                    {"type": "code_interpreter", "container": {"type": "auto"}},
                ],
            },
        ),
    ),
    # Responses with the spec's default hosted tools (no extra_body).
    ProviderPath(
        "openai_compat_responses_default_tools",
        _compat("deepseek", api_base=None, model="deepseek-v4-flash"),
    ),
    # xAI with backend X Search advertised by the model catalog.
    ProviderPath("xai_grok_backend_search", _xai(backend_search=True)),
    # xAI with X Search configured in extra_body.
    ProviderPath(
        "xai_grok_configured_search",
        _xai(backend_search=False, extra_body={"tools": [{"type": "x_search"}]}),
    ),
    # Codex with configured extra_body tools (they replace the body's tools).
    ProviderPath(
        "openai_codex_extra_body_tools",
        _codex(extra_body={"tools": [{"type": "web_search"}]}),
    ),
    # Bedrock with configured extra_body (merged into additionalModelRequestFields).
    ProviderPath(
        "bedrock_extra_body",
        _bedrock(extra_body={"tools": [{"type": "fake_hosted_tool"}]}),
    ),
)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PROVIDER_PATHS, ids=lambda path: path.name)
async def test_provider_request_body_golden(
    path: ProviderPath,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, bedrock_client = path.build(monkeypatch)
    with capture_requests(respond=_responses_stream) as captured:
        await _plain_webui_turn_with_title(tmp_path, provider)

    if bedrock_client is not None:
        assert captured == []
        requests = [{"converse_stream": call} for call in bedrock_client.stream_calls]
    else:
        requests = [
            {"method": item.method, "url": item.url, "body": json.loads(item.body)}
            for item in captured
        ]
    assert len(requests) == 2, "expected the turn request and the title request"
    turn, title = requests
    assert_golden(
        f"provider_{path.name}",
        normalize({"turn": turn, "title": title}, tmp_path),
    )


# --------------------------------------------------------------------------
# Loop-level turn shapes: what the loop hands to the provider
# --------------------------------------------------------------------------


class ScriptedProvider(LLMProvider):
    """A real ``LLMProvider`` whose model answers come from a script.

    The retry entry points are the production ones; each call records the
    arguments the loop passed in, before any provider-side rewriting.
    """

    def __init__(self, responses: list[LLMResponse]) -> None:
        super().__init__(provider_name="scripted")
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self.before_answer: Callable[[int], Awaitable[None]] | None = None

    def get_default_model(self) -> str:
        return "fake-model"

    def _record(self, entry: str, messages: list[dict[str, Any]], kwargs: dict[str, Any]) -> None:
        tools = kwargs.get("tools")
        self.calls.append(
            {
                "entry": entry,
                "tools": None if tools is None else [LLMProvider._tool_name(t) for t in tools],
                "tool_count": None if tools is None else len(tools),
                "tool_choice": kwargs.get("tool_choice"),
                "messages": [_message_summary(message) for message in messages],
            }
        )

    async def chat_stream_with_retry(self, messages, **kwargs):  # type: ignore[override]
        self._record("chat_stream_with_retry", messages, kwargs)
        return await super().chat_stream_with_retry(messages, **kwargs)

    async def chat_with_retry(self, messages, **kwargs):  # type: ignore[override]
        self._record("chat_with_retry", messages, kwargs)
        return await super().chat_with_retry(messages, **kwargs)

    async def chat(self, messages, tools=None, model=None, max_tokens=4096,  # type: ignore[override]
                   temperature=0.7, reasoning_effort=None, tool_choice=None, **_kwargs):
        index = len(self.calls) - 1
        if self.before_answer is not None:
            await self.before_answer(index)
        if not self._responses:
            return LLMResponse(content="Fake title", finish_reason="stop")
        return self._responses.pop(0)


def _message_summary(message: dict[str, Any]) -> dict[str, Any]:
    summary: dict[str, Any] = {"role": message.get("role")}
    content = message.get("content")
    if message.get("role") == "system" and str(content).startswith("## Runtime"):
        # The agent's system prompt is pinned byte for byte by the provider
        # goldens; here it would only repeat that.
        content = "<agent system prompt>"
    summary["content"] = content
    if message.get("tool_calls"):
        summary["tool_calls"] = [
            call.get("function", {}).get("name") for call in message["tool_calls"]
        ]
    if message.get("tool_call_id"):
        summary["tool_call_id"] = message["tool_call_id"]
    return summary


def _tool_call(call_id: str, name: str, arguments: dict[str, Any]) -> LLMResponse:
    return LLMResponse(
        content="",
        finish_reason="tool_calls",
        tool_calls=[ToolCallRequest(id=call_id, name=name, arguments=arguments)],
    )


def _answer(text: str) -> LLMResponse:
    return LLMResponse(content=text, finish_reason="stop")


def _inbound(content: str, **kwargs: Any) -> InboundMessage:
    return InboundMessage(
        channel="websocket", sender_id="u1", chat_id="golden", content=content, **kwargs
    )


def _loop(tmp_path: Path, provider: LLMProvider, **kwargs: Any) -> AgentLoop:
    return AgentLoop(bus=MessageBus(), provider=provider, workspace=tmp_path, **kwargs)


async def _shape_plain(tmp_path: Path) -> dict[str, Any]:
    provider = ScriptedProvider([_answer("Fake answer")])
    await run_session(_loop(tmp_path, provider), _inbound(USER_TEXT))
    return {"calls": provider.calls}


async def _shape_tool_call(tmp_path: Path) -> dict[str, Any]:
    (tmp_path / "reading-list.txt").write_text("fake book one\n", encoding="utf-8")
    provider = ScriptedProvider(
        [
            _tool_call("call_read", "read_file", {"path": "reading-list.txt"}),
            _answer("The list has one fake book."),
        ]
    )
    await run_session(_loop(tmp_path, provider), _inbound(USER_TEXT))
    return {"calls": provider.calls}


async def _shape_queued_join(tmp_path: Path) -> dict[str, Any]:
    """A message that arrives during a model call joins the running turn."""
    provider = ScriptedProvider([_answer("First fake answer"), _answer("Joined fake answer")])
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    async def before_answer(index: int) -> None:
        if index == 0:
            first_started.set()
            await release_first.wait()

    provider.before_answer = before_answer
    loop = _loop(tmp_path, provider)
    run_task = asyncio.create_task(loop.run())
    try:
        await loop.bus.publish_inbound(_inbound(USER_TEXT))
        await asyncio.wait_for(first_started.wait(), timeout=10)
        await loop.bus.publish_inbound(_inbound("also add the fake sequel"))
        for _ in range(500):
            pending = loop._pending_queues.get("websocket:golden")
            if pending is not None and pending.qsize() == 1:
                break
            await asyncio.sleep(0.01)
        release_first.set()
        for _ in range(500):
            if len(provider.calls) >= 2 and "websocket:golden" not in loop._active_tasks:
                break
            await asyncio.sleep(0.01)
    finally:
        loop.stop()
        await asyncio.wait_for(run_task, timeout=10)
    return {"calls": provider.calls}


async def _shape_ask_user_resume(tmp_path: Path) -> dict[str, Any]:
    provider = ScriptedProvider(
        [
            _tool_call(
                "call_ask",
                "ask_user",
                {"question": "Which fake list?", "options": ["Fiction", "Essays"]},
            ),
            _answer("Here is the fake fiction list."),
        ]
    )
    loop = _loop(tmp_path, provider)
    await run_session(loop, _inbound(USER_TEXT))
    parked = len(provider.calls)
    await run_session(loop, _inbound("Fiction"))
    return {"parked_turn": provider.calls[:parked], "answer_turn": provider.calls[parked:]}


@tool_parameters(tool_parameters_schema(required=[]))
class _HangingReadTool(Tool):
    """A read-only tool that never returns, so the process can stop inside it."""

    def __init__(self) -> None:
        self.started = asyncio.Event()

    @property
    def name(self) -> str:
        return "fake_read"

    @property
    def description(self) -> str:
        return "Read a fake source."

    @property
    def read_only(self) -> bool:
        return True

    async def execute(self, **kwargs: object) -> str:
        self.started.set()
        await asyncio.Event().wait()
        return "unreachable"


@tool_parameters(tool_parameters_schema(required=[]))
class _ReadTool(_HangingReadTool):
    async def execute(self, **kwargs: object) -> str:
        return "fake source text"


async def _shape_recovery_continue(tmp_path: Path) -> dict[str, Any]:
    """A turn stops inside a read; after a restart, Continue resumes it."""
    before = ScriptedProvider([_tool_call("call_read", "fake_read", {})])
    first = _loop(tmp_path, before)
    hanging = _HangingReadTool()
    first.tools.register(hanging)
    turn = asyncio.create_task(first._process_message(_inbound(USER_TEXT)))
    await asyncio.wait_for(hanging.started.wait(), timeout=10)

    # Restart: a fresh loop (and so a fresh session store) over the same
    # directory, with its recovery coordinator sharing that store as in the
    # gateway.
    after = ScriptedProvider([_answer("Resumed fake answer")])
    second = _loop(tmp_path, after)
    second.tools.register(_ReadTool())
    bus = second.bus
    coordinator = RecoveryCoordinator(
        second.sessions, bus, tool_is_read_only=second.tools.is_read_only
    )
    second._recovery_admission = coordinator
    await coordinator.scan()
    turn.cancel()
    with contextlib.suppress(BaseException):
        await turn

    continuation = bus.inbound.get_nowait()
    await run_session(second, continuation)
    return {"before_restart": before.calls, "after_restart": after.calls}


async def _shape_title_after_turn(tmp_path: Path) -> dict[str, Any]:
    provider = ScriptedProvider([_answer("Fake answer")])
    await _plain_webui_turn_with_title(tmp_path, provider)
    turn, title = provider.calls
    return {"turn": turn, "title": title}


LOOP_SHAPES: dict[str, Callable[[Path], Awaitable[dict[str, Any]]]] = {
    "plain": _shape_plain,
    "tool_call": _shape_tool_call,
    "queued_join": _shape_queued_join,
    "ask_user_resume": _shape_ask_user_resume,
    "recovery_continue": _shape_recovery_continue,
    "title_after_turn": _shape_title_after_turn,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", sorted(LOOP_SHAPES))
async def test_loop_request_golden(shape: str, tmp_path: Path) -> None:
    recorded = await LOOP_SHAPES[shape](tmp_path)
    assert_golden(f"loop_{shape}", normalize(recorded, tmp_path))
