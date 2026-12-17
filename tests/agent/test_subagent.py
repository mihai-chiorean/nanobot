"""Tests for SubagentManager."""

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from nanobot.agent.runner import AgentRunResult
from nanobot.agent.subagent import SubagentManager, SubagentStatus
from nanobot.agent.tools.filesystem import FileToolsConfig
from nanobot.bus.queue import MessageBus
from nanobot.config.schema import ToolsConfig
from nanobot.llm_usage.context import llm_usage_source
from nanobot.providers.base import GenerationSettings, LLMProvider, LLMResponse, ToolCallRequest
from nanobot.security.workspace_access import build_workspace_scope
from nanobot.utils.llm_runtime import LLMRuntime


def _runtime(provider: LLMProvider) -> LLMRuntime:
    provider.generation = GenerationSettings()
    return LLMRuntime.capture(provider, "test", context_window_tokens=128_000)


@pytest.mark.asyncio
async def test_subagent_uses_tool_loader():
    """Verify subagent registers tools via ToolLoader, not hard-coded imports."""
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    sm = SubagentManager(
        workspace=Path("/tmp"),
        bus=MessageBus(),
        max_tool_result_chars=16_000,
    )
    tools = sm._build_tools()
    assert tools.has("read_file")
    assert tools.has("write_file")
    assert not tools.has("message")
    assert not tools.has("spawn")


@pytest.mark.asyncio
async def test_subagent_build_tools_isolates_file_read_state(tmp_path):
    """Each spawned subagent needs a fresh file-state cache."""
    (tmp_path / "note.txt").write_text("hello\n", encoding="utf-8")
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    sm = SubagentManager(
        workspace=tmp_path,
        bus=MessageBus(),
        max_tool_result_chars=16_000,
    )

    first_read = sm._build_tools().get("read_file")
    second_read = sm._build_tools().get("read_file")

    assert first_read is not second_read
    assert (await first_read.execute(path="note.txt")).startswith("1| hello")
    second_result = await second_read.execute(path="note.txt")
    assert second_result.startswith("1| hello")
    assert "File unchanged" not in second_result


def test_subagent_respects_file_tool_toggle(tmp_path):
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    sm = SubagentManager(
        workspace=tmp_path,
        bus=MessageBus(),
        max_tool_result_chars=16_000,
        tools_config=ToolsConfig(file=FileToolsConfig(enable=False)),
    )

    tools = sm._build_tools()

    file_tools = {
        "apply_patch",
        "edit_file",
        "find_files",
        "grep",
        "list_dir",
        "read_file",
        "write_file",
    }
    assert file_tools.isdisjoint(tools.tool_names)


def test_subagent_prompt_keeps_agent_paths_for_selected_project(tmp_path):
    agent_workspace = tmp_path / "agent"
    project = tmp_path / "project"
    global_skill = agent_workspace / "skills" / "global-custom" / "SKILL.md"
    project_skill = project / "skills" / "project-custom" / "SKILL.md"
    global_skill.parent.mkdir(parents=True)
    project_skill.parent.mkdir(parents=True)
    global_skill.write_text("---\ndescription: global skill\n---\nGlobal", encoding="utf-8")
    project_skill.write_text("---\ndescription: project skill\n---\nProject", encoding="utf-8")
    manager = SubagentManager(
        workspace=agent_workspace,
        bus=MessageBus(),
        max_tool_result_chars=16_000,
    )

    prompt = manager._build_subagent_prompt(workspace=project)

    assert "one root and relative SKILL.md paths" in prompt
    assert "Join them when using `read_file`" in prompt
    assert str(project.resolve()) not in prompt
    assert f"Nanobot's agent workspace: {agent_workspace.resolve()}" in prompt
    assert f"History log: {agent_workspace.resolve() / 'memory' / 'history.jsonl'}" in prompt
    assert "global-custom" in prompt
    assert "project-custom" not in prompt


def test_subagent_prompt_uses_relative_paths_in_agent_workspace(tmp_path):
    skill = tmp_path / "skills" / "custom" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\ndescription: custom skill\n---\nCustom", encoding="utf-8")
    manager = SubagentManager(
        workspace=tmp_path,
        bus=MessageBus(),
        max_tool_result_chars=16_000,
    )

    prompt = manager._build_subagent_prompt()

    assert str(tmp_path.resolve()) not in prompt
    assert "History log: memory/history.jsonl" in prompt
    assert "### Workspace skills (`skills`)" in prompt


