"""Admission resolves one authority per turn and stores it (MIT-1827 step 3).

``AgentLoop._admit_turn_authority`` runs in ``_restore_turn`` once the session
is loaded: stored authority, the message's ``turn_grant`` (or the legacy
``read_only`` key an internal sender set), and the live skill. The result is
stored with the session, so later messages into the session get it too. A
refusal is held: commands still run, the turn sends no model request.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import os
import shutil
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from nanobot.agent.loop import AgentLoop
from nanobot.agent.tools.allowed_tools import AllowedToolsError
from nanobot.agent.tools.base import Tool
from nanobot.agent.tools.context import RequestContext, current_request_context
from nanobot.agent.tools.read_only import READ_ONLY_META_KEY
from nanobot.agent.turn_authority import (
    ABSENT,
    TURN_AUTHORITY_METADATA_KEY,
    TURN_GRANT_METADATA_KEY,
    UNRESTRICTED,
    AuthorityRefused,
    TurnAuthority,
    TurnGrant,
    resolve,
)
from nanobot.bus.events import InboundMessage
from nanobot.bus.queue import MessageBus
from nanobot.providers.base import GenerationSettings, LLMResponse, LLMUsage, ToolCallRequest
from nanobot.session.manager import SessionManager

SKILL = "fare-watch"
KEY = "websocket:work-chat"
CHAT = "work-chat"


class _Spy(Tool):
    def __init__(self, name: str, *, read_only: bool) -> None:
        self._name = name
        self._read_only = read_only
        self.calls: list[dict[str, Any]] = []
        self.authorities: list[TurnAuthority] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"{self._name} spy"

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {"note": {"type": "string"}}}

    @property
    def read_only(self) -> bool:
        return self._read_only

    async def execute(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        ctx = current_request_context()
        self.authorities.append(ctx.authority if ctx is not None else UNRESTRICTED)
        return "ok"


def _llm(content: str = "done", tool_calls: list[ToolCallRequest] | None = None) -> LLMResponse:
    return LLMResponse(
        content=content,
        tool_calls=tool_calls or [],
        usage=LLMUsage.reported(input_tokens=1, output_tokens=1),
    )


def _loop(workspace: Path, responses: list[LLMResponse] | None = None) -> tuple[AgentLoop, list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []
    script = list(responses or [])

    async def chat_stream_with_retry(**kwargs: Any) -> LLMResponse:
        calls.append(dict(kwargs))
        return script.pop(0) if script else _llm()

    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.generation = GenerationSettings()
    provider.chat_stream_with_retry = chat_stream_with_retry
    loop = AgentLoop(
        bus=MessageBus(),
        provider=provider,
        workspace=workspace,
        model="test-model",
        session_manager=SessionManager(workspace),
        memory_index_enabled=False,
    )
    loop.auto_compact.prepare_session = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda session, key: (session, None)
    )
    loop.runtime_resolver.model = "test-model"
    loop.runner.provider = provider
    for spy in (_Spy("spy_read", read_only=True), _Spy("spy_write", read_only=False)):
        loop.tools.register(spy)
    return loop, calls


def _write_skill(workspace: Path, name: str = SKILL, allowed: str | None = "spy_read spy_write") -> None:
    folder = workspace / "skills" / name
    folder.mkdir(parents=True, exist_ok=True)
    front = f"allowed-tools: {allowed}\n" if allowed is not None else ""
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Watch fares.\n{front}---\n\nWatch fares.\n",
        encoding="utf-8",
    )


def _offered(call: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for schema in call.get("tools") or []:
        function = schema.get("function") if isinstance(schema, dict) else None
        if isinstance(function, dict) and isinstance(function.get("name"), str):
            names.add(function["name"])
    return names


def _stored(workspace: Path, key: str = KEY) -> Any:
    record = SessionManager(workspace).read_session_metadata(key)
    assert record is not None
    return record["metadata"].get(TURN_AUTHORITY_METADATA_KEY)


async def _send(
    loop: AgentLoop, text: str = "hello", key: str = KEY, **metadata: Any
) -> Any:
    return await loop.process_direct(
        text, session_key=key, channel="websocket", chat_id=CHAT, metadata=metadata
    )


# -- resolve (pure) ------------------------------------------------------------


class _Skills:
    def __init__(self, lists: dict[str, frozenset[str] | None | Exception]) -> None:
        self.lists = lists
        self.asked: list[str] = []

    def skill_exists(self, name: str) -> bool:
        self.asked.append(name)
        return name in self.lists

    def skill_allowed_tools(self, name: str) -> frozenset[str] | None:
        value = self.lists[name]
        if isinstance(value, Exception):
            raise value
        return value



def test_resolve_with_nothing_is_the_unrestricted_singleton_and_reads_no_skill() -> None:
    skills = _Skills({})
    assert resolve(ABSENT, None, None, skills) is UNRESTRICTED
    assert skills.asked == []


def test_resolve_intersects_stored_grant_inherited_and_the_live_skill_list() -> None:
    stored = TurnAuthority(tools=frozenset({"a", "b", "c"}), skill=SKILL).to_stored()
    skills = _Skills({SKILL: frozenset({"b", "c", "d"})})
    result = resolve(
        stored,
        TurnGrant(read_only=True),
        TurnAuthority(tools=frozenset({"c", "b"})),
        skills,
    )
    assert result == TurnAuthority(tools=frozenset({"b", "c"}), read_only=True, skill=SKILL)


def test_a_skill_that_gains_a_list_narrows_and_one_that_widens_does_not() -> None:
    stored = TurnAuthority(skill=SKILL).to_stored()
    assert resolve(stored, None, None, _Skills({SKILL: frozenset({"a"})})).tools == frozenset({"a"})
    narrow = TurnAuthority(tools=frozenset({"a"}), skill=SKILL).to_stored()
    widened = _Skills({SKILL: frozenset({"a", "b", "c"})})
    assert resolve(narrow, None, None, widened).tools == frozenset({"a"})


@pytest.mark.parametrize(
    ("stored", "grant", "skills"),
    [
        # A skill that is gone, disabled (the loader no longer lists it) or
        # unreadable refuses.
        (TurnAuthority(skill=SKILL).to_stored(), None, _Skills({})),
        (None, TurnGrant(skill=SKILL), _Skills({})),
        (
            TurnAuthority(skill=SKILL).to_stored(),
            None,
            _Skills({SKILL: AllowedToolsError("bad")}),
        ),
        # A grant naming a different skill refuses rather than intersecting.
        (TurnAuthority(skill=SKILL).to_stored(), TurnGrant(skill="other"), _Skills({SKILL: None, "other": None})),
        # A stored key holding null or garbage refuses: it never reads as unrestricted.
        ("garbage", None, _Skills({})),
    ],
)
def test_resolve_refuses(stored: Any, grant: TurnGrant | None, skills: _Skills) -> None:
    with pytest.raises(AuthorityRefused):
        resolve(ABSENT if stored is None else stored, grant, None, skills)


def test_a_stored_null_refuses() -> None:
    with pytest.raises(AuthorityRefused):
        resolve(None, None, None, _Skills({}))


# -- the loop: scoped sessions stay scoped -------------------------------------------


@pytest.mark.asyncio
async def test_a_plain_message_into_a_scoped_session_is_scoped(tmp_path: Path) -> None:
    _write_skill(tmp_path)
    loop, calls = _loop(tmp_path)
    grant = {"skill": SKILL, "allowed_tools": "spy_read"}
    await _send(loop, "first", **{TURN_GRANT_METADATA_KEY: grant, "work_task_id": "work_1"})
    assert _offered(calls[0]) == {"spy_read"}
    stored = _stored(tmp_path)
    assert stored == {
        "v": 1,
        "skill": SKILL,
        "tools": ["spy_read"],
        "read_only": False,
        "origin_task_id": "work_1",
    }

    await _send(loop, "a plain follow-up")
    assert _offered(calls[1]) == {"spy_read"}


@pytest.mark.asyncio
async def test_a_new_loop_on_the_same_directory_is_still_scoped(tmp_path: Path) -> None:
    _write_skill(tmp_path)
    first, _calls = _loop(tmp_path)
    await _send(first, **{TURN_GRANT_METADATA_KEY: {"skill": SKILL, "allowed_tools": "spy_read"}})

    restarted, calls = _loop(tmp_path)
    await _send(restarted, "after a restart")
    assert _offered(calls[0]) == {"spy_read"}


@pytest.mark.asyncio
async def test_a_skill_that_later_gains_a_narrower_list_narrows_the_stored_value(
    tmp_path: Path,
) -> None:
    _write_skill(tmp_path, allowed=None)
    loop, calls = _loop(tmp_path)
    await _send(loop, **{TURN_GRANT_METADATA_KEY: {"skill": SKILL}})
    assert {"spy_read", "spy_write"} <= _offered(calls[0])
    _write_skill(tmp_path, allowed="spy_read")
    await _send(loop, "later")
    assert _offered(calls[1]) == {"spy_read"}
    assert _stored(tmp_path)["tools"] == ["spy_read"]


def _model_rows(workspace: Path) -> list[dict[str, Any]]:
    """The session's rows other than command replies (which the model never reads)."""
    messages = SessionManager(workspace).get_or_create(KEY).messages
    return [m for m in messages if not m.get("_command")]


