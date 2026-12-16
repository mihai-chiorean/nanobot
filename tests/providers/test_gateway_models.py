"""The inference gateway's model list: allowlist, client cache, thinking flag.

Gateway answers come from ``tests/fixtures/gateway/models_fixtures.json``, a
byte-for-byte copy of the fixture file the gateway generates from its own
serializers (pinned by sha256 below). Every network call goes through an
``httpx.MockTransport``; time is a fake clock, so nothing sleeps.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from inference_gateway_capture import (
    GATEWAY_BASE,
    GOLDEN_PATH_NAME,
    SCENARIOS,
    SESSION_ID,
    make_provider,
    run_scenario,
)
from loguru import logger

from nanobot.providers.base import ProviderCallContext
from nanobot.providers.gateway_models import (
    CACHE_TTL_S,
    GatewayModelsClient,
    find_gateway_models,
    gateway_models_client,
    reset_gateway_models_registry,
    run_gateway_models_refresher,
    sanitize_models,
)
from nanobot.providers.inference_gateway import (
    ModelUnavailable,
    PromptTooLong,
    parse_model_unavailable,
    parse_prompt_too_long,
)

FIXTURE_PATH = Path(__file__).parents[1] / "fixtures" / "gateway" / "models_fixtures.json"
FIXTURE_SHA256 = "457425fac5d2742fe6444b90b1055c69c9d5638a8429fd839c9490f5cd97e646"
FIXTURES: dict[str, Any] = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))["fixtures"]
MODEL_KEYS = sorted(key for key in FIXTURES if key.startswith("models."))

TOKEN = "cap-secret-token-0123456789"
BASE = "http://gateway.example.test/v1"
GOLDEN = json.loads(
    (Path(__file__).parent / "fixtures" / GOLDEN_PATH_NAME).read_text(encoding="utf-8")
)

ENTRY_KEYS = {
    "id",
    "display_name",
    "description",
    "default",
    "virtual",
    "status",
    "status_code",
    "status_reason",
    "status_until",
    "capabilities",
    "thinking",
    "speed_class",
}
VIRTUAL_KEYS = ENTRY_KEYS | {"resolves_to", "fallbacks"}


@pytest.fixture(autouse=True)
def _clean_registry() -> Iterator[None]:
    reset_gateway_models_registry()
    yield
    reset_gateway_models_registry()


@pytest.fixture(autouse=True)
def _no_langfuse(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.wall = datetime(2030, 1, 1, tzinfo=timezone.utc)

    def advance(self, seconds: float) -> None:
        self.now += seconds
        self.wall += timedelta(seconds=seconds)


class FakeGateway:
    """Serves one fixture body; honours If-None-Match with the fixture ETag."""

    def __init__(self, key: str = "models.all_online", body: Any = None) -> None:
        self.key = key
        self.body = body
        self.requests: list[httpx.Request] = []
        self.fail: Callable[[httpx.Request], httpx.Response] | None = None
        self.gate: asyncio.Event | None = None

    @property
    def etag(self) -> str:
        return FIXTURES[self.key]["headers"]["ETag"]

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.gate is not None:
            await self.gate.wait()
        if self.fail is not None:
            return self.fail(request)
        if request.headers.get("If-None-Match") == self.etag and self.body is None:
            return httpx.Response(304, headers={"ETag": self.etag})
        body = self.body if self.body is not None else FIXTURES[self.key]["response"]
        return httpx.Response(200, json=body, headers={"ETag": self.etag})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)


def _client(gateway: FakeGateway, clock: Clock, base: str = BASE) -> GatewayModelsClient:
    return GatewayModelsClient(
        base,
        TOKEN,
        transport=gateway.transport(),
        clock=lambda: clock.now,
        wall_clock=lambda: clock.wall,
    )


def _connect_error(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


# ---------------------------------------------------------------------------
# Fixture pin
# ---------------------------------------------------------------------------


def test_gateway_fixture_is_the_pinned_copy() -> None:
    assert hashlib.sha256(FIXTURE_PATH.read_bytes()).hexdigest() == FIXTURE_SHA256


# ---------------------------------------------------------------------------
# Allowlist
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key", MODEL_KEYS)
def test_fixture_entries_keep_exactly_the_allowlist(key: str) -> None:
    raw = FIXTURES[key]["response"]
    models = sanitize_models(raw)
    assert models is not None
    assert [m["id"] for m in models] == [m["id"] for m in raw["data"]]
    for entry, source in zip(models, raw["data"]):
        expected = VIRTUAL_KEYS if source["virtual"] else ENTRY_KEYS
        assert set(entry) == expected
        assert "object" not in entry and "owned_by" not in entry
        assert set(entry["capabilities"]) == {"images", "tools", "max_prompt_tokens"}
        assert set(entry["thinking"]) == {"supported", "default"}
        # Every kept value is the gateway's own value.
        for field in expected:
            assert entry[field] == source[field], field
    assert sum(1 for m in models if m["default"]) == 1


def test_unknown_fields_are_dropped_at_every_level() -> None:
    raw = copy.deepcopy(FIXTURES["models.all_online"]["response"])
    raw["backend"] = "http://backend-0.example.test:9000"
    entry = raw["data"][0]
    entry["backend_url"] = "http://backend-1.example.test:8000/v1"
    entry["created"] = 1700000000
    entry["capabilities"]["host"] = "backend-2.example.test"
    entry["capabilities"]["audio"] = True
    entry["thinking"]["endpoint"] = "http://backend-3.example.test"
    entry["routing"] = {"hosts": ["backend-4.example.test"]}
    raw["data"][3]["internal_name"] = "backend-5.example.test"

    models = sanitize_models(raw)

    assert models is not None
    assert set(models[0]) == VIRTUAL_KEYS
    assert set(models[0]["capabilities"]) == {"images", "tools", "max_prompt_tokens"}
    assert set(models[0]["thinking"]) == {"supported", "default"}
    assert set(models[3]) == ENTRY_KEYS
    dumped = json.dumps(models)
    assert "example.test" not in dumped
    assert "backend" not in dumped
    assert '"object"' not in dumped and "owned_by" not in dumped


def _entry(**fields: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "m1",
        "display_name": "M1",
        "description": "d",
        "default": False,
        "virtual": False,
        "status": "online",
        "status_code": None,
        "status_reason": None,
        "status_until": None,
        "capabilities": {"images": True, "tools": True, "max_prompt_tokens": 1000},
        "thinking": {"supported": True, "default": False},
        "speed_class": "fast",
    }
    base.update(fields)
    return base


def _one(**fields: Any) -> dict[str, Any] | None:
    models = sanitize_models({"data": [_entry(**fields)]})
    assert models is not None
    return models[0] if models else None


@pytest.mark.parametrize(
    "bad_id",
    [None, 7, "", ["m1"], {"id": "m1"}, "x" * 129, "has space", "tab\there", "nl\n"],
)
def test_entry_without_a_usable_id_is_skipped(bad_id: Any) -> None:
    assert _one(id=bad_id) is None


def test_id_at_the_cap_is_kept() -> None:
    entry = _one(id="x" * 128)
    assert entry is not None and entry["id"] == "x" * 128


@pytest.mark.parametrize(
    ("fields", "check"),
    [
        ({"display_name": 5}, lambda e: e["display_name"] is None),
        ({"display_name": "x" * 100}, lambda e: e["display_name"] == "x" * 48),
        # A multi-byte character is never split by the byte cap.
        ({"display_name": "é" * 30}, lambda e: e["display_name"] == "é" * 24),
        ({"description": "y" * 500}, lambda e: e["description"] == "y" * 200),
        ({"description": ["d"]}, lambda e: e["description"] is None),
        ({"status_reason": "z" * 300}, lambda e: e["status_reason"] == "z" * 120),
        ({"status_reason": "a\x00b‮c"}, lambda e: e["status_reason"] == "a b c"),
        ({"default": "true"}, lambda e: e["default"] is False),
        ({"default": 1}, lambda e: e["default"] is False),
        ({"status": None}, lambda e: e["status"] is None),
        ({"status": "maintenance"}, lambda e: e["status"] == "maintenance"),
        ({"status": 3}, lambda e: e["status"] is None),
        ({"status_code": False}, lambda e: e["status_code"] is None),
        ({"status_until": "tomorrow"}, lambda e: e["status_until"] is None),
        ({"status_until": 1893456000}, lambda e: e["status_until"] is None),
        (
            {"status_until": "2030-01-01T03:00:00Z"},
            lambda e: e["status_until"] == "2030-01-01T03:00:00Z",
        ),
        (
            {"capabilities": ["images"]},
            lambda e: (
                e["capabilities"]
                == {
                    "images": False,
                    "tools": False,
                    "max_prompt_tokens": None,
                }
            ),
        ),
        (
            {"capabilities": {"images": "yes", "tools": 1, "max_prompt_tokens": "16384"}},
            lambda e: (
                e["capabilities"]
                == {
                    "images": False,
                    "tools": False,
                    "max_prompt_tokens": None,
                }
            ),
        ),
        (
            {"capabilities": {"max_prompt_tokens": True}},
            lambda e: e["capabilities"]["max_prompt_tokens"] is None,
        ),
        (
            {"capabilities": {"max_prompt_tokens": -1}},
            lambda e: e["capabilities"]["max_prompt_tokens"] is None,
        ),
        (
            {"capabilities": {"max_prompt_tokens": 1.5}},
            lambda e: e["capabilities"]["max_prompt_tokens"] is None,
        ),
        ({"thinking": None}, lambda e: e["thinking"] == {"supported": False, "default": False}),
        ({"thinking": {"supported": "true"}}, lambda e: e["thinking"]["supported"] is False),
        ({"speed_class": {"x": 1}}, lambda e: e["speed_class"] is None),
        # Not virtual (or not a real bool): the virtual-only fields are left out.
        (
            {"virtual": "yes", "resolves_to": "m2", "fallbacks": ["m3"]},
            lambda e: e["virtual"] is False and "resolves_to" not in e and "fallbacks" not in e,
        ),
        (
            {"virtual": True, "resolves_to": 5, "fallbacks": "m3"},
            lambda e: e["resolves_to"] is None and e["fallbacks"] == [],
        ),
        ({"virtual": True}, lambda e: e["resolves_to"] is None and e["fallbacks"] == []),
        (
            {"virtual": True, "resolves_to": "m2", "fallbacks": ["m3", 4, None, "", "m4"]},
            lambda e: e["resolves_to"] == "m2" and e["fallbacks"] == ["m3", "m4"],
        ),
    ],
)
def test_wrong_types_become_null_false_or_empty(
    fields: dict[str, Any], check: Callable[[dict[str, Any]], bool]
) -> None:
    entry = _one(**fields)
    assert entry is not None
    assert check(entry), entry


@pytest.mark.parametrize(
    "payload",
    [None, [], "list", {"object": "list"}, {"data": "x"}, {"data": {"id": "m1"}}],
)
def test_unusable_body_is_none(payload: Any) -> None:
    assert sanitize_models(payload) is None


def test_bad_entries_are_skipped_and_duplicates_and_extra_defaults_dropped() -> None:
    models = sanitize_models(
        {
            "data": [
                "m0",
                None,
                _entry(id="m1", default=True),
                _entry(id="m1", display_name="dup"),
                _entry(id="m2", default=True),
            ]
        }
    )
    assert models is not None
    assert [(m["id"], m["default"], m["display_name"]) for m in models] == [
        ("m1", True, "M1"),
        ("m2", False, "M1"),
    ]


# ---------------------------------------------------------------------------
# Client: fetch, revalidate, cache, failure
# ---------------------------------------------------------------------------


async def test_fetch_sends_the_key_and_returns_a_live_list() -> None:
    gateway, clock = FakeGateway(), Clock()
    client = _client(gateway, clock)

    result = await client.get()

    assert result.source == "live"
    assert result.checked_at == clock.wall
    assert [m["id"] for m in result.models][:3] == ["code", "fast", "vision"]
    (request,) = gateway.requests
    assert request.method == "GET"
    assert str(request.url) == BASE + "/models"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert "If-None-Match" not in request.headers


async def test_gateway_304_keeps_the_list_and_refreshes_checked_at() -> None:
    gateway, clock = FakeGateway(), Clock()
    client = _client(gateway, clock)
    first = await client.get()
    clock.advance(CACHE_TTL_S)

    second = await client.get()

    assert len(gateway.requests) == 2
    assert gateway.requests[1].headers["If-None-Match"] == gateway.etag
    assert second.source == "live"
    assert second.models == first.models
    assert second.checked_at == clock.wall != first.checked_at


async def test_a_changed_list_replaces_the_cache() -> None:
    gateway, clock = FakeGateway(), Clock()
    client = _client(gateway, clock)
    await client.get()
    gateway.key = "models.one_paused"
    clock.advance(CACHE_TTL_S)

    result = await client.get()

    statuses = {m["id"]: m["status"] for m in result.models}
    assert statuses["qwen4-35b-a3b"] == "paused"


async def test_cache_window_is_ten_seconds() -> None:
    gateway, clock = FakeGateway(), Clock()
    client = _client(gateway, clock)
    await client.get()
    clock.advance(CACHE_TTL_S - 0.001)
    await client.get()
    assert len(gateway.requests) == 1
    clock.advance(0.001)
    await client.get()
    assert len(gateway.requests) == 2


async def test_concurrent_callers_share_one_request() -> None:
    gateway, clock = FakeGateway(), Clock()
    gateway.gate = asyncio.Event()
    client = _client(gateway, clock)

    callers = [asyncio.create_task(client.get()) for _ in range(12)]
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    gateway.gate.set()
    results = await asyncio.gather(*callers)

    assert len(gateway.requests) == 1
    assert {r.source for r in results} == {"live"}
    assert len({id(r.models) for r in results}) == 1


async def test_a_cancelled_caller_does_not_cancel_the_shared_request() -> None:
    gateway, clock = FakeGateway(), Clock()
    gateway.gate = asyncio.Event()
    client = _client(gateway, clock)
    first = asyncio.create_task(client.get())
    second = asyncio.create_task(client.get())
    await asyncio.sleep(0)
    first.cancel()
    gateway.gate.set()

    result = await second

    assert result.source == "live" and len(gateway.requests) == 1


@pytest.mark.parametrize(
    "fail",
    [
        _connect_error,
        lambda request: httpx.Response(500, json={"error": "internal"}),
        lambda request: httpx.Response(401, json={"error": "unauthorized"}),
        lambda request: httpx.Response(200, content=b"<html>not json"),
        lambda request: httpx.Response(200, json={"object": "list"}),
        lambda request: httpx.Response(200, content=b"[" * 300_000),
    ],
    ids=["connect", "500", "401", "not-json", "no-data", "too-large"],
)
async def test_gateway_down_gives_cached_then_unavailable(
    fail: Callable[[httpx.Request], httpx.Response],
) -> None:
    # Nothing ever fetched: unavailable, empty.
    gateway, clock = FakeGateway(), Clock()
    gateway.fail = fail
    never = await _client(gateway, clock).get()
    assert never.source == "unavailable"
    assert never.models == () and never.checked_at is None

    # A good list first, then the gateway fails: the last good list, cached.
    gateway, clock = FakeGateway(), Clock()
    client = _client(gateway, clock)
    good = await client.get()
    good_at = good.checked_at
    clock.advance(CACHE_TTL_S)
    gateway.fail = fail

    cached = await client.get()

    assert cached.source == "cached"
    assert cached.models == good.models
    assert cached.checked_at == good_at


async def test_a_304_with_nothing_cached_is_a_failure() -> None:
    gateway, clock = FakeGateway(), Clock()
    gateway.fail = lambda request: httpx.Response(304)
    result = await _client(gateway, clock).get()
    assert result.source == "unavailable" and result.models == ()


async def test_a_failure_is_not_retried_within_the_window() -> None:
    gateway, clock = FakeGateway(), Clock()
    gateway.fail = _connect_error
    client = _client(gateway, clock)
    await client.get()
    clock.advance(CACHE_TTL_S / 2)
    await client.get()
    assert len(gateway.requests) == 1


async def test_snapshot_ages_from_live_to_cached_without_fetching() -> None:
    gateway, clock = FakeGateway(), Clock()
    client = _client(gateway, clock)
    assert client.snapshot().source == "unavailable"
    await client.get()
    assert client.snapshot().source == "live"
    clock.advance(CACHE_TTL_S)
    assert client.snapshot().source == "cached"
    assert len(gateway.requests) == 1


async def test_the_token_never_reaches_the_logs(caplog: pytest.LogCaptureFixture) -> None:
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(str(message)), level="TRACE")
    caplog.set_level(logging.DEBUG)
    try:
        for fail in (
            None,
            _connect_error,
            lambda request: httpx.Response(401, json={"error": "unauthorized", "token": TOKEN}),
            lambda request: httpx.Response(200, content=TOKEN.encode()),
        ):
            gateway, clock = FakeGateway(), Clock()
            gateway.fail = fail
            await _client(gateway, clock).get()
    finally:
        logger.remove(sink)
    assert lines, "expected the failures to be logged"
    assert all(TOKEN not in line for line in lines)
    assert TOKEN not in caplog.text


async def test_refresher_fills_the_cache_and_survives_errors() -> None:
    gateway, clock = FakeGateway(), Clock()
    client = _client(gateway, clock)
    calls = 0

    def resolve() -> GatewayModelsClient | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("provider swap in progress")
        return client

    task = asyncio.create_task(run_gateway_models_refresher(resolve, interval_s=0))
    for _ in range(50):
        await asyncio.sleep(0)
        if client.snapshot().source == "live":
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert client.snapshot().source == "live"


# ---------------------------------------------------------------------------
# Registry and provider wiring
# ---------------------------------------------------------------------------


def test_providers_on_one_gateway_share_a_client() -> None:
    a = make_provider(spec_name="custom", api_base=GATEWAY_BASE, model="code", gateway=True)
    b = make_provider(spec_name="custom", api_base=GATEWAY_BASE, model="fast", gateway=True)
    off = make_provider(spec_name="custom", api_base=GATEWAY_BASE, model="code", gateway=False)

    assert a.gateway_models is not None
    assert a.gateway_models is b.gateway_models
    assert off.gateway_models is None
    assert find_gateway_models(a) is a.gateway_models
    assert find_gateway_models(off) is None
    assert gateway_models_client(None, "k") is None


def test_find_looks_through_a_fallback_wrapper() -> None:
    from nanobot.providers.fallback_provider import FallbackProvider

    primary = make_provider(spec_name="custom", api_base=GATEWAY_BASE, model="code", gateway=True)
    wrapped = FallbackProvider(
        primary=primary, fallback_presets=[], provider_factory=lambda p: primary
    )
    assert find_gateway_models(wrapped) is primary.gateway_models


# ---------------------------------------------------------------------------
# Thinking flag
# ---------------------------------------------------------------------------


def _kwargs(provider: Any, model: str, effort: str | None) -> dict[str, Any]:
    return provider._build_kwargs(
        messages=[{"role": "user", "content": "hi"}],
        tools=None,
        model=model,
        max_tokens=256,
        temperature=0.3,
        reasoning_effort=effort,
        tool_choice=None,
        provider_context=ProviderCallContext(session_id=SESSION_ID),
    )


async def _provider_with_list(
    model: str,
    body: Any | None,
    *,
    gateway_flag: bool = True,
) -> tuple[Any, FakeGateway]:
    """A gateway provider whose shared list holds ``body`` (None: never fetched)."""
    fake = FakeGateway(body=body)
    clock = Clock()
    if body is not None:
        shared = gateway_models_client(GATEWAY_BASE, "test-key")
        assert shared is not None
        shared._transport = fake.transport()
        shared._clock = lambda: clock.now
        await shared.get()
    provider = make_provider(
        spec_name="custom", api_base=GATEWAY_BASE, model=model, gateway=gateway_flag
    )
    return provider, fake


def _flag_off_body(model: str, effort: str | None) -> dict[str, Any]:
    provider = make_provider(spec_name="custom", api_base=GATEWAY_BASE, model=model, gateway=False)
    kwargs = _kwargs(provider, model, effort)
    kwargs.pop("extra_headers", None)
    return kwargs


def _with_thinking(model_id: str, supported: bool) -> dict[str, Any]:
    body = copy.deepcopy(FIXTURES["models.all_online"]["response"])
    for entry in body["data"]:
        if entry["id"] == model_id:
            entry["thinking"]["supported"] = supported
    return body


ALL_ONLINE = FIXTURES["models.all_online"]["response"]


@pytest.mark.parametrize("model", ["GLM-5.3-Flash", "glm-5.3-flash", "inkling-2-mini", "code"])
@pytest.mark.parametrize(
    ("effort", "thinking"), [("high", True), ("none", False), ("minimal", False)]
)
async def test_listed_id_that_can_think_gets_the_flag(
    model: str, effort: str, thinking: bool
) -> None:
    provider, _ = await _provider_with_list(model, ALL_ONLINE)
    kwargs = _kwargs(provider, model, effort)
    assert kwargs["extra_body"] == {"chat_template_kwargs": {"enable_thinking": thinking}}
    assert "reasoning_effort" not in kwargs


@pytest.mark.parametrize("model", ["GLM-5.3-Flash", "code"])
async def test_listed_id_without_an_effort_sends_nothing(model: str) -> None:
    provider, _ = await _provider_with_list(model, ALL_ONLINE)
    kwargs = _kwargs(provider, model, None)
    assert "extra_body" not in kwargs and "reasoning_effort" not in kwargs


@pytest.mark.parametrize("model", ["fast", "GLM-5.3-Flash"])
@pytest.mark.parametrize("effort", ["high", "none"])
async def test_listed_id_that_cannot_think_gets_no_flag(model: str, effort: str) -> None:
    provider, _ = await _provider_with_list(model, _with_thinking(model, False))
    kwargs = _kwargs(provider, model, effort)
    assert "extra_body" not in kwargs
    assert "reasoning_effort" not in kwargs


@pytest.mark.parametrize(
    ("model", "flag"),
    [("vision", True), ("code", True), ("fast", True), ("auto", False), ("glm-4.9", False)],
)
async def test_id_missing_from_the_list_uses_the_built_in_names(model: str, flag: bool) -> None:
    body = {"object": "list", "data": [ALL_ONLINE["data"][3]]}  # GLM only
    provider, _ = await _provider_with_list(model, body)
    kwargs = _kwargs(provider, model, "high")
    if flag:
        assert kwargs["extra_body"] == {"chat_template_kwargs": {"enable_thinking": True}}
        assert "reasoning_effort" not in kwargs
    else:
        kwargs.pop("extra_headers", None)
        assert kwargs == _flag_off_body(model, "high")


@pytest.mark.parametrize(
    ("model", "flag"),
    [("vision", True), ("code", True), ("fast", True), ("auto", False), ("GLM-5.3-Flash", False)],
)
async def test_no_list_uses_the_built_in_names(model: str, flag: bool) -> None:
    provider, fake = await _provider_with_list(model, None)
    kwargs = _kwargs(provider, model, "high")
    if flag:
        assert kwargs["extra_body"] == {"chat_template_kwargs": {"enable_thinking": True}}
        assert "reasoning_effort" not in kwargs
    else:
        kwargs.pop("extra_headers", None)
        assert kwargs == _flag_off_body(model, "high")
    assert fake.requests == []


async def test_building_a_request_never_asks_for_the_list() -> None:
    provider, fake = await _provider_with_list("code", None)
    provider.gateway_models._transport = fake.transport()
    for model in ("code", "fast", "vision", "auto", "GLM-5.3-Flash"):
        for effort in (None, "none", "high"):
            _kwargs(provider, model, effort)
    await asyncio.sleep(0)
    assert fake.requests == []


async def test_turn_sends_one_request_with_a_list_cached() -> None:
    """A full call with a cached list still puts exactly one request on the wire."""
    await _provider_with_list("code", ALL_ONLINE)
    scenario = next(s for s in SCENARIOS if s.name == "code-on-session-stream")
    captured = await run_scenario(scenario, gateway=True)
    body = json.loads(captured.body)
    assert body["chat_template_kwargs"] == {"enable_thinking": True}


@pytest.mark.parametrize("supported", [True, False])
@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
async def test_flag_off_is_byte_identical_with_a_list_cached(
    scenario: Any, supported: bool
) -> None:
    """A list cached for the same gateway and key never changes a flag-off body."""
    body = copy.deepcopy(ALL_ONLINE)
    for entry in body["data"]:
        entry["thinking"]["supported"] = supported
    if scenario.model not in {entry["id"] for entry in body["data"]}:
        body["data"].append({**copy.deepcopy(body["data"][3]), "id": scenario.model})
    await _provider_with_list(scenario.model, body, gateway_flag=False)

    captured = await run_scenario(scenario, gateway=False)

    assert captured.stable() == GOLDEN[scenario.name]


# ---------------------------------------------------------------------------
# Error bodies from the fixture
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        (
            "errors.model_unavailable_paused",
            ModelUnavailable(
                model="qwen4-35b-a3b",
                status="paused",
                status_reason="Paused for training",
                status_until="2026-12-17T03:00:00Z",
            ),
        ),
        (
            "errors.model_unavailable_down",
            ModelUnavailable(
                model="code",
                status="down",
                status_reason="Not responding right now",
                status_until=None,
            ),
        ),
    ],
)
def test_model_unavailable_parser_reads_the_fixture(key: str, expected: ModelUnavailable) -> None:
    body = FIXTURES[key]["response"]
    assert FIXTURES[key]["status"] == 503
    assert parse_model_unavailable(body) == expected
    assert parse_model_unavailable(body["error"]) == expected
    assert parse_prompt_too_long(body) is None


def test_prompt_too_long_parser_reads_the_fixture() -> None:
    fixture = FIXTURES["errors.prompt_too_long"]
    assert fixture["status"] == 413
    expected = PromptTooLong(model="qwen4-35b-a3b", max_prompt_tokens=16384, prompt_tokens=18210)
    assert parse_prompt_too_long(fixture["response"]) == expected
    assert parse_prompt_too_long(fixture["response"]["error"]) == expected
    assert parse_model_unavailable(fixture["response"]) is None


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (None, None),
        ("prompt_too_long", None),
        ({"error": "prompt_too_long"}, None),
        ({"error": {"code": "model_unavailable"}}, None),
        ({"error": {"code": "prompt_too_long"}}, PromptTooLong()),
        ({"error": {"code": " PROMPT_TOO_LONG "}}, PromptTooLong()),
        (
            {
                "error": {
                    "code": "prompt_too_long",
                    "model": 5,
                    "max_prompt_tokens": "16384",
                    "prompt_tokens": True,
                }
            },
            PromptTooLong(),
        ),
        (
            {"error": {"code": "prompt_too_long", "max_prompt_tokens": 0, "prompt_tokens": -3}},
            PromptTooLong(),
        ),
        (
            {"code": "prompt_too_long", "model": "m", "max_prompt_tokens": 10, "prompt_tokens": 12},
            PromptTooLong(model="m", max_prompt_tokens=10, prompt_tokens=12),
        ),
    ],
)
def test_prompt_too_long_parsing_is_tolerant(payload: Any, expected: PromptTooLong | None) -> None:
    assert parse_prompt_too_long(payload) == expected