@pytest.mark.asyncio
async def test_subagent_keeps_project_runtime_scope_with_agent_owned_tools(tmp_path):
    agent_workspace = tmp_path / "agent"
    project = tmp_path / "project"
    agent_workspace.mkdir()
    project.mkdir()
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    manager = SubagentManager(
        workspace=agent_workspace,
        bus=MessageBus(),
        max_tool_result_chars=16_000,
    )
    manager.runner.run = AsyncMock(
        return_value=AgentRunResult(final_content="ok", messages=[], stop_reason="completed")
    )
    manager._announce_result = AsyncMock()
    status = SubagentStatus(
        task_id="t1",
        label="label",
        task_description="task",
        started_at=0.0,
    )

    await manager._run_subagent(
        "t1",
        "task",
        "label",
        {"channel": "websocket", "chat_id": "direct"},
        status,
        _runtime(provider),
        workspace_scope=build_workspace_scope(project, "restricted"),
    )

    spec = manager.runner.run.call_args.args[0]
    assert spec.workspace == project
    assert spec.tools.get("read_file")._workspace == agent_workspace.resolve()


@pytest.mark.asyncio
async def test_subagent_recovers_from_tool_error_in_same_run(tmp_path):
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    provider.chat_stream_with_retry = AsyncMock(side_effect=[
        LLMResponse(
            content="reading",
            tool_calls=[
                ToolCallRequest(
                    id="call_1",
                    name="read_file",
                    arguments={"path": "missing.txt"},
                )
            ],
        ),
        LLMResponse(content="recovered without restarting", tool_calls=[]),
    ])
    sm = SubagentManager(
        workspace=tmp_path,
        bus=MessageBus(),
        max_tool_result_chars=16_000,
    )

    result = await sm.run_inline(
        task="recover after a missing file",
        session_key="test:direct",
        runtime=_runtime(provider),
    )

    assert result == "recovered without restarting"
    assert provider.chat_stream_with_retry.await_count == 2


@pytest.mark.asyncio
async def test_spawned_subagent_inherits_llm_usage_source(tmp_path):
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    sm = SubagentManager(
        workspace=tmp_path,
        bus=MessageBus(),
        max_tool_result_chars=16_000,
    )
    sm.runner.run = AsyncMock(
        return_value=AgentRunResult(final_content="ok", messages=[], stop_reason="completed")
    )
    sm._announce_result = AsyncMock()

    with llm_usage_source("cron"):
        await sm.spawn(
            "automation task",
            session_key="websocket:bound-automation",
            runtime=_runtime(provider),
        )
    tasks = list(sm._running_tasks.values())
    await asyncio.gather(*tasks)

    spec = sm.runner.run.call_args.args[0]
    assert spec.llm_usage_source == "cron"


# --------------------------------------------------------------------------
# Skill allowlists ceiling the child (MIT-1827)
# --------------------------------------------------------------------------


async def _spawn_and_capture_child_metadata(
    sm: SubagentManager,
    provider: LLMProvider,
    *,
    spawn_fn: Any,
) -> dict[str, Any] | None:
    """Run a spawn/inline and capture the RequestContext the child ran under.

    ``_run_admitted_subagent`` binds the child's context only for the duration
    of ``runner.run``; replacing the runner with a stub that snapshots
    ``current_request_context()`` at call time is the same seam the real
    runner's registry gate reads.
    """
    from nanobot.agent.tools.context import current_request_context

    captured: list[dict[str, Any] | None] = []

    async def _capture_run(spec: Any) -> AgentRunResult:
        ctx = current_request_context()
        captured.append(dict(ctx.metadata) if ctx is not None else None)
        return AgentRunResult(final_content="ok", messages=[], stop_reason="completed")

    sm.runner.run = AsyncMock(side_effect=_capture_run)  # type: ignore[method-assign]
    sm._announce_result = AsyncMock()  # type: ignore[method-assign]

    await spawn_fn()

    tasks = list(sm._running_tasks.values())
    await asyncio.gather(*tasks)
    assert captured, "the child never ran"
    return captured[0]


def _child_allowlist(metadata: dict[str, Any] | None) -> Any:
    from nanobot.agent.tools.allowed_tools import allowed_tools_for_turn

    return allowed_tools_for_turn(metadata)


@pytest.mark.asyncio
async def test_a_scoped_turns_background_spawn_cannot_escape_the_allowlist(
    tmp_path: Path,
) -> None:
    """A turn scoped to a skill whose allowed-tools names only ``spawn`` hands
    that same ceiling to the background child: the child's request context is
    bound with the parent's allowlist, so its registry refuses everything else."""
    from nanobot.agent.tools.context import RequestContext, request_context

    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    sm = SubagentManager(
        workspace=tmp_path,
        bus=MessageBus(),
        max_tool_result_chars=16_000,
    )

    with request_context(
        RequestContext(
            channel="websocket",
            chat_id="chat-1",
            session_key="websocket:chat-1",
            metadata={"allowed_tools": ["spawn"]},
        )
    ):
        child_metadata = await _spawn_and_capture_child_metadata(
            sm,
            provider,
            spawn_fn=lambda: sm.spawn(
                "fan out",
                session_key="websocket:chat-1",
                runtime=_runtime(provider),
            ),
        )

    assert _child_allowlist(child_metadata) == frozenset({"spawn"})