def _refusal_rows(workspace: Path) -> list[str]:
    """The inputs whose refusal is kept as a command reply, in order."""
    messages = SessionManager(workspace).get_or_create(KEY).messages
    rows = [m for m in messages if m.get("_command")]
    return [
        str(user.get("content"))
        for user, reply in zip(rows[::2], rows[1::2], strict=True)
        if user.get("role") == "user"
        and reply.get("role") == "assistant"
        and "could not be confirmed" in str(reply.get("content"))
    ]


@pytest.mark.asyncio
async def test_skill_deleted_refuses_without_a_model_request_and_fails_the_row(
    tmp_path: Path,
) -> None:
    _write_skill(tmp_path)
    loop, calls = _loop(tmp_path)
    await _send(loop, **{TURN_GRANT_METADATA_KEY: {"skill": SKILL}})
    assert len(calls) == 1
    rows_before = list(SessionManager(tmp_path).get_or_create(KEY).messages)
    stored_before = _stored(tmp_path)
    shutil.rmtree(tmp_path / "skills" / SKILL)
    task = loop.work_store.create_task(session_key=KEY, chat_id=CHAT, content="watch fares")
    task_id = task["task_id"]

    result = await _send(loop, "go on", work_task_id=task_id)

    assert len(calls) == 1  # no model request
    assert result is not None
    assert "could not be confirmed" in result.content
    final = loop.work_store.get_task(task_id)
    assert final is not None and final["status"] == "failed"
    # Nothing the model reads is added: the refusal is kept as a command
    # reply is. The stored authority is unchanged.
    assert _model_rows(tmp_path) == rows_before
    assert _refusal_rows(tmp_path) == ["go on"]
    assert _stored(tmp_path) == stored_before


