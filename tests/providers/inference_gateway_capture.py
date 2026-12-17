"""Capture the exact HTTP request an OpenAI-compatible provider sends.

The capture hooks ``httpx.AsyncHTTPTransport.handle_async_request``, the
lowest layer both the SDK's default client and the provider's local client
go through, so what is recorded is what would go on the wire: method, URL,
every header and the body bytes. No network is used; each request gets a
canned response.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

import httpx

try:  # newer OpenAI SDKs ship their own fork of httpx
    import httpx2 as _httpx2  # pyright: ignore[reportMissingImports]
except ImportError:  # pragma: no cover - depends on the installed SDK
    _httpx2 = None
from nanobot.providers.base import ProviderCallContext
from nanobot.providers.openai_compat_provider import OpenAICompatProvider
from nanobot.providers.registry import find_by_name

GOLDEN_PATH_NAME = "inference_gateway_requests.golden.json"

# Headers that describe the test machine (OS, arch, Python and SDK versions).
# They are compared between gate off and gate on in one process, but are not
# stored in the committed golden file.
ENVIRONMENT_HEADER_PREFIXES = ("x-stainless-",)
ENVIRONMENT_HEADERS = frozenset({"user-agent"})

FIXED_AFFINITY = uuid.UUID("00000000-0000-4000-8000-000000000001")

_NON_STREAM_BODY = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 1,
    "model": "served-model",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "ok"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


def _sse_body() -> bytes:
    chunks = [
        {
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "served-model",
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}}],
        },
        {
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "served-model",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        },
    ]
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode()


@dataclass
class Captured:
    method: str
    url: str
    headers: list[tuple[str, str]]
    body: bytes

    def header_map(self) -> dict[str, str]:
        return {name: value for name, value in self.headers}

    def stable(self) -> dict[str, Any]:
        """The parts that do not depend on the test machine."""
        return {
            "method": self.method,
            "url": self.url,
            "headers": [
                [name, value]
                for name, value in self.headers
                if name not in ENVIRONMENT_HEADERS
                and not name.startswith(ENVIRONMENT_HEADER_PREFIXES)
            ],
            "body": self.body.decode("utf-8"),
        }


@dataclass
class ResponsePlan:
    status: int = 200
    headers: dict[str, str] = field(default_factory=dict)
    json_body: Any = None


#: Builds a custom answer for one request: given the URL and the decoded JSON
#: body, return ``(content_type, content)``, or ``None`` for the default answer.
Responder = Callable[[str, dict[str, Any]], "tuple[str, bytes] | None"]


@contextmanager
def capture_requests(
    plan: ResponsePlan | None = None,
    *,
    respond: Responder | None = None,
) -> Iterator[list[Captured]]:
    """Record every request and answer it from ``plan`` (default: a 200).

    ``respond`` lets a caller answer wire formats other than Chat Completions
    (for example a Responses API event stream).
    """
    captured: list[Captured] = []
    answer = plan or ResponsePlan()

    async def handle(self: Any, request: Any) -> Any:
        http = _httpx2 if _httpx2 is not None and isinstance(request, _httpx2.Request) else httpx
        body = await request.aread()
        captured.append(
            Captured(
                method=request.method,
                url=str(request.url),
                headers=[
                    (name.decode("latin-1").lower(), value.decode("latin-1"))
                    for name, value in request.headers.raw
                ],
                body=body,
            )
        )
        if respond is not None:
            custom = respond(str(request.url), json.loads(body or b"{}"))
            if custom is not None:
                content_type, content = custom
                return http.Response(
                    200,
                    headers={"content-type": content_type, **answer.headers},
                    content=content,
                    request=request,
                )
        if answer.status != 200:
            return http.Response(
                answer.status,
                headers={"content-type": "application/json", **answer.headers},
                content=json.dumps(answer.json_body).encode(),
                request=request,
            )
        payload = json.loads(body or b"{}")
        if payload.get("stream"):
            return http.Response(
                200,
                headers={"content-type": "text/event-stream", **answer.headers},
                content=_sse_body(),
                request=request,
            )
        return http.Response(
            200,
            headers={"content-type": "application/json", **answer.headers},
            content=json.dumps(answer.json_body or _NON_STREAM_BODY).encode(),
            request=request,
        )

    # Patch every transport class so no request can reach a real network.
    with ExitStack() as stack:
        stack.enter_context(
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request", handle)
        )
        if _httpx2 is not None:
            stack.enter_context(
                patch.object(_httpx2.AsyncHTTPTransport, "handle_async_request", handle)
            )
        yield captured


def make_provider(
    *,
    spec_name: str,
    api_base: str | None,
    model: str,
    gateway: bool | None,
) -> OpenAICompatProvider:
    """Build a provider with a fixed instance affinity id.

    ``gateway=None`` builds it exactly the way callers did before the gate
    existed (no keyword at all), which is what the golden file records.
    """
    kwargs: dict[str, Any] = {
        "api_key": "test-key",
        "api_base": api_base,
        "default_model": model,
        "spec": find_by_name(spec_name),
    }
    if gateway is not None:
        kwargs["inference_gateway"] = gateway
    with patch.object(uuid, "uuid4", return_value=FIXED_AFFINITY):
        return OpenAICompatProvider(**kwargs)


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "lookup",
            "description": "Look up a value",
            "parameters": {"type": "object", "properties": {}},
        },
    }
]

MESSAGES = [
    {"role": "system", "content": "You are helpful."},
    {"role": "user", "content": "hello"},
    {"role": "assistant", "content": "hi", "reasoning_content": "greet"},
    {"role": "user", "content": "what is 2+2?"},
]

SESSION_ID = "websocket:chat-123"


@dataclass(frozen=True)
class Scenario:
    name: str
    spec_name: str
    api_base: str | None
    model: str
    reasoning_effort: str | None
    session: bool
    stream: bool
    tools: bool = False


# Local Qwen deployment: the custom provider at a loopback endpoint with a
# Qwen id. This is the current default for Ziggy tenants.
LOCAL_BASE = "http://localhost/v1"
GATEWAY_BASE = "http://gateway.invalid/v1"

SCENARIOS: tuple[Scenario, ...] = (
    Scenario("qwen-local-unset-nosession", "custom", LOCAL_BASE, "qwen3.6-35b", None, False, False),
    Scenario("qwen-local-unset-session", "custom", LOCAL_BASE, "qwen3.6-35b", None, True, False),
    Scenario("qwen-local-off-session", "custom", LOCAL_BASE, "qwen3.6-35b", "none", True, False),
    Scenario("qwen-local-on-session-stream", "custom", LOCAL_BASE, "qwen3.6-35b", "high", True, True, True),
    Scenario("qwen-local-max-nosession-stream", "custom", LOCAL_BASE, "qwen3.6-35b", "max", False, True),
    Scenario("auto-unset-nosession", "custom", GATEWAY_BASE, "auto", None, False, False),
    Scenario("auto-unset-session-stream", "custom", GATEWAY_BASE, "auto", None, True, True),
    Scenario("fast-off-session", "custom", GATEWAY_BASE, "fast", "none", True, False),
    Scenario("code-on-session-stream", "custom", GATEWAY_BASE, "code", "high", True, True, True),
    Scenario("code-on-nosession", "custom", GATEWAY_BASE, "code", "high", False, False),
    Scenario("openai-control-session", "openai", None, "gpt-4o", None, True, False),
    # A Qwen id at a non-loopback URL never got the local profile; the flag
    # must not add it.
    Scenario("qwen-remote-unset-session", "custom", GATEWAY_BASE, "qwen3.6-35b", None, True, False),
    Scenario("qwen-remote-off-nosession", "custom", GATEWAY_BASE, "qwen3.6-35b", "none", False, False),
    Scenario("qwen-remote-on-session-stream", "custom", GATEWAY_BASE, "qwen3.6-35b", "high", True, True, True),
    # A concrete backend id behind the gateway: not a virtual name.
    Scenario("glm-remote-on-session", "custom", GATEWAY_BASE, "glm-5.3-flash", "high", True, False),
    Scenario("glm-local-off-nosession-stream", "custom", LOCAL_BASE, "glm-5.3-flash", "none", False, True),
)


async def run_scenario(scenario: Scenario, *, gateway: bool | None) -> Captured:
    provider = make_provider(
        spec_name=scenario.spec_name,
        api_base=scenario.api_base,
        model=scenario.model,
        gateway=gateway,
    )
    context = (
        ProviderCallContext(session_id=SESSION_ID) if scenario.session else None
    )
    call_kwargs: dict[str, Any] = {
        "messages": [dict(message) for message in MESSAGES],
        "tools": TOOLS if scenario.tools else None,
        "model": scenario.model,
        "max_tokens": 512,
        "temperature": 0.3,
        "reasoning_effort": scenario.reasoning_effort,
        "provider_context": context,
    }
    with capture_requests() as captured:
        if scenario.stream:
            response = await provider.chat_stream(**call_kwargs)
        else:
            response = await provider.chat(**call_kwargs)
    assert response.finish_reason != "error", response.content
    assert len(captured) == 1, captured
    return captured[0]