@pytest.mark.asyncio
async def test_a_scoped_turns_inline_subagent_cannot_escape_the_allowlist(
    tmp_path: Path,
) -> None:
    """Same ceiling for ``run_inline``: the child bound with the parent's
    allowlist cannot call a tool the parent turn was not offered."""
    from nanobot.agent.tools.context import RequestContext, request_context

    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    sm = SubagentManager(
        workspace=tmp_path,
        bus=MessageBus(),
        max_tool_result_chars=16_000,
    )

    with request_context(
        RequestContext(
            channel="websocket",
            chat_id="chat-1",
            session_key="websocket:chat-1",
            metadata={"allowed_tools": ["spawn"]},
        )
    ):
        child_metadata = await _spawn_and_capture_child_metadata(
            sm,
            provider,
            spawn_fn=lambda: sm.run_inline(
                "do it inline",
                session_key="websocket:chat-1",
                runtime=_runtime(provider),
            ),
        )

    assert _child_allowlist(child_metadata) == frozenset({"spawn"})


@pytest.mark.asyncio
async def test_an_unscoped_turns_subagent_keeps_no_allowlist(tmp_path: Path) -> None:
    """A parent without a skill scoping leaves the child exactly as before."""
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    sm = SubagentManager(
        workspace=tmp_path,
        bus=MessageBus(),
        max_tool_result_chars=16_000,
    )

    child_metadata = await _spawn_and_capture_child_metadata(
        sm,
        provider,
        spawn_fn=lambda: sm.spawn(
            "plain task",
            session_key="websocket:chat-1",
            runtime=_runtime(provider),
        ),
    )

    from nanobot.agent.tools.allowed_tools import ALLOWED_TOOLS_META_KEY

    assert child_metadata is not None
    assert ALLOWED_TOOLS_META_KEY not in child_metadata


# --------------------------------------------------------------------------
# The result announcement inherits the ceiling and the task (MIT-1827, round 2)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_background_childs_result_announcement_carries_the_ceiling(
    tmp_path: Path,
) -> None:
    """Regression (PR review round two, MIT-1827 finding 7): the announcement
    a background child publishes after its parent turn has ended must carry
    the parent turn's ``allowed_tools`` ceiling and its Work task identity.

    Without them the announcement starts a fresh, unrestricted parent turn.
    The real ``_announce_result`` runs -- the other tests mock it away, which
    is exactly how the gap survived the first round."""
    from nanobot.agent.tools.context import RequestContext, request_context

    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    bus = MessageBus()
    sm = SubagentManager(workspace=tmp_path, bus=bus, max_tool_result_chars=16_000)
    sm.runner.run = AsyncMock(
        return_value=AgentRunResult(final_content="ok", messages=[], stop_reason="completed")
    )

    with request_context(
        RequestContext(
            channel="websocket",
            chat_id="chat-1",
            session_key="websocket:chat-1",
            metadata={"allowed_tools": ["spawn"], "work_task_id": "work_abc"},
        )
    ):
        await sm.spawn(
            "fan out",
            session_key="websocket:chat-1",
            runtime=_runtime(provider),
        )
    tasks = list(sm._running_tasks.values())
    await asyncio.gather(*tasks)

    drained: list[Any] = []
    while not bus.inbound.empty():
        drained.append(bus.inbound.get_nowait())
    announcements = [m for m in drained if m.sender_id == "subagent"]
    assert announcements, "the background child never announced its result"
    [announcement] = announcements
    assert _child_allowlist(announcement.metadata) == frozenset({"spawn"})
    assert announcement.metadata.get("work_task_id") == "work_abc"


@pytest.mark.asyncio
async def test_an_unscoped_childs_announcement_stays_unscoped(tmp_path: Path) -> None:
    """The negative case: a parent without scoping produces an announcement
    without either key, unchanged from before."""
    from nanobot.agent.tools.allowed_tools import ALLOWED_TOOLS_META_KEY
    from nanobot.agent.tools.context import RequestContext, request_context

    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    bus = MessageBus()
    sm = SubagentManager(workspace=tmp_path, bus=bus, max_tool_result_chars=16_000)
    sm.runner.run = AsyncMock(
        return_value=AgentRunResult(final_content="ok", messages=[], stop_reason="completed")
    )

    with request_context(
        RequestContext(
            channel="websocket",
            chat_id="chat-1",
            session_key="websocket:chat-1",
            metadata={},
        )
    ):
        await sm.spawn(
            "plain task",
            session_key="websocket:chat-1",
            runtime=_runtime(provider),
        )
    tasks = list(sm._running_tasks.values())
    await asyncio.gather(*tasks)

    drained: list[Any] = []
    while not bus.inbound.empty():
        drained.append(bus.inbound.get_nowait())
    announcements = [m for m in drained if m.sender_id == "subagent"]
    assert announcements
    [announcement] = announcements
    assert ALLOWED_TOOLS_META_KEY not in announcement.metadata
    assert "work_task_id" not in announcement.metadata