@pytest.mark.asyncio
async def test_a_refused_session_still_runs_commands(tmp_path: Path) -> None:
    """The refusal is held: command dispatch runs, no model request is sent."""
    _write_skill(tmp_path)
    loop, calls = _loop(tmp_path)
    await _send(loop, **{TURN_GRANT_METADATA_KEY: {"skill": SKILL}})
    shutil.rmtree(tmp_path / "skills" / SKILL)
    helped = await _send(loop, "/help")
    assert helped is not None and "/stop" in helped.content
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_stop_is_still_delivered_in_a_refused_session(tmp_path: Path) -> None:
    _write_skill(tmp_path)
    loop, calls = _loop(tmp_path)
    await _send(loop, **{TURN_GRANT_METADATA_KEY: {"skill": SKILL}})
    shutil.rmtree(tmp_path / "skills" / SKILL)
    runner = asyncio.create_task(loop.run())
    try:
        await loop.bus.publish_inbound(
            InboundMessage(
                channel="websocket",
                sender_id="owner",
                chat_id=CHAT,
                content="/stop",
                session_key_override=KEY,
            )
        )
        reply = await asyncio.wait_for(loop.bus.consume_outbound(), timeout=10)
    finally:
        loop._running = False  # pyright: ignore[reportPrivateUsage]
        runner.cancel()
        with contextlib.suppress(BaseException):
            await runner
    assert reply.content == "No active task to stop."
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_a_tool_runs_under_the_admitted_authority(tmp_path: Path) -> None:
    loop, _calls = _loop(
        tmp_path,
        [_llm(tool_calls=[ToolCallRequest(id="r1", name="spy_read", arguments={})]), _llm()],
    )
    await _send(loop, **{TURN_GRANT_METADATA_KEY: {"allowed_tools": ["spy_read"]}})
    spy = loop.tools.get("spy_read")
    assert isinstance(spy, _Spy)
    assert spy.authorities == [TurnAuthority(tools=frozenset({"spy_read"}))]


# -- the legacy read_only key from an internal sender --------------------------------


@pytest.mark.asyncio
async def test_the_work_read_only_key_narrows_and_persists(tmp_path: Path) -> None:
    """The Work hub and the scheduled Work runner still send ``read_only``."""
    loop, calls = _loop(tmp_path)
    await _send(loop, "read it", work_task_id="work_1", **{READ_ONLY_META_KEY: True})
    assert _read_only_offer(calls[0])
    assert _stored(tmp_path) == {
        "v": 1,
        "skill": None,
        "tools": None,
        "read_only": True,
        "origin_task_id": "work_1",
    }
    # A later plain message and a later system message stay read-only.
    await _send(loop, "now write it")
    assert _read_only_offer(calls[1])
    await loop._process_message(  # pyright: ignore[reportPrivateUsage]
        InboundMessage(
            channel="system",
            sender_id="subagent",
            chat_id=f"websocket:{CHAT}",
            content="a subagent finished",
            session_key_override=KEY,
        )
    )
    assert _read_only_offer(calls[2])


def _read_only_offer(call: dict[str, Any]) -> bool:
    offered = _offered(call)
    return "spy_read" in offered and "spy_write" not in offered and "write_file" not in offered


# -- the unrestricted hot path stores nothing --------------------------------------


@pytest.mark.asyncio
async def test_an_unrestricted_turn_stores_nothing_and_saves_no_extra_time(
    tmp_path: Path,
) -> None:
    loop, _calls = _loop(tmp_path)
    saves: list[bool] = []
    updates: list[dict[str, Any]] = []
    real_save = loop.sessions.save
    real_update = loop.sessions.update_session_metadata

    def save(session: Any, *, fsync: bool = False) -> None:
        saves.append(fsync)
        real_save(session, fsync=fsync)

    def update(key: str, values: dict[str, Any], **kwargs: Any) -> bool:
        updates.append(values)
        return real_update(key, values, **kwargs)

    loop.sessions.save = save  # type: ignore[method-assign]
    loop.sessions.update_session_metadata = update  # type: ignore[method-assign]
    await _send(loop, "first")
    await _send(loop, "second")

    assert _stored(tmp_path) is None
    assert all(TURN_AUTHORITY_METADATA_KEY not in values for values in updates)
    # Counts measured on ziggy-main before step 3: two turns, unchanged.
    assert (len(saves), saves.count(True), len(updates)) == BASE_COUNTS


BASE_COUNTS = (4, 0, 2)


@pytest.mark.asyncio
async def test_a_restricted_first_turn_writes_once_with_fsync(tmp_path: Path) -> None:
    loop, _calls = _loop(tmp_path)
    fsyncs: list[str] = []
    real_save = loop.sessions.save
    real_update = loop.sessions.update_session_metadata

    def save(session: Any, *, fsync: bool = False) -> None:
        if fsync:
            fsyncs.append("save")
        real_save(session, fsync=fsync)

    def update(key: str, values: dict[str, Any], **kwargs: Any) -> bool:
        written = real_update(key, values, **kwargs)
        if written and kwargs.get("fsync"):
            fsyncs.append("update")
        return written

    loop.sessions.save = save  # type: ignore[method-assign]
    loop.sessions.update_session_metadata = update  # type: ignore[method-assign]
    await _send(loop, **{TURN_GRANT_METADATA_KEY: {"allowed_tools": "spy_read"}})
    # A new session has no file yet: the first write is a full fsynced save.
    assert fsyncs == ["save"]
    fsyncs.clear()
    await _send(loop, "unchanged authority")
    assert fsyncs == []
    await _send(loop, "narrower", **{TURN_GRANT_METADATA_KEY: {"read_only": True}})
    assert fsyncs == ["update"]


