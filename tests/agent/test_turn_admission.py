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
    from_stored,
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
    # Nothing added to history; the stored authority is unchanged.
    assert list(SessionManager(tmp_path).get_or_create(KEY).messages) == rows_before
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


@pytest.mark.asyncio
async def test_a_user_shell_command_carries_the_admitted_authority(tmp_path: Path) -> None:
    loop, _calls = _loop(tmp_path)
    seen: list[TurnAuthority] = []

    class _Exec(_Spy):
        async def execute(self, **kwargs: Any) -> str:
            ctx = current_request_context()
            seen.append(ctx.authority if ctx is not None else UNRESTRICTED)
            return "ran"

    loop.tools.register(_Exec("exec", read_only=False))
    await _send(loop, **{TURN_GRANT_METADATA_KEY: {"allowed_tools": "spy_read"}})
    from nanobot.command.router import CommandContext

    session = loop.sessions.get_or_create(KEY)
    msg = dataclasses.replace(_inbound(), metadata={"webui": True})
    authority = from_stored(session.metadata[TURN_AUTHORITY_METADATA_KEY])
    await loop.execute_user_shell_command(
        CommandContext(
            msg=msg, session=session, key=KEY, raw="!ls", args="ls", loop=loop, authority=authority
        )
    )
    assert seen == [TurnAuthority(tools=frozenset({"spy_read"}))]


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

