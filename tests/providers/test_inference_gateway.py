"""The inference-gateway deployment gate (``inferenceGateway`` provider flag).

The gate changes the request every model call builds, so the main property
under test is the wire request itself, captured at the HTTP transport:

* gate off: method, URL, headers and body bytes match the golden file, which
  was recorded from the code before the gate existed;
* gate on: the request differs from gate off only by the documented
  additions (``X-Ziggy-Session``, ``X-Ziggy-Scheduling-Class``,
  ``chat_template_kwargs.enable_thinking`` for non-Qwen ids, and the SDK's
  raw-response marker on non-streaming calls).

The rest covers the response side: ``X-Ziggy-Routed-Model`` and the 503
``model_unavailable`` refusal (no retry, no fallback, plain text, error kind).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from inference_gateway_capture import (
    GATEWAY_BASE,
    GOLDEN_PATH_NAME,
    SCENARIOS,
    SESSION_ID,
    ResponsePlan,
    Scenario,
    capture_requests,
    make_provider,
    run_scenario,
)

from nanobot.config.schema import Config, ProviderConfig
from nanobot.providers.base import LLMProvider, LLMResponse, ProviderCallContext
from nanobot.providers.inference_gateway import (
    ModelUnavailable,
    model_unavailable_message,
    parse_model_unavailable,
    routed_model_from_headers,
)
from nanobot.providers.request_context import reset_scheduling_class, set_scheduling_class

GOLDEN = json.loads(
    (Path(__file__).parent / "fixtures" / GOLDEN_PATH_NAME).read_text(encoding="utf-8")
)
SESSION_HASH = hashlib.sha256(SESSION_ID.encode("utf-8")).hexdigest()


@pytest.fixture(autouse=True)
def _no_langfuse(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)


# The names that take the thinking flag while no gateway model list is cached
# (none is in these tests); ``auto`` is no longer a gateway name.
VIRTUAL_IDS = frozenset({"chat", "fast", "code", "vision"})


def _expected_thinking(scenario: Scenario) -> bool | None:
    if scenario.reasoning_effort is None:
        return None
    return scenario.reasoning_effort not in ("none", "minimal")


# ---------------------------------------------------------------------------
# Request bytes
# ---------------------------------------------------------------------------


def test_the_golden_file_covers_every_scenario() -> None:
    assert set(GOLDEN) == {scenario.name for scenario in SCENARIOS}


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
@pytest.mark.parametrize("gateway", [None, False], ids=["no-keyword", "gate-off"])
async def test_gate_off_request_is_byte_identical_to_before(
    scenario: Scenario,
    gateway: bool | None,
) -> None:
    captured = await run_scenario(scenario, gateway=gateway)
    assert captured.stable() == GOLDEN[scenario.name]


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
async def test_gate_on_adds_only_the_documented_fields(scenario: Scenario) -> None:
    off = await run_scenario(scenario, gateway=False)
    on = await run_scenario(scenario, gateway=True)

    assert on.method == off.method
    assert on.url == off.url

    # Headers: the gate-off list, in the same order, plus documented additions.
    expected_added: dict[str, str] = {}
    off_names = {name for name, _ in off.headers}
    if "x-ziggy-scheduling-class" not in off_names:
        expected_added["x-ziggy-scheduling-class"] = "foreground"
    if scenario.session:
        expected_added["x-ziggy-session"] = SESSION_HASH
    if not scenario.stream:
        # with_raw_response exposes the response headers on non-streaming
        # calls; the SDK marks such requests with this header.
        expected_added["x-stainless-raw-response"] = "true"
    added = {name: value for name, value in on.headers if name not in off_names}
    assert added == expected_added
    kept = [(n, v) for n, v in on.headers if n in off_names and n != "content-length"]
    assert kept == [(n, v) for n, v in off.headers if n != "content-length"]

    # Body: identical bytes at the same base URL for every id except the
    # gateway's virtual names, which get the enable_thinking mapping.
    if scenario.model not in VIRTUAL_IDS:
        assert on.body == off.body
        return
    off_body = json.loads(off.body)
    on_body = json.loads(on.body)
    thinking = _expected_thinking(scenario)
    if thinking is None:
        assert on.body == off.body
        return
    assert on_body.pop("chat_template_kwargs") == {"enable_thinking": thinking}
    # Thinking travels only in the template kwargs behind the gateway.
    off_body.pop("reasoning_effort", None)
    assert "reasoning_effort" not in on_body
    assert on_body == off_body


@pytest.mark.parametrize("model", ["chat", "fast", "code", "vision"])
@pytest.mark.parametrize(
    ("effort", "thinking"),
    [(None, None), ("none", False), ("minimal", False), ("low", True), ("high", True), ("max", True)],
)
def test_build_kwargs_for_gateway_ids(model: str, effort: str | None, thinking: bool | None) -> None:
    provider = make_provider(spec_name="custom", api_base=GATEWAY_BASE, model=model, gateway=True)
    kwargs = provider._build_kwargs(
        messages=[{"role": "user", "content": "hi"}],
        tools=None,
        model=model,
        max_tokens=256,
        temperature=0.7,
        reasoning_effort=effort,
        tool_choice=None,
        provider_context=ProviderCallContext(session_id=SESSION_ID),
    )
    assert kwargs["model"] == model
    headers = kwargs["extra_headers"]
    assert headers["X-Ziggy-Scheduling-Class"] == "foreground"
    assert headers["X-Ziggy-Session"] == SESSION_HASH
    assert "reasoning_effort" not in kwargs
    if thinking is None:
        assert "extra_body" not in kwargs
    else:
        assert kwargs["extra_body"] == {"chat_template_kwargs": {"enable_thinking": thinking}}
    # The Qwen sampling numbers stay on Qwen ids.
    assert "top_p" not in kwargs and "presence_penalty" not in kwargs


@pytest.mark.parametrize("base", [GATEWAY_BASE, "http://localhost/v1"])
@pytest.mark.parametrize("effort", [None, "none", "high"])
@pytest.mark.parametrize("model", ["qwen3.6-35b", "glm-5.3-flash", "gpt-4o"])
def test_flag_leaves_the_body_of_concrete_ids_alone(base: str, effort: str | None, model: str) -> None:
    """Whatever body an id gets at a base URL with the flag off, it gets with
    the flag on: the local Qwen profile still depends on the URL, not the flag."""
    bodies = []
    for flag in (False, True):
        provider = make_provider(spec_name="custom", api_base=base, model=model, gateway=flag)
        kwargs = provider._build_kwargs(
            messages=[{"role": "user", "content": "hi"}],
            tools=None,
            model=model,
            max_tokens=256,
            temperature=0.3,
            reasoning_effort=effort,
            tool_choice=None,
        )
        kwargs.pop("extra_headers", None)
        bodies.append(kwargs)
    assert bodies[0] == bodies[1]


@pytest.mark.parametrize("effort", [None, "none", "high"])
def test_auto_is_a_plain_id_without_a_model_list(effort: str | None) -> None:
    """The gateway has no ``auto`` name: it keeps the flag-off body."""
    bodies = []
    for flag in (False, True):
        provider = make_provider(spec_name="custom", api_base=GATEWAY_BASE, model="auto", gateway=flag)
        kwargs = provider._build_kwargs(
            messages=[{"role": "user", "content": "hi"}],
            tools=None,
            model="auto",
            max_tokens=256,
            temperature=0.3,
            reasoning_effort=effort,
            tool_choice=None,
        )
        kwargs.pop("extra_headers", None)
        bodies.append(kwargs)
    assert bodies[0] == bodies[1]


def test_gateway_keeps_configured_template_kwargs() -> None:
    provider = make_provider(spec_name="custom", api_base=GATEWAY_BASE, model="code", gateway=True)
    provider._extra_body = {"chat_template_kwargs": {"other": 1}}
    kwargs = provider._build_kwargs(
        messages=[{"role": "user", "content": "hi"}],
        tools=None,
        model="code",
        max_tokens=256,
        temperature=0.7,
        reasoning_effort="none",
        tool_choice=None,
    )
    assert kwargs["extra_body"]["chat_template_kwargs"] == {"other": 1, "enable_thinking": False}


def test_gateway_sends_the_background_class() -> None:
    provider = make_provider(spec_name="custom", api_base=GATEWAY_BASE, model="auto", gateway=True)
    token = set_scheduling_class("background")
    try:
        kwargs = provider._build_kwargs(
            messages=[{"role": "user", "content": "hi"}],
            tools=None,
            model="auto",
            max_tokens=256,
            temperature=0.7,
            reasoning_effort=None,
            tool_choice=None,
        )
    finally:
        reset_scheduling_class(token)
    assert kwargs["extra_headers"]["X-Ziggy-Scheduling-Class"] == "background"
    assert "X-Ziggy-Session" not in kwargs["extra_headers"]


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
async def test_the_raw_session_key_never_leaves_the_runtime(scenario: Scenario) -> None:
    on = await run_scenario(scenario, gateway=True)
    assert all("chat-123" not in value for _, value in on.headers)
    assert b"chat-123" not in on.body


def test_gate_off_never_sends_gateway_fields_for_gateway_ids() -> None:
    provider = make_provider(spec_name="custom", api_base=GATEWAY_BASE, model="code", gateway=False)
    kwargs = provider._build_kwargs(
        messages=[{"role": "user", "content": "hi"}],
        tools=None,
        model="code",
        max_tokens=256,
        temperature=0.7,
        reasoning_effort="high",
        tool_choice=None,
        provider_context=ProviderCallContext(session_id=SESSION_ID),
    )
    assert "extra_headers" not in kwargs
    assert "extra_body" not in kwargs


# ---------------------------------------------------------------------------
# Config gate
# ---------------------------------------------------------------------------


def test_the_gate_is_off_by_default_and_not_saved_while_off() -> None:
    config = ProviderConfig()
    assert config.inference_gateway is False
    assert "inferenceGateway" not in config.model_dump(by_alias=True)
    assert "inference_gateway" not in config.model_dump()
    on = ProviderConfig.model_validate({"inferenceGateway": True})
    assert on.inference_gateway is True
    assert on.model_dump(by_alias=True)["inferenceGateway"] is True


def test_the_gate_reads_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NANOBOT_PROVIDERS__CUSTOM__INFERENCE_GATEWAY", "true")
    assert Config().providers.custom.inference_gateway is True


def _gateway_config(flag: bool | None) -> Config:
    custom: dict[str, Any] = {"apiKey": "k", "apiBase": GATEWAY_BASE}
    if flag is not None:
        custom["inferenceGateway"] = flag
    return Config.model_validate({
        "agents": {"defaults": {"model": "auto", "provider": "custom"}},
        "providers": {"custom": custom},
    })


@pytest.mark.parametrize(("flag", "expected"), [(None, False), (False, False), (True, True)])
def test_factory_passes_the_gate_to_the_provider(flag: bool | None, expected: bool) -> None:
    from nanobot.providers.factory import build_provider_snapshot

    provider = build_provider_snapshot(_gateway_config(flag)).provider
    assert getattr(provider, "_inference_gateway") is expected


def test_flipping_the_gate_rebuilds_the_provider() -> None:
    from nanobot.providers.factory import provider_signature

    assert provider_signature(_gateway_config(None)) == provider_signature(_gateway_config(False))
    assert provider_signature(_gateway_config(False)) != provider_signature(_gateway_config(True))


# ---------------------------------------------------------------------------
# X-Ziggy-Routed-Model
# ---------------------------------------------------------------------------


async def _call(provider: Any, *, stream: bool) -> LLMResponse:
    kwargs: dict[str, Any] = {
        "messages": [{"role": "user", "content": "hi"}],
        "model": "auto",
        "max_tokens": 64,
    }
    if stream:
        return await provider.chat_stream(**kwargs)
    return await provider.chat(**kwargs)


@pytest.mark.parametrize("stream", [False, True], ids=["non-stream", "stream"])
async def test_routed_model_is_read_from_the_response(stream: bool) -> None:
    provider = make_provider(spec_name="custom", api_base=GATEWAY_BASE, model="auto", gateway=True)
    with capture_requests(ResponsePlan(headers={"X-Ziggy-Routed-Model": "qwen3.6-35b"})):
        response = await _call(provider, stream=stream)
    assert response.finish_reason == "stop"
    assert response.content == "ok"
    assert response.routed_model == "qwen3.6-35b"


@pytest.mark.parametrize("stream", [False, True], ids=["non-stream", "stream"])
async def test_routed_model_is_none_without_the_header(stream: bool) -> None:
    provider = make_provider(spec_name="custom", api_base=GATEWAY_BASE, model="auto", gateway=True)
    with capture_requests():
        response = await _call(provider, stream=stream)
    assert response.routed_model is None


@pytest.mark.parametrize("stream", [False, True], ids=["non-stream", "stream"])
async def test_gate_off_ignores_the_routed_header(stream: bool) -> None:
    provider = make_provider(spec_name="custom", api_base=GATEWAY_BASE, model="auto", gateway=False)
    with capture_requests(ResponsePlan(headers={"X-Ziggy-Routed-Model": "qwen3.6-35b"})):
        response = await _call(provider, stream=stream)
    assert response.routed_model is None


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"X-Ziggy-Routed-Model": " glm-5.3-flash "}, "glm-5.3-flash"),
        ({"x-ziggy-routed-model": "m"}, "m"),
        ({"X-Ziggy-Routed-Model": ""}, None),
        ({"X-Ziggy-Routed-Model": "a\x00b"}, "a b"),
        ({"X-Ziggy-Routed-Model": "x" * 500}, "x" * 199 + "…"),
        ({}, None),
        (None, None),
        ("not-a-mapping", None),
    ],
)
def test_routed_model_parsing_is_tolerant(headers: Any, expected: str | None) -> None:
    assert routed_model_from_headers(headers) == expected


# ---------------------------------------------------------------------------
# 503 model_unavailable
# ---------------------------------------------------------------------------

UNAVAILABLE_BODY = {
    "error": {
        "code": "model_unavailable",
        "message": "model code is paused",
        "model": "code",
        "status": "paused",
        "status_reason": "Training run",
        "status_until": "2026-12-17T14:00:00Z",
    }
}


def _unavailable_plan(body: Any = None) -> ResponsePlan:
    return ResponsePlan(
        status=503,
        headers={"Retry-After": "120"},
        json_body=UNAVAILABLE_BODY if body is None else body,
    )


@pytest.mark.parametrize("stream", [False, True], ids=["non-stream", "stream"])
async def test_model_unavailable_is_a_final_error(stream: bool) -> None:
    provider = make_provider(spec_name="custom", api_base=GATEWAY_BASE, model="code", gateway=True)
    with capture_requests(_unavailable_plan()):
        response = await _call(provider, stream=stream)
    assert response.finish_reason == "error"
    assert response.error_status_code == 503
    assert response.error_kind == "model_unavailable"
    assert response.error_should_retry is False
    assert response.retry_after == 120
    assert response.model_unavailable == ModelUnavailable(
        model="code",
        status="paused",
        status_reason="Training run",
        status_until="2026-12-17T14:00:00Z",
    )
    assert LLMProvider.public_error_kind(response) == "model_unavailable"
    assert not LLMProvider.is_transient_response(response)


async def test_gate_off_503_is_handled_as_before() -> None:
    provider = make_provider(spec_name="custom", api_base=GATEWAY_BASE, model="code", gateway=False)
    with capture_requests(_unavailable_plan()):
        response = await _call(provider, stream=False)
    assert response.error_kind is None
    assert response.model_unavailable is None
    assert LLMProvider.public_error_kind(response) == "server"
    assert LLMProvider.is_transient_response(response)


async def test_other_503s_stay_transient_behind_the_gateway() -> None:
    provider = make_provider(spec_name="custom", api_base=GATEWAY_BASE, model="code", gateway=True)
    body = {"error": {"code": "overloaded", "message": "busy"}}
    with capture_requests(_unavailable_plan(body)):
        response = await _call(provider, stream=False)
    assert response.error_kind is None
    assert LLMProvider.is_transient_response(response)


async def test_model_unavailable_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_sleep(_delay: float) -> None:
        raise AssertionError("model_unavailable must not wait for a retry")

    monkeypatch.setattr("nanobot.providers.base.asyncio.sleep", _no_sleep)
    provider = make_provider(spec_name="custom", api_base=GATEWAY_BASE, model="code", gateway=True)
    # An image in the prompt would normally earn one retry without images.
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "what is this?"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
            ],
        }
    ]
    with capture_requests(_unavailable_plan()) as captured:
        response = await provider.chat_stream_with_retry(messages=messages, model="code")
    assert len(captured) == 1
    assert response.error_kind == "model_unavailable"


async def test_model_unavailable_does_not_go_to_fallback_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nanobot.providers.fallback_provider import FallbackProvider

    async def _no_sleep(_delay: float) -> None:
        raise AssertionError("model_unavailable must not wait for a retry")

    monkeypatch.setattr("nanobot.providers.base.asyncio.sleep", _no_sleep)
    primary = make_provider(spec_name="custom", api_base=GATEWAY_BASE, model="code", gateway=True)
    fallback = MagicMock(spec=LLMProvider)
    fallback.chat_stream = AsyncMock(return_value=LLMResponse(content="from fallback"))
    fallback.chat = AsyncMock(return_value=LLMResponse(content="from fallback"))
    factory = MagicMock(return_value=fallback)
    provider = FallbackProvider(primary, [object()], factory)
    with capture_requests(_unavailable_plan()) as captured:
        response = await provider.chat_stream_with_retry(
            messages=[{"role": "user", "content": "hi"}],
            model="code",
        )
    assert len(captured) == 1
    assert response.error_kind == "model_unavailable"
    assert factory.call_count == 0
    assert fallback.chat_stream.await_count == 0
    assert fallback.chat.await_count == 0


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (UNAVAILABLE_BODY, ModelUnavailable("code", "paused", "Training run", "2026-12-17T14:00:00Z")),
        # The OpenAI SDK passes the inner error object as the body.
        (UNAVAILABLE_BODY["error"], ModelUnavailable("code", "paused", "Training run", "2026-12-17T14:00:00Z")),
        # A status this runtime does not know yet is kept as sent.
        ({"error": {"code": "model_unavailable", "status": "maintenance"}}, ModelUnavailable(status="maintenance")),
        # Missing optional fields.
        ({"error": {"code": "model_unavailable"}}, ModelUnavailable()),
        ({"error": {"code": "MODEL_UNAVAILABLE", "model": "fast"}}, ModelUnavailable(model="fast")),
        # Wrong types and nulls are dropped, extra fields ignored.
        (
            {"error": {"code": "model_unavailable", "model": 7, "status": None,
                       "status_reason": ["x"], "status_until": {}, "new_field": 1}},
            ModelUnavailable(),
        ),
        ({"error": {"code": "overloaded"}}, None),
        ({"error": "model_unavailable"}, None),
        ({"code": 503}, None),
        ("model_unavailable", None),
        (None, None),
        ([], None),
    ],
)
def test_model_unavailable_parsing_is_tolerant(payload: Any, expected: ModelUnavailable | None) -> None:
    assert parse_model_unavailable(payload) == expected


@pytest.mark.parametrize(
    ("info", "text"),
    [
        (
            ModelUnavailable("code", "paused", "Training run", "2026-12-17T14:00:00Z"),
            'The model "code" is paused until 14:00 UTC on Dec 17: Training run. Please try again later.',
        ),
        (
            ModelUnavailable("code", "paused", None, None),
            'The model "code" is paused for now. Please try again later.',
        ),
        (
            ModelUnavailable("code", "paused", "Swap.", "not-a-time"),
            'The model "code" is paused for now: Swap. Please try again later.',
        ),
        (
            ModelUnavailable("fast", "down", None, None),
            'The model "fast" is offline right now. Please try again later.',
        ),
        (
            ModelUnavailable("fast", "maintenance", "Upgrade", None),
            'The model "fast" is not available right now: Upgrade. Please try again later.',
        ),
        (
            ModelUnavailable(),
            "The model is not available right now. Please try again later.",
        ),
        (None, "The model is not available right now. Please try again later."),
    ],
)
def test_model_unavailable_message(info: ModelUnavailable | None, text: str) -> None:
    assert model_unavailable_message(info) == text



def test_the_error_kind_alone_blocks_retry_and_fallback() -> None:
    """A response marked model_unavailable stays final even if a wrapper
    drops error_should_retry: 503 alone would mean retry and fallback."""
    from nanobot.providers.fallback_provider import FallbackProvider

    response = LLMResponse(
        content="Error",
        finish_reason="error",
        error_status_code=503,
        error_kind="model_unavailable",
    )
    assert not LLMProvider.is_transient_response(response)
    assert not FallbackProvider._should_fallback(response)
    plain = LLMResponse(content="Error", finish_reason="error", error_status_code=503)
    assert LLMProvider.is_transient_response(plain)
    assert FallbackProvider._should_fallback(plain)


class _Scripted(LLMProvider):
    def __init__(self, name: str, response: LLMResponse) -> None:
        super().__init__(provider_name=name)
        self._response = response
        self.calls = 0

    async def chat(self, *args: Any, **kwargs: Any) -> LLMResponse:
        self.calls += 1
        return self._response

    async def chat_stream(self, *args: Any, **kwargs: Any) -> LLMResponse:
        self.calls += 1
        return self._response

    def get_default_model(self) -> str:
        return "primary"


def _preset(model: str) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(
        model=model,
        max_tokens=64,
        temperature=0.1,
        reasoning_effort=None,
        context_window_tokens=None,
    )


@pytest.mark.parametrize("stream", [False, True], ids=["non-stream", "stream"])
async def test_a_refusal_from_a_fallback_candidate_ends_the_chain(
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    """Rule: model_unavailable from ANY candidate is final and is what the
    user sees. The gateway's refusal names the model and the gateway already
    did its own fallback; trying the next configured model would hide it."""
    from nanobot.providers.fallback_provider import FallbackProvider

    async def _instant(_delay: float) -> None:
        return None

    # The primary's ordinary error may be retried; that is not under test.
    monkeypatch.setattr("nanobot.providers.base.asyncio.sleep", _instant)
    primary = _Scripted("primary", LLMResponse(
        content="overloaded", finish_reason="error", error_status_code=502,
    ))
    refusal = LLMResponse(
        content="Error",
        finish_reason="error",
        error_status_code=503,
        error_kind="model_unavailable",
        error_should_retry=False,
        model_unavailable=ModelUnavailable("code", "paused", "Training run", None),
    )
    b = _Scripted("b", refusal)
    c = _Scripted("c", LLMResponse(content="from c"))
    providers = {"b": b, "c": c}
    provider = FallbackProvider(
        primary, [_preset("b"), _preset("c")], lambda preset: providers[preset.model],
    )
    call = provider.chat_stream_with_retry if stream else provider.chat_with_retry
    response = await call(messages=[{"role": "user", "content": "hi"}])
    assert primary.calls >= 1
    assert (b.calls, c.calls) == (1, 0)
    assert response.error_kind == "model_unavailable"
    assert response.model_unavailable == refusal.model_unavailable
    assert response.is_fallback is True


_TOTAL_CASES: list[Any] = [
    ModelUnavailable("code", "paused", "r", "9999-12-31T23:59:59-01:00"),
    ModelUnavailable("code", "paused", "r", "0001-01-01T00:00:00+01:00"),
    ModelUnavailable("code", "paused", "r", "0001-01-01T00:00:00"),
    ModelUnavailable("code", "paused", "r", "9999-12-31T23:59:59"),
    ModelUnavailable("code", "paused", "r", "2026-13-45T99:99:99Z"),
    ModelUnavailable("code", "paused", "r", "Z" * 100_000),
    ModelUnavailable(cast(Any, 7), cast(Any, {"a": 1}), cast(Any, ["x"]), cast(Any, 1.5)),
    ModelUnavailable(cast(Any, {"nested": {"deep": [1, 2]}}), cast(Any, None), cast(Any, b"bytes"), cast(Any, object())),
    ModelUnavailable("m" * 100_000, "paused", "r" * 100_000, None),
    cast(Any, "not a ModelUnavailable"),
    cast(Any, 42),
]


@pytest.mark.parametrize("info", _TOTAL_CASES)
def test_the_message_is_total(info: Any) -> None:
    text = model_unavailable_message(info)
    assert isinstance(text, str)
    assert text.startswith("The model")
    assert text.endswith("Please try again later.")
    assert len(text) < 1_000


@pytest.mark.parametrize(
    "payload",
    [
        {"error": {"code": "model_unavailable", "status": "paused",
                   "status_until": "9999-12-31T23:59:59-01:00"}},
        {"error": {"code": "model_unavailable", "status": "paused",
                   "status_until": "0001-01-01T00:00:00+01:00"}},
        {"error": {"code": "model_unavailable", "model": {"x": [1]}, "status": 3,
                   "status_reason": "r" * 100_000, "status_until": []}},
    ],
)
def test_parse_then_message_never_raises(payload: Any) -> None:
    info = parse_model_unavailable(payload)
    assert info is not None
    assert model_unavailable_message(info).endswith("Please try again later.")


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (
            "[Sign in](https://example.invalid/)",
            'The model "code" is paused for now: '
            "\\[Sign in\\]\\(https://example\\.invalid/\\). Please try again later.",
        ),
        (
            "![x](https://example.invalid/a.png)",
            'The model "code" is paused for now: '
            "\\!\\[x\\]\\(https://example\\.invalid/a\\.png\\). Please try again later.",
        ),
        (
            "<img src=x onerror=alert(1)>",
            'The model "code" is paused for now: '
            "\\<img src=x onerror=alert\\(1\\)\\>. Please try again later.",
        ),
        (
            "use `rm -rf`",
            'The model "code" is paused for now: '
            "use \\`rm \\-rf\\`. Please try again later.",
        ),
        (
            "line one\n\n# line two",
            'The model "code" is paused for now: '
            "line one \\# line two. Please try again later.",
        ),
    ],
)
def test_reason_is_rendered_as_literal_text(reason: str, expected: str) -> None:
    info = parse_model_unavailable(
        {"error": {"code": "model_unavailable", "model": "code", "status": "paused",
                   "status_reason": reason}}
    )
    assert model_unavailable_message(info) == expected


def test_model_id_is_rendered_as_literal_text() -> None:
    info = ModelUnavailable("[x](https://example.invalid/)", "down", None, None)
    assert model_unavailable_message(info) == (
        'The model "\\[x\\]\\(https://example\\.invalid/\\)" is offline right now. '
        "Please try again later."
    )


def test_a_formatting_bug_still_yields_a_sentence(monkeypatch: pytest.MonkeyPatch) -> None:
    import nanobot.providers.inference_gateway as gateway_module

    def _broken(_value: object) -> str:
        raise RuntimeError("formatting bug")

    monkeypatch.setattr(gateway_module, "_format_until", _broken)
    info = ModelUnavailable("code", "paused", "r", "2026-12-17T14:00:00Z")
    assert model_unavailable_message(info) == (
        "The model is not available right now. Please try again later."
    )