@pytest.mark.asyncio
async def test_an_ephemeral_turn_makes_no_durable_authority_write(tmp_path: Path) -> None:
    loop, calls = _loop(tmp_path)
    writes: list[Any] = []
    real_save = loop.sessions.save
    real_update = loop.sessions.update_session_metadata

    def save(session: Any, *, fsync: bool = False) -> None:
        if fsync:
            writes.append("save")
        real_save(session, fsync=fsync)

    def update(key: str, values: dict[str, Any], **kwargs: Any) -> bool:
        if TURN_AUTHORITY_METADATA_KEY in values:
            writes.append(values)
        return real_update(key, values, **kwargs)

    loop.sessions.save = save  # type: ignore[method-assign]
    loop.sessions.update_session_metadata = update  # type: ignore[method-assign]
    await loop.process_direct(
        "hi",
        session_key=KEY,
        channel="websocket",
        chat_id=CHAT,
        ephemeral=True,
        metadata={TURN_GRANT_METADATA_KEY: {"allowed_tools": "spy_read"}},
    )
    assert _offered(calls[0]) == {"spy_read"}
    assert writes == []


# -- every RequestContext the loop builds carries the admitted authority ----------


def test_the_private_key_matches_the_stored_key() -> None:
    from nanobot.session import recovery

    assert recovery._TURN_AUTHORITY_METADATA_KEY == TURN_AUTHORITY_METADATA_KEY  # pyright: ignore[reportPrivateUsage]


def test_the_read_only_bridge_is_gone() -> None:
    ctx = RequestContext(channel="websocket", chat_id="c", metadata={READ_ONLY_META_KEY: True})
    assert ctx.authority is UNRESTRICTED
    assert dataclasses.replace(ctx, metadata={READ_ONLY_META_KEY: True}).authority is UNRESTRICTED


def _audit_rows(workspace: Path) -> list[dict[str, Any]]:
    log = workspace / "audit.jsonl"
    if not log.exists():
        return []
    rows = [json.loads(line) for line in log.read_text().splitlines() if line.strip()]
    return [row for row in rows if "tool_name" in row]


