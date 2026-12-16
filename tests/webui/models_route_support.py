"""Shared fakes for the ``/api/webui/models`` tests: gateway, clock, fixtures."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

from nanobot.providers.gateway_models import GatewayModelsClient

GATEWAY_FIXTURE_PATH = Path(__file__).parents[1] / "fixtures" / "gateway" / "models_fixtures.json"
GATEWAY_FIXTURES: dict[str, Any] = json.loads(GATEWAY_FIXTURE_PATH.read_text(encoding="utf-8"))[
    "fixtures"
]
MODEL_FIXTURE_KEYS = sorted(key for key in GATEWAY_FIXTURES if key.startswith("models."))

GATEWAY_BASE = "http://gateway.example.test/v1"
GATEWAY_TOKEN = "cap-secret-token-0123456789"
# 2030-01-01T00:00:00Z: an arbitrary fixed wall-clock start.
WALL_START = datetime(2030, 1, 1, tzinfo=timezone.utc)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.wall = WALL_START

    def advance(self, seconds: float) -> None:
        self.now += seconds
        self.wall += timedelta(seconds=seconds)


class FakeGateway:
    """Answers ``GET /models`` from one gateway fixture, honouring If-None-Match."""

    def __init__(self, key: str = "models.all_online") -> None:
        self.key = key
        self.requests: list[httpx.Request] = []
        self.fail: Callable[[httpx.Request], httpx.Response] | None = None

    @property
    def etag(self) -> str:
        return GATEWAY_FIXTURES[self.key]["headers"]["ETag"]

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail is not None:
            return self.fail(request)
        if request.headers.get("If-None-Match") == self.etag:
            return httpx.Response(304, headers={"ETag": self.etag})
        fixture = GATEWAY_FIXTURES[self.key]
        return httpx.Response(
            fixture["status"],
            content=json.dumps(fixture["response"]).encode(),
            headers=fixture["headers"],
        )

    def client(self, clock: Clock) -> GatewayModelsClient:
        return GatewayModelsClient(
            GATEWAY_BASE,
            GATEWAY_TOKEN,
            transport=httpx.MockTransport(self.handle),
            clock=lambda: clock.now,
            wall_clock=lambda: clock.wall,
        )


def connect_error(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)
