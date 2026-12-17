"""Shared fakes for the per-chat model tests (MIT-2378).

``loaded_models_client`` returns a gateway model-list client already holding
one ``models.*`` answer of the gateway's own fixture file, so a turn reads it
from cache exactly as in production. ``GatewayProvider`` is a provider that
the runtime recognises as an inference gateway (it exposes that client as
``gateway_models``) and records every request. All names are made up.
"""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from nanobot.providers.base import GenerationSettings, LLMProvider, LLMResponse
from nanobot.providers.gateway_models import GatewayModelsClient

GATEWAY_FIXTURES: dict[str, Any] = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "gateway" / "models_fixtures.json").read_text(
        encoding="utf-8"
    )
)["fixtures"]
WALL = datetime(2030, 1, 1, tzinfo=timezone.utc)


def models_client(handle: Callable[[httpx.Request], httpx.Response]) -> GatewayModelsClient:
    return GatewayModelsClient(
        "http://gateway.example.test/v1",
        "cap-test",
        transport=httpx.MockTransport(handle),
        clock=lambda: 1000.0,
        wall_clock=lambda: WALL,
    )


async def loaded_models_client(
    key: str = "models.all_online",
    *,
    edit: Callable[[dict[str, Any]], None] | None = None,
) -> GatewayModelsClient:
    """A client whose cache holds the gateway fixture ``key`` (optionally edited)."""
    body = copy.deepcopy(GATEWAY_FIXTURES[key]["response"])
    if edit is not None:
        edit(body)

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps(body).encode())

    client = models_client(handle)
    result = await client.get()
    assert result.source == "live"
    return client


def unavailable_models_client() -> GatewayModelsClient:
    """A gateway client that never fetched a list."""

    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    return models_client(handle)


class GatewayProvider(LLMProvider):
    """Records each request; answers from ``script`` (default: a plain reply)."""

    def __init__(
        self,
        models: GatewayModelsClient | None,
        *,
        script: list[LLMResponse] | None = None,
        delay: float = 0.0,
    ) -> None:
        super().__init__(provider_name="gateway-test")
        self.gateway_models = models
        self.generation = GenerationSettings(max_tokens=1024, temperature=0.2)
        self.calls: list[dict[str, Any]] = []
        self.script = list(script or [])
        self.delay = delay

    async def chat(self, messages, tools=None, model=None, **kwargs: Any) -> LLMResponse:
        self.calls.append(
            {"model": model, "messages": copy.deepcopy(messages), "tools": tools, **kwargs}
        )
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.script:
            return self.script.pop(0)
        return LLMResponse(content=f"reply from {model}", finish_reason="stop")

    def get_default_model(self) -> str:
        return "configured-model"
