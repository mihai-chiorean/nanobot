"""Review fixes for the per-chat model choice (MIT-2378).

Each "main" comparison runs the same turn twice: once with the gateway flag
off (no model-list client: the code path main has), once with the flag on and
a list cached, and asserts the two agree on what the change must not touch.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent.chat_model_support import GatewayProvider, loaded_models_client
from agent.runner_helpers import make_run_spec
from nanobot.agent.context import TranscriptInput
from nanobot.agent.loop import AgentLoop
from nanobot.agent.runner import AgentRunner
from nanobot.bus.queue import MessageBus
from nanobot.config.schema import ModelPresetConfig
from nanobot.providers.base import LLMProvider, LLMResponse, ToolCallRequest
from nanobot.providers.inference_gateway import PromptTooLong, parse_prompt_too_long
from nanobot.session.chat_model import CHAT_MODEL_METADATA_KEY, max_prompt_tokens
from nanobot.session.model_selection import SESSION_MODEL_PRESET_METADATA_KEY

CHAT = "chat_a"
FILLER = "lorem ipsum dolor sit amet " * 80


def _loop(tmp_path: Path, provider: Any) -> AgentLoop:
    loop = AgentLoop(
        bus=MessageBus(),
        provider=provider,
        workspace=tmp_path,
        model="configured-model",
        context_window_tokens=200_000,
        model_presets={
            "big": ModelPresetConfig(model="preset-model", context_window_tokens=64_000),
        },
    )
    loop.schedule_background = lambda coro: coro.close()  # type: ignore[method-assign]
    return loop


def _session(loop: AgentLoop, **metadata: Any) -> None:
    session = loop.sessions.get_or_create(f"websocket:{CHAT}")
    session.metadata.update(metadata)
    loop.sessions.save(session)


async def _turn(loop: AgentLoop, content: str = "hello", **metadata: Any) -> Any:
    return await loop.process_direct(
        content,
        session_key=f"websocket:{CHAT}",
        channel="websocket",
        chat_id=CHAT,
        metadata=metadata,
    )


def _record_specs(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    specs: list[Any] = []
    original = AgentRunner.run

    async def run(self: AgentRunner, spec: Any) -> Any:
        specs.append(spec)
        return await original(self, spec)

    monkeypatch.setattr(AgentRunner, "run", run)
    return specs


# -- 1. Chats without a choice behave as on main --------------------------------------


async def test_a_session_preset_is_not_replaced_by_the_catalog_default(tmp_path: Path) -> None:
    models = await loaded_models_client()
    sent: dict[str, list[str]] = {}
    for name, client in (("main", None), ("flag_on", models)):
        provider = GatewayProvider(client)
        loop = _loop(tmp_path / name, provider)
        _session(loop, **{SESSION_MODEL_PRESET_METADATA_KEY: "big"})
        await _turn(loop)
        sent[name] = [call["model"] for call in provider.calls]

    assert sent["main"] == ["preset-model"]
    assert sent["flag_on"] == sent["main"]


async def test_a_chosen_model_still_beats_a_session_preset(tmp_path: Path) -> None:
    provider = GatewayProvider(await loaded_models_client())
    loop = _loop(tmp_path, provider)
    _session(
        loop,
        **{
            SESSION_MODEL_PRESET_METADATA_KEY: "big",
            CHAT_MODEL_METADATA_KEY: {"model": "fast", "thinking": None},
        },
    )

    await _turn(loop)

    assert [call["model"] for call in provider.calls] == ["fast"]


@pytest.mark.parametrize(
    "metadata",
    [{}, {"reasoning_profile": "auto"}, {"reasoning_profile": "think"}],
    ids=["none", "auto", "think"],
)
@pytest.mark.parametrize(
    "stored", [None, {"model": "fast", "thinking": None}], ids=["no-choice", "model-only"]
)
async def test_no_thinking_preference_keeps_mains_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, Any],
    stored: dict[str, Any] | None,
) -> None:
    specs = _record_specs(monkeypatch)
    models = await loaded_models_client()
    for name, client in (("main", None), ("flag_on", models)):
        loop = _loop(tmp_path / name, GatewayProvider(client))
        if stored is not None:
            _session(loop, **{CHAT_MODEL_METADATA_KEY: stored})
        await _turn(loop, "please think about this " * 20, **metadata)

    main, flag_on = specs
    assert flag_on.runtime.generation == main.runtime.generation
    assert flag_on.reasoning_profile == main.reasoning_profile
    assert flag_on.allow_reasoning_escalation == main.allow_reasoning_escalation


# -- 5. Auxiliary calls keep the session's own runtime ------------------------------------


async def test_compaction_uses_the_sessions_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    specs = _record_specs(monkeypatch)
    loop = _loop(tmp_path, GatewayProvider(await loaded_models_client("models.default_down")))
    _session(loop, **{CHAT_MODEL_METADATA_KEY: {"model": "fast", "thinking": None}})

    await _turn(loop)

    (spec,) = specs
    assert spec.runtime.model == "fast"
    assert spec.consolidate_history.keywords["runtime"].model == "configured-model"
    assert spec.consolidate_provider_compaction.keywords["runtime"].model == "configured-model"


async def test_a_spawned_subagent_uses_the_sessions_runtime(tmp_path: Path) -> None:
    spawn = LLMResponse(
        content="",
        finish_reason="tool_calls",
        tool_calls=[ToolCallRequest(id="call-1", name="spawn", arguments={"task": "look it up"})],
    )
    provider = GatewayProvider(await loaded_models_client(), script=[spawn])
    loop = AgentLoop(
        bus=MessageBus(),
        provider=provider,
        workspace=tmp_path,
        model="configured-model",
        context_window_tokens=200_000,
    )
    _session(loop, **{CHAT_MODEL_METADATA_KEY: {"model": "fast", "thinking": None}})

    await _turn(loop)
    for _ in range(200):
        if len({call["model"] for call in provider.calls}) > 1:
            break
        await asyncio.sleep(0.01)

    models = [call["model"] for call in provider.calls]
    assert models[:2] == ["fast", "fast"]
    assert "configured-model" in models[2:]
    assert set(models[2:]) == {"configured-model"}


async def test_title_generation_uses_the_sessions_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nanobot.bus.events import InboundMessage
    from nanobot.session import webui_turns
    from nanobot.session.webui_turns import WebuiTurnCoordinator

    titled: list[str] = []

    async def fake_title(**kwargs: Any) -> bool:
        titled.append(kwargs["model"])
        return False

    monkeypatch.setattr(webui_turns, "maybe_generate_webui_title_after_turn", fake_title)
    provider = GatewayProvider(await loaded_models_client())
    loop = _loop(tmp_path, provider)
    _session(loop, **{CHAT_MODEL_METADATA_KEY: {"model": "fast", "thinking": None}})
    scheduled: list[Any] = []
    coordinator = WebuiTurnCoordinator(
        bus=loop.bus,
        sessions=loop.sessions,
        schedule_background=scheduled.append,
    )
    with coordinator.connected():
        await loop._dispatch_one(
            InboundMessage(
                channel="websocket",
                sender_id="owner",
                chat_id=CHAT,
                content="hello",
                metadata={"webui": True, "webui_turn_id": "turn-1"},
            ),
            asyncio.Queue(),
        )
        await loop.bus.drain()
    for coro in scheduled:
        await coro

    assert [call["model"] for call in provider.calls] == ["fast"]
    assert titled == ["configured-model"]


# -- 3. The circuit breaker is per model behind a gateway ----------------------------------


class _PerModel(LLMProvider):
    """A gateway-backed primary: fails for ``bad`` ids, answers for others."""

    def __init__(self, models: Any, bad: set[str]) -> None:
        super().__init__(provider_name="gateway-test")
        self.gateway_models = models
        self.bad = bad
        self.calls: list[str] = []

    async def chat(
        self, messages: Any, tools: Any = None, model: Any = None, **kw: Any
    ) -> LLMResponse:
        self.calls.append(model)
        if model in self.bad:
            return LLMResponse(content="overloaded", finish_reason="error", error_status_code=502)
        return LLMResponse(content=f"from {model}", finish_reason="stop")

    def get_default_model(self) -> str:
        return "chat"


class _Answer(LLMProvider):
    def __init__(self, name: str, script: list[LLMResponse] | None = None) -> None:
        super().__init__(provider_name=name)
        self.name = name
        self.calls: list[Any] = []
        self.script = list(script or [])

    async def chat(
        self, messages: Any, tools: Any = None, model: Any = None, **kw: Any
    ) -> LLMResponse:
        self.calls.append({"model": model, "messages": messages, "tools": tools})
        if self.script:
            return self.script.pop(0)
        return LLMResponse(content=f"from {self.name}", finish_reason="stop")

    def get_default_model(self) -> str:
        return self.name


def _preset(model: str) -> Any:
    return SimpleNamespace(
        model=model,
        max_tokens=64,
        temperature=0.1,
        reasoning_effort=None,
        context_window_tokens=None,
    )


async def test_failures_on_one_model_do_not_open_the_circuit_for_another() -> None:
    from nanobot.providers.fallback_provider import FallbackProvider

    primary = _PerModel(await loaded_models_client(), bad={"code"})
    backup = _Answer("backup")
    provider = FallbackProvider(primary, [_preset("backup")], lambda preset: backup)
    messages = [{"role": "user", "content": "hi"}]

    for _ in range(4):
        await provider.chat(messages=messages, model="code")
    response = await provider.chat(messages=messages, model="fast")

    assert response.content == "from fast"
    assert primary.calls[-1] == "fast"


async def test_without_a_gateway_the_circuit_stays_shared() -> None:
    from nanobot.providers.fallback_provider import FallbackProvider

    primary = _PerModel(None, bad={"code"})
    backup = _Answer("backup")
    provider = FallbackProvider(primary, [_preset("backup")], lambda preset: backup)
    messages = [{"role": "user", "content": "hi"}]

    for _ in range(4):
        await provider.chat(messages=messages, model="code")
    response = await provider.chat(messages=messages, model="fast")

    assert response.content == "from backup"
    assert primary.calls[-1] == "code"


# -- 4. A fallback candidate's 413 ---------------------------------------------------------


def _too_long(model: str) -> LLMResponse:
    return LLMResponse(
        content="Error: prompt too long",
        finish_reason="error",
        error_status_code=413,
        error_kind="prompt_too_long",
        error_should_retry=False,
        prompt_too_long=PromptTooLong(model=model, max_prompt_tokens=8_192, prompt_tokens=30_000),
    )


def _history() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for index in range(30):
        rows.append({"role": "user", "content": f"question {index}: {FILLER}"})
        rows.append({"role": "assistant", "content": f"answer {index}: {FILLER}"})
    return rows


def _build(transcript: TranscriptInput) -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": "You are helpful."},
        *transcript.history,
        {"role": "user", "content": transcript.current_message},
    ]


def _tools() -> Any:
    from unittest.mock import MagicMock

    tools = MagicMock()
    tools.get_definitions.return_value = []
    return tools


async def _run(provider: LLMProvider, model: str = "chat", **spec: Any) -> Any:
    return await AgentRunner().run(
        make_run_spec(
            provider,
            initial_messages=None,
            transcript_input=TranscriptInput(history=_history(), current_message="newest"),
            transcript_builder=_build,
            tools=_tools(),
            model=model,
            context_window_tokens=200_000,
            max_iterations=3,
            max_tool_result_chars=10_000,
            **spec,
        )
    )


async def test_a_candidates_413_is_retried_on_that_candidate_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nanobot.providers.fallback_provider import FallbackProvider

    async def _instant(_delay: float) -> None:
        return None

    monkeypatch.setattr("nanobot.providers.base.asyncio.sleep", _instant)
    primary = _PerModel(None, bad={"chat"})
    b = _Answer("b", script=[_too_long("b")])
    c = _Answer("c")
    providers = {"b": b, "c": c}
    provider = FallbackProvider(
        primary, [_preset("b"), _preset("c")], lambda preset: providers[preset.model]
    )

    result = await _run(provider)

    primary_calls = len(primary.calls)
    assert primary_calls >= 1
    assert [call["model"] for call in b.calls] == ["b", "b"]
    assert c.calls == []
    first, second = (call["messages"] for call in b.calls)
    assert len(second) < len(first)
    assert result.final_content == "from b"
    # The primary was not asked again for the trimmed retry.
    assert len(primary.calls) == primary_calls


async def test_a_candidates_413_ends_the_chain() -> None:
    from nanobot.providers.fallback_provider import FallbackProvider

    primary = _PerModel(None, bad={"chat"})
    b = _Answer("b", script=[_too_long("b")])
    c = _Answer("c")
    providers = {"b": b, "c": c}
    provider = FallbackProvider(
        primary, [_preset("b"), _preset("c")], lambda preset: providers[preset.model]
    )

    response = await provider.chat(messages=[{"role": "user", "content": "hi"}], model="chat")

    assert response.error_kind == "prompt_too_long"
    assert c.calls == []


# -- 7. One trimmed retry, even across malformed-tool recovery --------------------------------


async def test_malformed_tool_recovery_does_not_reset_the_retry_allowance() -> None:
    malformed = LLMResponse(
        content="",
        finish_reason="tool_calls",
        tool_calls=[ToolCallRequest(id="call-1", name="", arguments={})],
    )
    provider = GatewayProvider(None, script=[_too_long("chat"), malformed, _too_long("chat")])

    result = await _run(provider)

    assert len(provider.calls) == 3
    assert result.failure_error_kind == "prompt_too_long"


# -- 8. Absurd token counts ------------------------------------------------------------------


HUGE = 10**400


def test_absurd_413_counts_are_malformed() -> None:
    parsed = parse_prompt_too_long(
        {"error": {"code": "prompt_too_long", "max_prompt_tokens": HUGE, "prompt_tokens": HUGE}}
    )
    assert parsed is not None
    assert (parsed.max_prompt_tokens, parsed.prompt_tokens) == (None, None)
    bounded = parse_prompt_too_long(
        {"error": {"code": "prompt_too_long", "max_prompt_tokens": 10_000_000}}
    )
    assert bounded is not None and bounded.max_prompt_tokens == 10_000_000
    over = parse_prompt_too_long(
        {"error": {"code": "prompt_too_long", "max_prompt_tokens": 10_000_001}}
    )
    assert over is not None and over.max_prompt_tokens is None


async def test_an_absurd_413_ends_the_turn_normally() -> None:
    refusal = LLMResponse(
        content="Error: prompt too long",
        finish_reason="error",
        error_status_code=413,
        error_kind="prompt_too_long",
        error_should_retry=False,
        prompt_too_long=PromptTooLong(model="chat", max_prompt_tokens=HUGE, prompt_tokens=HUGE),
    )
    provider = GatewayProvider(None, script=[refusal])

    result = await _run(provider)

    assert len(provider.calls) == 1
    assert result.failure_error_kind == "prompt_too_long"


async def test_a_huge_spec_limit_does_not_overflow() -> None:
    provider = GatewayProvider(None)

    result = await _run(provider, max_prompt_tokens=HUGE)

    assert result.final_content == "reply from chat"


def test_absurd_catalog_limits_are_ignored() -> None:
    entry = {"id": "x", "capabilities": {"max_prompt_tokens": HUGE}}
    assert max_prompt_tokens(entry) is None
    assert max_prompt_tokens({"id": "x", "capabilities": {"max_prompt_tokens": 20_000_000}}) is None
    assert max_prompt_tokens({"id": "x", "capabilities": {"max_prompt_tokens": 16_384}}) == 16_384


def test_absurd_catalog_limits_are_dropped_by_the_client() -> None:
    from nanobot.providers.gateway_models import _positive_int

    assert _positive_int(HUGE) is None
    assert _positive_int(20_000_000) is None
    assert _positive_int(16_384) == 16_384


# -- 6. Known limit: images on a model without image input -------------------------------------


async def test_an_image_turn_on_an_images_false_model_sends_the_image(tmp_path: Path) -> None:
    """Pins today's behaviour: the request still carries the image and the
    gateway or model decides; nothing at admission strips or refuses it."""

    def no_images(body: dict[str, Any]) -> None:
        for entry in body["data"]:
            if entry["id"] == "fast":
                entry["capabilities"]["images"] = False

    provider = GatewayProvider(await loaded_models_client(edit=no_images))
    loop = _loop(tmp_path, provider)
    _session(loop, **{CHAT_MODEL_METADATA_KEY: {"model": "fast", "thinking": None}})
    image = tmp_path / "photo.png"
    image.write_bytes(
        bytes.fromhex(
            "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
            "1f15c4890000000d49444154789c6300010000050001a5f645400000000049454e44ae426082"
        )
    )

    await loop.process_direct(
        "what is this?",
        session_key=f"websocket:{CHAT}",
        channel="websocket",
        chat_id=CHAT,
        media=[str(image)],
    )

    (call,) = provider.calls
    assert call["model"] == "fast"
    content = call["messages"][-1]["content"]
    assert isinstance(content, list)
    assert any(part.get("type") == "image_url" for part in content)
