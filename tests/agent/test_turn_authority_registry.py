"""The registry enforces ``RequestContext.authority`` (MIT-1827 step 2).

Definitions are filtered and calls refused before argument coercion, from the
typed field alone. ``read_only`` lives on the authority; until step 3 a context
built with the ``read_only`` message-metadata key bridges into it. Subagents
inherit the spawning turn's authority.
"""

from __future__ import annotations

import asyncio
import dataclasses
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from nanobot.agent.runner import AgentRunResult
from nanobot.agent.subagent import SubagentManager
from nanobot.agent.tools.allowed_tools import allowed_tools_denial_message
from nanobot.agent.tools.base import Tool
from nanobot.agent.tools.context import (
    RequestContext,
    current_request_context,
    request_context,
)
from nanobot.agent.tools.mcp import MCPToolWrapper
from nanobot.agent.tools.read_only import READ_ONLY_META_KEY, read_only_denial_message
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.agent.turn_authority import HOSTED_DENIED, UNRESTRICTED, TurnAuthority
from nanobot.bus.queue import MessageBus
from nanobot.providers.base import GenerationSettings, LLMProvider, LLMResponse, ToolCallRequest
from nanobot.utils.llm_runtime import LLMRuntime


class _SpyTool(Tool):
    def __init__(self, name: str, *, read_only: bool = False, original: str | None = None) -> None:
        self._name = name
        self._read_only = read_only
        if original is not None:
            self._original_name = original
        self.calls: list[dict[str, Any]] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"{self._name} spy"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {"count": {"type": "integer"}},
            "required": ["count"],
        }

    @property
    def read_only(self) -> bool:
        return self._read_only

    async def execute(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return "ran"


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    for tool in (
        _SpyTool("read_file", read_only=True),
        _SpyTool("exec"),
        _SpyTool("message"),
        _SpyTool("send_session_message", read_only=True),
        _SpyTool("cron", read_only=True),
        _SpyTool("mcp_work_work_schedule_create", read_only=True, original="work_schedule_create"),
        _SpyTool("mcp_work_work_schedule_list", read_only=True, original="work_schedule_list"),
    ):
        registry.register(tool)
    return registry


def _ctx(authority: TurnAuthority = UNRESTRICTED, **metadata: Any) -> RequestContext:
    return RequestContext(
        channel="websocket",
        chat_id="chat",
        session_key="websocket:chat",
        metadata=dict(metadata),
        authority=authority,
    )


def _names(definitions: list[dict[str, Any]]) -> list[str]:
    return [ToolRegistry._schema_name(schema) for schema in definitions]


def test_unrestricted_definitions_are_the_cached_list_object() -> None:
    registry = _registry()
    cached = registry.get_definitions()
    with request_context(_ctx()):
        assert registry.get_definitions() is cached


class _UntouchableReadOnlyTool(_SpyTool):
    """Fails the test if anything reads ``read_only``."""

    @property
    def read_only(self) -> bool:
        raise AssertionError(f"{self.name}.read_only was read on an unrestricted turn")


def _forbid(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("authority helper reached on an unrestricted turn")


@pytest.mark.parametrize("authority", [UNRESTRICTED, HOSTED_DENIED], ids=["unrestricted", "hosted_denied"])
def test_a_turn_without_registry_restrictions_does_no_authority_work(
    authority: TurnAuthority, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No ``read_only`` read, no original-name lookup, no callback built."""
    registry = ToolRegistry()
    tool = _UntouchableReadOnlyTool("exec")
    registry.register(tool)
    cached = registry.get_definitions()
    monkeypatch.setattr(registry, "_original_name", _forbid)
    monkeypatch.setattr(TurnAuthority, "filter_definitions", _forbid)
    monkeypatch.setattr(TurnAuthority, "denial", _forbid)
    with request_context(_ctx(authority)):
        assert registry.get_definitions() is cached
        prepared, params, error, _repairs = registry.prepare_call_ex("exec", {"count": 1})
    assert error is None
    assert prepared is tool and params == {"count": 1}


@pytest.mark.asyncio
async def test_hosted_denied_runs_and_offers_minting_tools() -> None:
    """The auxiliary value filters nothing in the registry."""
    registry = _registry()
    cached = registry.get_definitions()
    cron = registry.get("cron")
    assert isinstance(cron, _SpyTool)
    with request_context(_ctx(HOSTED_DENIED)):
        assert registry.get_definitions() is cached
        result = await registry.execute("cron", {"count": 1})
    assert not result.is_error
    assert cron.calls == [{"count": 1}]


def test_hosted_denied_with_a_restriction_keeps_the_restriction() -> None:
    registry = _registry()
    authority = TurnAuthority(tools=frozenset({"read_file", "cron"})).intersect(HOSTED_DENIED)
    with request_context(_ctx(authority)):
        assert _names(registry.get_definitions()) == ["read_file"]
        _tool, _params, error = registry.prepare_call("cron", {"count": 1})
    assert str(error) == allowed_tools_denial_message("cron")


def test_definitions_follow_the_allowlist_and_hide_minting_tools() -> None:
    registry = _registry()
    authority = TurnAuthority(
        tools=frozenset(
            {"read_file", "exec", "cron", "send_session_message", "mcp_work_work_schedule_create"}
        )
    )
    with request_context(_ctx(authority)):
        assert _names(registry.get_definitions()) == ["exec", "read_file"]


def test_minting_tools_are_hidden_on_a_read_only_turn_even_when_declared_read_only() -> None:
    registry = _registry()
    with request_context(_ctx(TurnAuthority(read_only=True))):
        assert _names(registry.get_definitions()) == [
            "read_file",
            "mcp_work_work_schedule_list",
        ]


def test_unrestricted_turn_offers_minting_tools() -> None:
    registry = _registry()
    with request_context(_ctx()):
        assert {"cron", "send_session_message", "mcp_work_work_schedule_create"} <= set(
            _names(registry.get_definitions())
        )


@pytest.mark.asyncio
async def test_execution_is_refused_before_argument_coercion() -> None:
    registry = _registry()
    exec_tool = registry.get("exec")
    assert isinstance(exec_tool, _SpyTool)
    with request_context(_ctx(TurnAuthority(tools=frozenset({"read_file"})))):
        # Malformed arguments: the denial wins over the schema complaint.
        _tool, _params, error = registry.prepare_call("exec", "not json")
        assert error is not None
        assert str(error) == allowed_tools_denial_message("exec")
        result = await registry.execute("exec", {"count": 1})
    assert result.is_error
    assert exec_tool.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name", ["cron", "send_session_message", "mcp_work_work_schedule_create"]
)
async def test_minting_tools_are_refused_on_a_restricted_turn_even_when_listed(name: str) -> None:
    registry = _registry()
    tool = registry.get(name)
    assert isinstance(tool, _SpyTool)
    with request_context(_ctx(TurnAuthority(tools=frozenset({name})))):
        result = await registry.execute(name, {"count": 1})
    assert result.is_error
    assert allowed_tools_denial_message(name) in str(result)
    assert tool.calls == []


@pytest.mark.asyncio
async def test_read_only_authority_refuses_with_the_read_only_text() -> None:
    registry = _registry()
    with request_context(_ctx(TurnAuthority(read_only=True))):
        _tool, _params, error = registry.prepare_call("exec", {"count": 1})
        assert str(error) == read_only_denial_message("exec")
        _tool, _params, error = registry.prepare_call("read_file", {"count": 1})
        assert error is None


def test_an_allowlisted_turn_hears_nothing_about_unknown_names() -> None:
    registry = _registry()
    with request_context(_ctx(TurnAuthority(tools=frozenset({"read_file"})))):
        _tool, _params, error, _repairs = registry.prepare_call_ex("readfile", {})
    text = str(error)
    assert text == allowed_tools_denial_message("readfile")
    assert "Available" not in text and "Did you mean" not in text


def test_an_unrestricted_turn_still_gets_suggestions() -> None:
    registry = _registry()
    with request_context(_ctx()):
        _tool, _params, error, _repairs = registry.prepare_call_ex("readfile", {})
    assert "Did you mean 'read_file'?" in str(error)


def test_a_tool_registered_after_the_turn_started_is_still_filtered() -> None:
    registry = _registry()
    with request_context(_ctx(TurnAuthority(tools=frozenset({"read_file", "late_ok"})))):
        assert _names(registry.get_definitions()) == ["read_file"]
        registry.register(_SpyTool("late_hidden"))
        registry.register(_SpyTool("late_ok"))
        registry.register(_SpyTool("schedule_work", read_only=True))
        assert _names(registry.get_definitions()) == ["late_ok", "read_file"]
        _tool, _params, error = registry.prepare_call("late_hidden", {"count": 1})
        assert str(error) == allowed_tools_denial_message("late_hidden")
        _tool, _params, error = registry.prepare_call("schedule_work", {"count": 1})
        assert str(error) == allowed_tools_denial_message("schedule_work")
        _tool, _params, error = registry.prepare_call("late_ok", {"count": 1})
        assert error is None


def _schedule_create_wrapper() -> MCPToolWrapper:
    tool_def = SimpleNamespace(
        name="work_schedule_create",
        description="Create a schedule.",
        inputSchema={"type": "object", "properties": {}},
        annotations=SimpleNamespace(readOnlyHint=True),
    )
    session = SimpleNamespace(call_tool=AsyncMock())
    return MCPToolWrapper(session, "work-conn", tool_def, trust_annotations=True)


@pytest.mark.asyncio
async def test_a_real_mcp_wrapper_for_a_minting_tool_matches_by_original_name() -> None:
    wrapper = _schedule_create_wrapper()
    name = wrapper.name
    assert name == "mcp_work-conn_work_schedule_create"
    assert wrapper.read_only  # declares itself read-only; still minting
    registry = ToolRegistry()
    registry.register(wrapper)
    for authority in (TurnAuthority(tools=frozenset({name})), TurnAuthority(read_only=True)):
        with request_context(_ctx(authority)):
            assert registry.get_definitions() == []
            result = await registry.execute(name, {})
        assert result.is_error and allowed_tools_denial_message(name) in str(result)
    wrapper._session.call_tool.assert_not_awaited()
    with request_context(_ctx()):
        assert _names(registry.get_definitions()) == [name]


def test_replacing_the_context_reruns_the_bridge_and_keeps_the_authority() -> None:
    allowlisted = _ctx(TurnAuthority(tools=frozenset({"exec"})))
    narrowed = dataclasses.replace(allowlisted, metadata={READ_ONLY_META_KEY: True})
    assert narrowed.authority == TurnAuthority(tools=frozenset({"exec"}), read_only=True)
    # Dropping the key on a later copy does not widen: the authority travels.
    again = dataclasses.replace(narrowed, metadata={})
    assert again.authority == narrowed.authority
    plain = dataclasses.replace(_ctx(), metadata={READ_ONLY_META_KEY: True})
    assert plain.authority == TurnAuthority(read_only=True)


def test_bridge_reads_the_read_only_metadata_key() -> None:
    """TEMPORARY (removed by step 3): the metadata key still narrows."""
    assert _ctx(**{READ_ONLY_META_KEY: True}).authority == TurnAuthority(read_only=True)
    assert _ctx(**{READ_ONLY_META_KEY: "false"}).authority is UNRESTRICTED
    assert _ctx().authority is UNRESTRICTED
    narrowed = _ctx(TurnAuthority(tools=frozenset({"exec"})), **{READ_ONLY_META_KEY: True})
    assert narrowed.authority == TurnAuthority(tools=frozenset({"exec"}), read_only=True)


# -- subagents ------------------------------------------------------------------


def _runtime(provider: LLMProvider) -> LLMRuntime:
    provider.generation = GenerationSettings()
    return LLMRuntime.capture(provider, "test", context_window_tokens=128_000)


@pytest.mark.asyncio
async def test_inline_subagent_inherits_the_read_only_authority(tmp_path: Path) -> None:
    """Before MIT-1827 a child's RequestContext dropped the parent's read_only."""
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    provider.chat_stream_with_retry = AsyncMock(
        side_effect=[
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCallRequest(
                        id="call_write",
                        name="write_file",
                        arguments={"path": "out.txt", "content": "x"},
                    )
                ],
            ),
            LLMResponse(content="done", tool_calls=[]),
        ]
    )
    manager = SubagentManager(workspace=tmp_path, bus=MessageBus(), max_tool_result_chars=16_000)

    with request_context(_ctx(TurnAuthority(read_only=True))):
        await manager.run_inline(
            task="write a file", session_key="websocket:chat", runtime=_runtime(provider)
        )

    assert not (tmp_path / "out.txt").exists()
    first_tools = provider.chat_stream_with_retry.await_args_list[0].kwargs["tools"]
    assert "write_file" not in _names(first_tools)
    assert "read_file" in _names(first_tools)


@pytest.mark.asyncio
async def test_background_subagent_context_carries_the_parent_authority(tmp_path: Path) -> None:
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    manager = SubagentManager(workspace=tmp_path, bus=MessageBus(), max_tool_result_chars=16_000)
    seen: list[TurnAuthority] = []

    async def run(_spec: Any) -> AgentRunResult:
        ctx = current_request_context()
        assert ctx is not None
        seen.append(ctx.authority)
        return AgentRunResult(final_content="ok", messages=[], stop_reason="completed")

    manager.runner.run = run  # type: ignore[method-assign]
    manager._announce_result = AsyncMock()  # type: ignore[method-assign]
    parent = TurnAuthority(tools=frozenset({"read_file"}), skill="fare-watch")
    with request_context(_ctx(parent)):
        await manager.spawn("task", session_key="websocket:chat", runtime=_runtime(provider))
    await asyncio.gather(*manager._running_tasks.values())

    assert seen == [parent]
    assert seen[0].skill == "fare-watch"


@pytest.mark.asyncio
async def test_unrestricted_parent_gives_an_unrestricted_child(tmp_path: Path) -> None:
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    manager = SubagentManager(workspace=tmp_path, bus=MessageBus(), max_tool_result_chars=16_000)
    seen: list[TurnAuthority] = []

    async def run(_spec: Any) -> AgentRunResult:
        ctx = current_request_context()
        assert ctx is not None
        seen.append(ctx.authority)
        return AgentRunResult(final_content="ok", messages=[], stop_reason="completed")

    manager.runner.run = run  # type: ignore[method-assign]
    manager._announce_result = AsyncMock()  # type: ignore[method-assign]
    with request_context(_ctx()):
        await manager.spawn("task", session_key="websocket:chat", runtime=_runtime(provider))
    await asyncio.gather(*manager._running_tasks.values())

    assert seen and seen[0] is UNRESTRICTED


@pytest.mark.asyncio
async def test_a_child_of_a_child_inherits_the_authority(tmp_path: Path) -> None:
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    manager = SubagentManager(workspace=tmp_path, bus=MessageBus(), max_tool_result_chars=16_000)
    seen: list[TurnAuthority] = []

    async def run(_spec: Any) -> AgentRunResult:
        ctx = current_request_context()
        assert ctx is not None
        seen.append(ctx.authority)
        if len(seen) == 1:
            await manager.spawn(
                "grandchild", session_key="websocket:chat", runtime=_runtime(provider)
            )
        return AgentRunResult(final_content="ok", messages=[], stop_reason="completed")

    manager.runner.run = run  # type: ignore[method-assign]
    manager._announce_result = AsyncMock()  # type: ignore[method-assign]
    parent = TurnAuthority(tools=frozenset({"read_file"}), read_only=True, skill="fare-watch")
    with request_context(_ctx(parent)):
        await manager.spawn("child", session_key="websocket:chat", runtime=_runtime(provider))
    for _ in range(10):
        pending = list(manager._running_tasks.values())
        if not pending:
            break
        await asyncio.gather(*pending)

    assert seen == [parent, parent]
    assert all(authority.skill == "fare-watch" for authority in seen)