class _Exec(_Spy):
    """Stands in for ``exec``: records every command it was asked to run."""

    def __init__(self) -> None:
        super().__init__("exec", read_only=False)

    async def execute(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return "ran"


SHELL_META = {"webui": True, "_user_shell": True}


@pytest.mark.asyncio
async def test_a_user_shell_command_outside_the_allowlist_never_runs(tmp_path: Path) -> None:
    """``!cmd`` goes through the registry's authority check like a model call."""
    loop, _calls = _loop(tmp_path)
    shell = _Exec()
    loop.tools.register(shell)
    await _send(loop, **{TURN_GRANT_METADATA_KEY: {"allowed_tools": "spy_read"}})

    reply = await _send(loop, "/__shell ls", **SHELL_META)

    assert shell.calls == []
    denial = TurnAuthority(tools=frozenset({"spy_read"})).denial("exec", False)
    assert reply is not None and reply.content == denial
    rows = [row for row in _audit_rows(tmp_path) if row["tool_name"] == "exec"]
    assert len(rows) == 1 and rows[0]["result_status"] in {"refused", "error"}
    assert rows[0]["error"] == denial


@pytest.mark.asyncio
async def test_a_user_shell_command_in_a_read_only_session_never_runs(tmp_path: Path) -> None:
    loop, _calls = _loop(tmp_path)
    shell = _Exec()
    loop.tools.register(shell)
    await _send(loop, **{TURN_GRANT_METADATA_KEY: {"read_only": True}})
    reply = await _send(loop, "/__shell touch x", **SHELL_META)
    assert shell.calls == []
    assert reply is not None and "read-only" in reply.content


@pytest.mark.asyncio
async def test_a_user_shell_command_still_runs_in_an_unrestricted_session(tmp_path: Path) -> None:
    loop, _calls = _loop(tmp_path)
    shell = _Exec()
    loop.tools.register(shell)
    reply = await _send(loop, "/__shell ls", **SHELL_META)
    assert [call["command"] for call in shell.calls] == ["ls"]
    assert reply is not None and reply.content == "ran"


@pytest.mark.asyncio
async def test_a_user_shell_command_in_a_refused_session_never_runs(tmp_path: Path) -> None:
    _write_skill(tmp_path, allowed="spy_read exec")
    loop, calls = _loop(tmp_path)
    shell = _Exec()
    loop.tools.register(shell)
    await _send(loop, **{TURN_GRANT_METADATA_KEY: {"skill": SKILL}})
    shutil.rmtree(tmp_path / "skills" / SKILL)
    reply = await _send(loop, "/__shell ls", **SHELL_META)
    assert shell.calls == []
    assert reply is not None and "could not be confirmed" in reply.content
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_a_user_shell_command_beside_an_active_turn_is_checked_too(tmp_path: Path) -> None:
    """The inline path (a turn is running) admits the command as well."""
    loop, _calls = _loop(tmp_path)
    shell = _Exec()
    loop.tools.register(shell)
    holding = asyncio.Event()
    release = asyncio.Event()

    async def hold(**_kwargs: Any) -> LLMResponse:
        holding.set()
        await release.wait()
        return _llm()

    loop.runner.provider.chat_stream_with_retry = hold  # type: ignore[attr-defined]
    runner = asyncio.create_task(loop.run())
    try:
        await loop.bus.publish_inbound(
            InboundMessage(
                channel="websocket",
                sender_id="owner",
                chat_id=CHAT,
                content="watch fares",
                metadata={TURN_GRANT_METADATA_KEY: {"allowed_tools": "spy_read"}},
                session_key_override=KEY,
            )
        )
        await asyncio.wait_for(holding.wait(), timeout=10)
        await loop.bus.publish_inbound(
            InboundMessage(
                channel="websocket",
                sender_id="owner",
                chat_id=CHAT,
                content="/__shell ls",
                metadata=dict(SHELL_META),
                session_key_override=KEY,
            )
        )
        denial = TurnAuthority(tools=frozenset({"spy_read"})).denial("exec", False)
        seen: list[str] = []
        for _ in range(20):
            out = await asyncio.wait_for(loop.bus.consume_outbound(), timeout=10)
            seen.append(out.content)
            if out.content in {denial, "ran"}:
                break
        assert shell.calls == []
        assert denial in seen
    finally:
        release.set()
        loop._running = False  # pyright: ignore[reportPrivateUsage]
        runner.cancel()
        with contextlib.suppress(BaseException):
            await runner


def _inbound() -> InboundMessage:
    return InboundMessage(channel="websocket", sender_id="owner", chat_id=CHAT, content="!ls")


@pytest.mark.asyncio
async def test_commands_on_a_refused_session_get_deny_all(tmp_path: Path) -> None:
    _write_skill(tmp_path)
    loop, _calls = _loop(tmp_path)
    await _send(loop, **{TURN_GRANT_METADATA_KEY: {"skill": SKILL}})
    shutil.rmtree(tmp_path / "skills" / SKILL)
    seen: list[Any] = []
    real = loop.commands.dispatch

    async def dispatch(cmd_ctx: Any) -> Any:
        seen.append(cmd_ctx.authority)
        return await real(cmd_ctx)

    loop.commands.dispatch = dispatch  # type: ignore[method-assign]
    await _send(loop, "/help")
    assert len(seen) == 1
    assert seen[0].tools == frozenset() and seen[0].read_only



# -- a refused session: only safe controls, and a way out ---------------------------


async def _refused(tmp_path: Path) -> tuple[AgentLoop, list[dict[str, Any]]]:
    _write_skill(tmp_path)
    loop, calls = _loop(tmp_path)
    await _send(loop, **{TURN_GRANT_METADATA_KEY: {"skill": SKILL}})
    shutil.rmtree(tmp_path / "skills" / SKILL)
    return loop, calls


@pytest.mark.asyncio
async def test_a_refused_ephemeral_turn_on_a_new_key_leaves_nothing_on_disk(tmp_path: Path) -> None:
    loop, calls = _loop(tmp_path)
    key = "cli:ephemeral"

    reply = await loop.process_direct(
        "check fares",
        session_key=key,
        ephemeral=True,
        metadata={TURN_GRANT_METADATA_KEY: {"skill": "missing-skill"}},
    )

    assert calls == []
    assert reply is not None and "could not be confirmed" in reply.content
    assert SessionManager(tmp_path).read_session_file(key) is None
    cached = loop.sessions.get_cached(key)
    assert cached is None or cached.messages == []


@pytest.mark.asyncio
async def test_a_refused_ephemeral_turn_adds_no_rows_to_a_stored_session(tmp_path: Path) -> None:
    """``process_direct(ephemeral=True)`` on a stored key gets the persistent session object."""
    loop, calls = await _refused(tmp_path)
    on_disk = list(SessionManager(tmp_path).get_or_create(KEY).messages)
    cached = list(loop.sessions.get_or_create(KEY).messages)

    reply = await loop.process_direct(
        "check fares", session_key=KEY, channel="websocket", chat_id=CHAT, ephemeral=True
    )

    assert len(calls) == 1
    assert reply is not None and "could not be confirmed" in reply.content
    assert list(SessionManager(tmp_path).get_or_create(KEY).messages) == on_disk
    assert list(loop.sessions.get_or_create(KEY).messages) == cached


@pytest.mark.asyncio
async def test_the_refusal_names_the_way_out() -> None:
    from nanobot.agent.turn_authority import AUTHORITY_REFUSED_MESSAGE

    assert "start a new chat" in AUTHORITY_REFUSED_MESSAGE.lower()


@pytest.mark.asyncio
async def test_compact_in_a_refused_session_sends_no_model_request(tmp_path: Path) -> None:
    loop, calls = await _refused(tmp_path)
    compacted: list[Any] = []

    async def compact(*args: Any, **kwargs: Any) -> None:
        compacted.append(args)

    loop.consolidator.compact_idle_session = compact  # type: ignore[method-assign]
    reply = await _send(loop, "/compact")
    assert compacted == []
    assert len(calls) == 1
    assert reply is not None and "could not be confirmed" in reply.content


@pytest.mark.asyncio
async def test_new_in_a_refused_session_does_no_archival_and_keeps_the_binding(
    tmp_path: Path,
) -> None:
    loop, calls = await _refused(tmp_path)
    archived: list[Any] = []

    async def archive(*args: Any, **kwargs: Any) -> None:
        archived.append(args)

    loop.consolidator.archive_session = archive  # type: ignore[method-assign]
    stored = _stored(tmp_path)
    rows = list(SessionManager(tmp_path).get_or_create(KEY).messages)

    reply = await _send(loop, "/new")
    await asyncio.sleep(0)

    assert archived == []
    assert len(calls) == 1
    assert reply is not None and "could not be confirmed" in reply.content
    assert _stored(tmp_path) == stored
    assert _model_rows(tmp_path) == rows  # not cleared
    assert _refusal_rows(tmp_path) == ["/new"]


@pytest.mark.asyncio
async def test_new_in_a_session_bound_to_an_existing_skill_keeps_the_binding(
    tmp_path: Path,
) -> None:
    """``/new`` is not an escape: a valid restriction survives it."""
    _write_skill(tmp_path, allowed="spy_read")
    loop, calls = _loop(tmp_path)
    await _send(loop, **{TURN_GRANT_METADATA_KEY: {"skill": SKILL}})
    reply = await _send(loop, "/new")
    assert reply is not None and reply.content == "New session started."
    await _send(loop, "after new")
    # (Archiving the old history is a separate background request.)
    assert _offered(_turn_call(calls, "after new")) == {"spy_read"}
    assert _stored(tmp_path)["skill"] == SKILL


def _turn_call(calls: list[dict[str, Any]], text: str) -> dict[str, Any]:
    for call in calls:
        users = [m for m in call.get("messages") or [] if m.get("role") == "user"]
        if users and text in json.dumps(users[-1].get("content")):
            return call
    raise AssertionError(f"no model request for {text!r}")


@pytest.mark.parametrize("command", ["/status", "/model", "/history", "/goal", "/dream"])
@pytest.mark.asyncio
async def test_other_commands_in_a_refused_session_get_the_refusal(
    tmp_path: Path, command: str
) -> None:
    loop, calls = await _refused(tmp_path)
    reply = await _send(loop, command)
    assert len(calls) == 1
    assert reply is not None
    if command == "/status":
        # A safe control: it reads state, sends no model request.
        assert "could not be confirmed" not in reply.content
    else:
        assert "could not be confirmed" in reply.content


# -- the durable write: write first, then remember --------------------------------


@pytest.mark.asyncio
async def test_a_failed_authority_write_is_written_durably_by_the_next_turn(
    tmp_path: Path,
) -> None:
    loop, calls = _loop(tmp_path)
    await _send(loop, "first")
    events: list[str] = []
    real_update = loop.sessions.update_session_metadata
    real_save = loop.sessions.save
    failing = [True]

    def update(key: str, values: dict[str, Any], **kwargs: Any) -> bool:
        if TURN_AUTHORITY_METADATA_KEY in values and failing[0]:
            raise OSError("no space left on device")
        written = real_update(key, values, **kwargs)
        if written and kwargs.get("fsync") and TURN_AUTHORITY_METADATA_KEY in values:
            events.append("durable")
        return written

    def save(session: Any, *, fsync: bool = False) -> None:
        real_save(session, fsync=fsync)
        if fsync and TURN_AUTHORITY_METADATA_KEY in session.metadata:
            events.append("durable")

    model = loop.runner.provider.chat_stream_with_retry  # type: ignore[attr-defined]

    async def chat(**kwargs: Any) -> LLMResponse:
        events.append("model")
        return await model(**kwargs)

    loop.sessions.update_session_metadata = update  # type: ignore[method-assign]
    loop.sessions.save = save  # type: ignore[method-assign]
    loop.runner.provider.chat_stream_with_retry = chat  # type: ignore[attr-defined]
    grant = {TURN_GRANT_METADATA_KEY: {"allowed_tools": "spy_read"}}
    with pytest.raises(OSError):
        await _send(loop, "narrow", **grant)
    assert events == []
    assert TURN_AUTHORITY_METADATA_KEY not in loop.sessions.get_or_create(KEY).metadata

    failing[0] = False
    await _send(loop, "narrow again", **grant)
    assert events[:2] == ["durable", "model"]
    assert _offered(calls[-1]) == {"spy_read"}
    assert _stored(tmp_path)["tools"] == ["spy_read"]


# -- an ephemeral turn's authority never reaches disk ------------------------------


@pytest.mark.asyncio
async def test_an_ephemeral_turns_authority_is_not_in_the_file(tmp_path: Path) -> None:
    loop, calls = _loop(tmp_path)
    await loop.process_direct(
        "hi",
        session_key=KEY,
        channel="websocket",
        chat_id=CHAT,
        ephemeral=True,
        metadata={TURN_GRANT_METADATA_KEY: {"allowed_tools": "spy_read"}},
    )
    assert _offered(calls[0]) == {"spy_read"}
    record = SessionManager(tmp_path).read_session_metadata(KEY)
    assert record is None or TURN_AUTHORITY_METADATA_KEY not in record["metadata"]
    # Nor does it narrow the next ordinary turn in the same process.
    await _send(loop, "an ordinary turn")
    assert "spy_write" in _offered(calls[1])


# -- unreadable skill files refuse through the held refusal ---------------------


@pytest.mark.asyncio
async def test_an_undecodable_skill_file_refuses(tmp_path: Path) -> None:
    _write_skill(tmp_path)
    loop, calls = _loop(tmp_path)
    await _send(loop, **{TURN_GRANT_METADATA_KEY: {"skill": SKILL}})
    (tmp_path / "skills" / SKILL / "SKILL.md").write_bytes(
        b"---\nname: fare-watch\ndescription: \xff\xfe bad\n---\n"
    )
    stored = _stored(tmp_path)
    with pytest.raises(AuthorityRefused):
        resolve(stored, None, None, loop.context.skills)
    reply = await _send(loop, "go on")
    assert reply is not None and "could not be confirmed" in reply.content
    assert len(calls) == 1


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads anything")
@pytest.mark.asyncio
async def test_an_unreadable_skill_file_refuses(tmp_path: Path) -> None:
    _write_skill(tmp_path)
    loop, calls = _loop(tmp_path)
    await _send(loop, **{TURN_GRANT_METADATA_KEY: {"skill": SKILL}})
    skill_file = tmp_path / "skills" / SKILL / "SKILL.md"
    skill_file.chmod(0)
    try:
        with pytest.raises(AuthorityRefused):
            resolve(_stored(tmp_path), None, None, loop.context.skills)
        reply = await _send(loop, "go on")
    finally:
        skill_file.chmod(0o644)
    assert reply is not None and "could not be confirmed" in reply.content
    assert len(calls) == 1


# -- another writer narrowed the session on disk ------------------------------------


@pytest.mark.asyncio
async def test_admission_sees_a_restriction_another_manager_wrote(tmp_path: Path) -> None:
    first, first_calls = _loop(tmp_path)
    await _send(first, "first")  # ``first`` caches the session, unrestricted
    second, _second_calls = _loop(tmp_path)
    await _send(second, "narrow", **{TURN_GRANT_METADATA_KEY: {"allowed_tools": "spy_read"}})
    assert _stored(tmp_path)["tools"] == ["spy_read"]

    await _send(first, "a plain message")

    assert _offered(first_calls[1]) == {"spy_read"}
    assert _stored(tmp_path)["tools"] == ["spy_read"]


@pytest.mark.asyncio
async def test_an_unrestricted_turn_reads_no_session_file_at_admission(tmp_path: Path) -> None:
    """The freshness check is a stat; the file is read only when it changed."""
    from nanobot.session.manager import JsonlSessionStore

    loop, _calls = _loop(tmp_path)
    await _send(loop, "first")
    reads: list[str] = []
    real_read = JsonlSessionStore._read_metadata_unlocked  # pyright: ignore[reportPrivateUsage]
    real_load = JsonlSessionStore._load_unlocked  # pyright: ignore[reportPrivateUsage]

    def read(self: Any, key: str) -> Any:
        reads.append(key)
        return real_read(self, key)

    def load(self: Any, key: str) -> Any:
        reads.append(key)
        return real_load(self, key)

    original = (JsonlSessionStore._read_metadata_unlocked, JsonlSessionStore._load_unlocked)  # pyright: ignore[reportPrivateUsage]
    JsonlSessionStore._read_metadata_unlocked = read  # type: ignore[method-assign]
    JsonlSessionStore._load_unlocked = load  # type: ignore[method-assign]
    try:
        await _send(loop, "second")
    finally:
        JsonlSessionStore._read_metadata_unlocked, JsonlSessionStore._load_unlocked = original  # type: ignore[method-assign]
    assert reads == BASE_SECOND_TURN_READS


# Session-file reads (metadata or full load) during a second unrestricted turn,
# measured on ziggy-main before step 3.
BASE_SECOND_TURN_READS: list[str] = []


@pytest.mark.asyncio
async def test_a_session_with_damaged_metadata_is_refused(tmp_path: Path) -> None:
    loop, calls = _loop(tmp_path)
    await _send(loop, **{TURN_GRANT_METADATA_KEY: {"allowed_tools": "spy_read"}})
    path = loop.sessions._get_session_path(KEY)  # pyright: ignore[reportPrivateUsage]
    lines = path.read_text(encoding="utf-8").splitlines()
    header = json.loads(lines[0])
    header["metadata"] = "garbled"
    lines[0] = json.dumps(header)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    restarted, restarted_calls = _loop(tmp_path)
    reply = await _send(restarted, "go on")
    assert restarted_calls == []
    assert reply is not None and "start a new chat" in reply.content.lower()
    # A safe control is persisted, and the session still refuses afterwards.
    await _send(restarted, "/help")
    again, again_calls = _loop(tmp_path)
    await _send(again, "and again")
    assert again_calls == []
    assert len(calls) == 1


# -- MIT-2407: the first-message model choice comes after admission ----------------


@pytest.mark.parametrize("refused", [True, False])
@pytest.mark.asyncio
async def test_a_refused_first_message_stores_no_model_choice(
    tmp_path: Path, refused: bool
) -> None:
    from nanobot.bus.events import INBOUND_META_FIRST_MESSAGE_CHAT_MODEL
    from nanobot.session.chat_model import CHAT_MODEL_METADATA_KEY
    from nanobot.webui.session_identity import webui_session_key

    key = webui_session_key(CHAT)
    loop, calls = _loop(tmp_path)
    metadata: dict[str, Any] = {
        INBOUND_META_FIRST_MESSAGE_CHAT_MODEL: {"model": "fast", "thinking": False},
    }
    if refused:
        # A grant naming a skill that does not exist: admission refuses.
        metadata[TURN_GRANT_METADATA_KEY] = {"skill": "no-such-skill"}
    reply = await loop.process_direct(
        "hello", session_key=key, channel="websocket", chat_id=CHAT, metadata=metadata
    )

    record = SessionManager(tmp_path).read_session_metadata(key)
    stored = record["metadata"] if record is not None else {}
    in_memory = loop.sessions.get_or_create(key).metadata
    if refused:
        assert reply is not None and "could not be confirmed" in reply.content
        assert calls == []
        assert CHAT_MODEL_METADATA_KEY not in stored
        assert CHAT_MODEL_METADATA_KEY not in in_memory
    else:
        # The control: the same first message, admitted, stores the choice.
        assert CHAT_MODEL_METADATA_KEY in stored


@pytest.mark.asyncio
async def test_a_command_beside_a_turn_in_a_session_refused_meanwhile_gets_the_refusal(
    tmp_path: Path,
) -> None:
    """The skill goes away while a turn runs: an inline ``/new`` is refused too."""
    _write_skill(tmp_path, allowed="spy_read")
    loop, _calls = _loop(tmp_path)
    await _send(loop, **{TURN_GRANT_METADATA_KEY: {"skill": SKILL}})
    archived: list[Any] = []

    async def archive(*args: Any, **kwargs: Any) -> None:
        archived.append(args)

    loop.consolidator.archive_session = archive  # type: ignore[method-assign]
    holding = asyncio.Event()
    release = asyncio.Event()

    async def hold(**_kwargs: Any) -> LLMResponse:
        holding.set()
        await release.wait()
        return _llm()

    loop.runner.provider.chat_stream_with_retry = hold  # type: ignore[attr-defined]
    runner = asyncio.create_task(loop.run())
    try:
        await loop.bus.publish_inbound(
            InboundMessage(
                channel="websocket", sender_id="owner", chat_id=CHAT,
                content="watch fares", session_key_override=KEY,
            )
        )
        await asyncio.wait_for(holding.wait(), timeout=10)
        shutil.rmtree(tmp_path / "skills" / SKILL)
        await loop.bus.publish_inbound(
            InboundMessage(
                channel="websocket", sender_id="owner", chat_id=CHAT,
                content="/new", session_key_override=KEY,
            )
        )
        seen: list[str] = []
        for _ in range(20):
            out = await asyncio.wait_for(loop.bus.consume_outbound(), timeout=10)
            seen.append(out.content)
            if "could not be confirmed" in out.content or out.content == "New session started.":
                break
        assert any("could not be confirmed" in text for text in seen), seen
        assert "New session started." not in seen
        assert archived == []
        assert _stored(tmp_path)["skill"] == SKILL
    finally:
        release.set()
        loop._running = False  # pyright: ignore[reportPrivateUsage]
        runner.cancel()
        with contextlib.suppress(BaseException):
            await runner


# -- the refusal names a way out that exists where the person is talking --------


@pytest.mark.parametrize(
    ("channel", "key", "chat", "way_out"),
    [
        ("websocket", KEY, CHAT, "start a new chat"),
        ("telegram", "telegram:4711", "4711", "the person who runs this assistant"),
    ],
)
@pytest.mark.asyncio
async def test_the_refusal_names_the_way_out_for_the_channel(
    tmp_path: Path, channel: str, key: str, chat: str, way_out: str
) -> None:
    _write_skill(tmp_path)
    loop, calls = _loop(tmp_path)
    await loop.process_direct(
        "hello", session_key=key, channel=channel, chat_id=chat,
        metadata={TURN_GRANT_METADATA_KEY: {"skill": SKILL}},
    )
    shutil.rmtree(tmp_path / "skills" / SKILL)
    reply = await loop.process_direct("go on", session_key=key, channel=channel, chat_id=chat)
    assert reply is not None
    assert way_out in reply.content.lower()
    if channel != "websocket":
        assert "new chat" not in reply.content.lower()
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_a_websocket_message_under_unified_routing_gets_the_operator_sentence(
    tmp_path: Path,
) -> None:
    """The shared key is not the chat's own: a new chat would land in it again."""
    from nanobot.session.keys import UNIFIED_SESSION_KEY

    _write_skill(tmp_path)
    loop, calls = _loop(tmp_path)
    await loop.process_direct(
        "hello", session_key=UNIFIED_SESSION_KEY, channel="websocket", chat_id=CHAT,
        metadata={TURN_GRANT_METADATA_KEY: {"skill": SKILL}},
    )
    shutil.rmtree(tmp_path / "skills" / SKILL)
    reply = await loop.process_direct(
        "go on", session_key=UNIFIED_SESSION_KEY, channel="websocket", chat_id=CHAT
    )
    assert reply is not None
    assert "the person who runs this assistant" in reply.content.lower()
    assert "new chat" not in reply.content.lower()
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_a_failed_first_save_of_a_new_session_is_written_by_the_next_turn(
    tmp_path: Path,
) -> None:
    """The new-session branch: a whole-session save that fails leaves nothing behind."""
    loop, calls = _loop(tmp_path)
    events: list[str] = []
    real_save = loop.sessions.save
    real_update = loop.sessions.update_session_metadata
    failing = [True]

    def save(session: Any, *, fsync: bool = False) -> None:
        if fsync and TURN_AUTHORITY_METADATA_KEY in session.metadata:
            if failing[0]:
                failing[0] = False
                raise OSError("no space left on device")
            real_save(session, fsync=fsync)
            events.append("durable")
            return
        real_save(session, fsync=fsync)

    def update(key: str, values: dict[str, Any], **kwargs: Any) -> bool:
        written = real_update(key, values, **kwargs)
        if written and kwargs.get("fsync") and TURN_AUTHORITY_METADATA_KEY in values:
            events.append("durable")
        return written

    model = loop.runner.provider.chat_stream_with_retry  # type: ignore[attr-defined]

    async def chat(**kwargs: Any) -> LLMResponse:
        events.append("model")
        return await model(**kwargs)

    loop.sessions.save = save  # type: ignore[method-assign]
    loop.sessions.update_session_metadata = update  # type: ignore[method-assign]
    loop.runner.provider.chat_stream_with_retry = chat  # type: ignore[attr-defined]
    grant = {TURN_GRANT_METADATA_KEY: {"allowed_tools": "spy_read"}}

    with pytest.raises(OSError):
        await _send(loop, "first", **grant)
    assert events == []
    assert TURN_AUTHORITY_METADATA_KEY not in loop.sessions.get_or_create(KEY).metadata

    await _send(loop, "again", **grant)
    assert events[:2] == ["durable", "model"]
    assert _offered(calls[-1]) == {"spy_read"}
    assert _stored(tmp_path)["tools"] == ["spy_read"]


@pytest.mark.asyncio
async def test_a_session_bound_to_another_skill_by_another_manager_is_refused(
    tmp_path: Path,
) -> None:
    _write_skill(tmp_path, "skill-a")
    _write_skill(tmp_path, "skill-b")
    loop, calls = _loop(tmp_path)
    await _send(loop, **{TURN_GRANT_METADATA_KEY: {"skill": "skill-a"}})
    assert len(calls) == 1
    assert SessionManager(tmp_path).update_session_metadata(
        KEY, {TURN_AUTHORITY_METADATA_KEY: TurnAuthority(skill="skill-b").to_stored()}, fsync=True
    )

    reply = await _send(loop, "go on")

    assert reply is not None and "could not be confirmed" in reply.content
    assert len(calls) == 1
