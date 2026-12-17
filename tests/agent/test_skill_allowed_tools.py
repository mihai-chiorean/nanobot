"""MIT-1827: skill-scoped tool lists (``allowed-tools``) enforced per turn.

A turn whose metadata carries ``allowed_tools`` is offered only those tools,
and a call to anything else is refused at the single registry funnel before
dispatch. The set comes from the skill's ``allowed-tools`` frontmatter
(Agent Skills spec) for scheduled runs; the field is advisory until a caller
stamps it onto the turn. Both this filter and the MIT-1449 read-only filter
apply to a turn, so the effective tool set is their intersection.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from nanobot.agent.loop import AgentLoop
from nanobot.agent.skills import SkillsLoader
from nanobot.agent.tools.allowed_tools import (
    ALLOWED_TOOLS_META_KEY,
    AllowedToolsError,
    allowed_tools_denial_message,
    allowed_tools_for_turn,
)
from nanobot.agent.tools.base import Tool
from nanobot.agent.tools.context import RequestContext, request_context
from nanobot.agent.tools.read_only import READ_ONLY_META_KEY
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.bus.events import InboundMessage
from nanobot.bus.queue import MessageBus
from nanobot.channels.websocket.work_stream import WorkStreamHub
from nanobot.providers.base import LLMResponse, LLMUsage, ToolCallRequest
from nanobot.runtime_context import RUNTIME_CONTEXT_INPUT_META
from nanobot.work.store import WorkStore

CHAT_ID = "99999999-8888-7777-6666-555555555555"


def _schema_names(tools: list[dict[str, Any]] | None) -> set[str]:
    names: set[str] = set()
    for schema in tools or []:
        fn = schema.get("function") if isinstance(schema, dict) else None
        name = fn.get("name") if isinstance(fn, dict) else schema.get("name")
        if isinstance(name, str):
            names.add(name)
    return names


class _SpyTool(Tool):
    def __init__(self, name: str, *, read_only: bool = False) -> None:
        self._name = name
        self._read_only = read_only
        self.calls: list[dict[str, Any]] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"spy {self._name}"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {},
            "additionalProperties": True,
            "required": [],
        }

    @property
    def read_only(self) -> bool:
        return self._read_only

    async def execute(self, **kwargs: Any) -> str:
        self.calls.append(dict(kwargs))
        return f"{self._name} ran"


def _make_registry_with_spies() -> tuple[ToolRegistry, dict[str, _SpyTool]]:
    registry = ToolRegistry()
    spies: dict[str, _SpyTool] = {}
    for name, read_only in (
        ("read_file", True),
        ("web_search", True),
        ("message", False),
        ("exec", False),
        ("mcp_github_search_issues", True),
    ):
        spy = _SpyTool(name, read_only=read_only)
        registry.register(spy)
        spies[name] = spy
    return registry, spies


def _ctx(
    *,
    chat_id: str = "owner-chat",
    session_key: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> RequestContext:
    return RequestContext(
        channel="websocket",
        chat_id=chat_id,
        session_key=session_key or f"websocket:{chat_id}",
        metadata=dict(metadata or {}),
    )


def _make_loop(tmp_path: Path) -> AgentLoop:
    from nanobot.providers.base import GenerationSettings, LLMResponse, LLMUsage

    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.generation = GenerationSettings()

    async def chat_stream_with_retry(**_kwargs: Any) -> LLMResponse:
        return LLMResponse(
            content="ok",
            tool_calls=[],
            usage=LLMUsage.reported(input_tokens=1, output_tokens=1),
        )

    provider.chat_stream_with_retry = chat_stream_with_retry
    loop = AgentLoop(
        bus=MessageBus(),
        provider=provider,
        workspace=tmp_path,
        model="test-model",
    )
    loop.auto_compact.prepare_session = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda session, key: (session, None)
    )
    return loop


# --------------------------------------------------------------------------
# Registry enforcement
# --------------------------------------------------------------------------


def test_allowed_tools_turn_offers_only_the_listed_tools() -> None:
    registry, _spies = _make_registry_with_spies()
    with request_context(
        _ctx(metadata={ALLOWED_TOOLS_META_KEY: ["read_file", "message"]})
    ):
        names = _schema_names(registry.get_definitions())
    assert names == {"read_file", "message"}


def test_allowed_tools_turn_denies_everything_else_without_executing_it() -> None:
    registry, spies = _make_registry_with_spies()
    with request_context(
        _ctx(metadata={ALLOWED_TOOLS_META_KEY: ["read_file", "message"]})
    ):
        _tool, _params, refused = registry.prepare_call("exec", {"command": "ls"})
        assert refused is not None
        assert "exec" in str(refused)
        assert spies["exec"].calls == []

        _tool, _params, refused = registry.prepare_call(
            "web_search", {"query": "x"}
        )
        assert refused is not None
        assert spies["web_search"].calls == []

        _tool, _params, refused = registry.prepare_call(
            "read_file", {"path": "notes.md"}
        )
        assert refused is None


@pytest.mark.asyncio
async def test_execute_denial_is_reported_and_never_dispatches() -> None:
    registry, spies = _make_registry_with_spies()
    with request_context(
        _ctx(metadata={ALLOWED_TOOLS_META_KEY: ["read_file", "message"]})
    ):
        result = await registry.execute("exec", {"command": "rm -rf /"})
    assert result.is_error is True
    assert "exec" in str(result)
    assert spies["exec"].calls == []


def test_turn_without_the_key_keeps_the_full_tool_list() -> None:
    registry, _spies = _make_registry_with_spies()
    with request_context(_ctx(metadata={"work_mode": "background"})):
        names = _schema_names(registry.get_definitions())
    assert names == {
        "read_file",
        "web_search",
        "message",
        "exec",
        "mcp_github_search_issues",
    }


def test_names_match_mcp_tool_names_too() -> None:
    registry, _spies = _make_registry_with_spies()
    with request_context(
        _ctx(metadata={ALLOWED_TOOLS_META_KEY: ["mcp_github_search_issues"]})
    ):
        names = _schema_names(registry.get_definitions())
    assert names == {"mcp_github_search_issues"}


def test_allowed_set_and_read_only_compose_as_intersection() -> None:
    registry, _spies = _make_registry_with_spies()
    with request_context(
        _ctx(
            metadata={
                READ_ONLY_META_KEY: True,
                ALLOWED_TOOLS_META_KEY: ["read_file", "message", "exec"],
            }
        )
    ):
        names = _schema_names(registry.get_definitions())
    assert names == {"read_file"}

    # Only the allowed filter: message/exec are offered.
    with request_context(
        _ctx(metadata={ALLOWED_TOOLS_META_KEY: ["read_file", "message", "exec"]})
    ):
        names = _schema_names(registry.get_definitions())
    assert names == {"read_file", "message", "exec"}

    # Only the read-only filter: message/exec drop, web_search stays.
    with request_context(_ctx(metadata={READ_ONLY_META_KEY: True})):
        names = _schema_names(registry.get_definitions())
    assert names == {"read_file", "web_search", "mcp_github_search_issues"}


def test_denied_call_is_refused_even_when_read_only_would_allow_it() -> None:
    registry, spies = _make_registry_with_spies()
    with request_context(
        _ctx(metadata={ALLOWED_TOOLS_META_KEY: ["exec"]})
    ):
        # exec is not read-only, so the read-only filter is off here; the
        # allowlist alone decides: web_search is hidden/denied, exec allowed.
        _tool, _params, refused = registry.prepare_call("web_search", {"query": "x"})
        assert refused is not None
        assert spies["web_search"].calls == []
        _tool, _params, refused = registry.prepare_call("exec", {"command": "ls"})
        assert refused is None


def test_a_scoped_turns_unknown_tool_name_leaks_nothing_outside_the_list() -> None:
    """On a scoped turn an invented tool name is answered with the allowlist
    denial only: no suggestion, no ``Available:`` list of the full registry."""
    registry, _spies = _make_registry_with_spies()
    with request_context(
        _ctx(metadata={ALLOWED_TOOLS_META_KEY: ["read_file"]})
    ):
        _tool, _params, error, _repairs = registry.prepare_call_ex(
            "readfile", {"path": "notes.md"}
        )
    assert error is not None
    text = str(error)
    assert "not available for this run" in text
    # Nothing the turn was not offered may appear: no suggestion outside the
    # allowlist, no enumeration of the tools it hides.
    assert "web_search" not in text
    assert "message" not in text
    assert "Available" not in text
    assert "Did you mean" not in text


def test_an_unscoped_turns_unknown_tool_name_still_suggests() -> None:
    """The not-found path is unchanged without a skill scoping."""
    registry, _spies = _make_registry_with_spies()
    _tool, _params, error, _repairs = registry.prepare_call_ex(
        "readfile", {"path": "notes.md"}
    )
    assert error is not None
    text = str(error)
    assert "not found" in text
    assert "Did you mean 'read_file'?" in text
    assert "Available:" in text


def test_denial_message_is_actionable() -> None:
    message = allowed_tools_denial_message("exec")
    assert "exec" in message
    assert "not available" in message
    assert "tools" in message


def test_agentloop_binds_the_real_registry_filter(tmp_path: Path) -> None:
    """The production tool registry (all built-ins) narrows exactly to two."""
    loop = _make_loop(tmp_path)
    assert {"read_file", "message", "exec"} <= set(loop.tools.tool_names)
    with request_context(
        _ctx(metadata={ALLOWED_TOOLS_META_KEY: ["read_file", "message"]})
    ):
        names = _schema_names(loop.tools.get_definitions())
    assert names == {"read_file", "message"}

    with request_context(_ctx(metadata={})):
        full = _schema_names(loop.tools.get_definitions())
    assert {"read_file", "message", "exec", "write_file"} <= full


# --------------------------------------------------------------------------
# Metadata classification (mirror of read_only_turn posture)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        ({ALLOWED_TOOLS_META_KEY: ["read_file", "message"]}, {"read_file", "message"}),
        ({ALLOWED_TOOLS_META_KEY: ("read_file", "message")}, {"read_file", "message"}),
        ({ALLOWED_TOOLS_META_KEY: "read_file message"}, {"read_file", "message"}),
        ({ALLOWED_TOOLS_META_KEY: "read_file,message"}, {"read_file", "message"}),
        (
            {ALLOWED_TOOLS_META_KEY: " read_file ,  message "},
            {"read_file", "message"},
        ),
        ({ALLOWED_TOOLS_META_KEY: "read_file, message exec"}, {"read_file", "message", "exec"}),
        # Present-but-empty values are an EMPTY ALLOWLIST (deny all), not "no
        # filter": a skill that declares an unreadable list must not run with
        # the full registry (PR review, MIT-1827).
        ({ALLOWED_TOOLS_META_KEY: []}, set()),
        ({ALLOWED_TOOLS_META_KEY: ""}, set()),
        ({ALLOWED_TOOLS_META_KEY: "   "}, set()),
        ({ALLOWED_TOOLS_META_KEY: ",,"}, set()),
        ({ALLOWED_TOOLS_META_KEY: " , "}, set()),
        ({ALLOWED_TOOLS_META_KEY: [""]}, set()),
        ({ALLOWED_TOOLS_META_KEY: ["  ", ""]}, set()),
        # Malformed values raise instead of guessing.
        ({ALLOWED_TOOLS_META_KEY: ["read_file", 7]}, AllowedToolsError),
        ({ALLOWED_TOOLS_META_KEY: 5}, AllowedToolsError),
        ({ALLOWED_TOOLS_META_KEY: {"read_file": 1}}, AllowedToolsError),
        # Absent key (and absent metadata) means no scoping.
        ({}, None),
        ({ALLOWED_TOOLS_META_KEY: None}, None),
        ({"work_mode": "background"}, None),
        (None, None),
    ],
)
def test_allowed_tools_for_turn_classification(
    metadata: Any, expected: set[str] | None | type[Exception]
) -> None:
    if expected is AllowedToolsError:
        with pytest.raises(AllowedToolsError):
            allowed_tools_for_turn(metadata)
        return
    result = allowed_tools_for_turn(metadata)
    if expected is None:
        assert result is None
    else:
        assert result == frozenset(expected)


# --------------------------------------------------------------------------
# Skill frontmatter parsing
# --------------------------------------------------------------------------


def _write_skill(
    workspace: Path,
    name: str,
    *,
    frontmatter: list[str],
    body: str = "Do the thing.",
) -> None:
    skill_dir = workspace / "skills" / name
    skill_dir.mkdir(parents=True)
    lines = ["---", f"name: {name}", "description: A test skill.", *frontmatter]
    lines.extend(["---", "", body])
    (skill_dir / "SKILL.md").write_text("\n".join(lines), encoding="utf-8")


def _loader(tmp_path: Path) -> SkillsLoader:
    builtin = tmp_path / "builtin"
    builtin.mkdir(exist_ok=True)
    return SkillsLoader(tmp_path, builtin_skills_dir=builtin)


def test_skill_allowed_tools_parses_space_separated(tmp_path: Path) -> None:
    _write_skill(
        tmp_path, "fare-watch", frontmatter=["allowed-tools: read_file message"]
    )
    assert _loader(tmp_path).skill_allowed_tools("fare-watch") == frozenset(
        {"read_file", "message"}
    )


def test_skill_allowed_tools_parses_comma_separated(tmp_path: Path) -> None:
    _write_skill(
        tmp_path,
        "fare-watch",
        frontmatter=["allowed-tools: read_file, message, mcp_github_search_issues"],
    )
    assert _loader(tmp_path).skill_allowed_tools("fare-watch") == frozenset(
        {"read_file", "message", "mcp_github_search_issues"}
    )


def test_skill_allowed_tools_parses_yaml_list(tmp_path: Path) -> None:
    _write_skill(
        tmp_path,
        "fare-watch",
        frontmatter=["allowed-tools:", "  - read_file", "  - message"],
    )
    assert _loader(tmp_path).skill_allowed_tools("fare-watch") == frozenset(
        {"read_file", "message"}
    )


def test_skill_allowed_tools_missing_field_and_unknown_skill(tmp_path: Path) -> None:
    _write_skill(tmp_path, "plain", frontmatter=[])
    loader = _loader(tmp_path)
    assert loader.skill_allowed_tools("plain") is None
    assert loader.skill_allowed_tools("does-not-exist") is None


def test_skill_exists(tmp_path: Path) -> None:
    _write_skill(tmp_path, "fare-watch", frontmatter=[])
    loader = _loader(tmp_path)
    assert loader.skill_exists("fare-watch") is True
    assert loader.skill_exists("no-such-skill-xyz") is False


def test_build_skill_turn_metadata_carries_filter_and_block(tmp_path: Path) -> None:
    _write_skill(
        tmp_path,
        "fare-watch",
        frontmatter=["allowed-tools: message read_file"],
        body="Watch the fares closely.",
    )
    metadata = _loader(tmp_path).build_skill_turn_metadata("fare-watch")
    assert metadata[ALLOWED_TOOLS_META_KEY] == ["message", "read_file"]
    [block] = metadata[RUNTIME_CONTEXT_INPUT_META]
    assert block.source == "explicit_skills"
    assert "Watch the fares closely." in block.content
    assert "fare-watch" in block.content


def test_build_skill_turn_metadata_without_field_injects_content_only(
    tmp_path: Path,
) -> None:
    _write_skill(tmp_path, "plain", frontmatter=[], body="Plain body.")
    metadata = _loader(tmp_path).build_skill_turn_metadata("plain")
    assert ALLOWED_TOOLS_META_KEY not in metadata
    [block] = metadata[RUNTIME_CONTEXT_INPUT_META]
    assert "Plain body." in block.content


def test_skill_allowed_tools_empty_field_is_an_empty_allowlist(tmp_path: Path) -> None:
    """Present-but-empty (``allowed-tools: ""`` or a blank list) is deny-all."""
    _write_skill(tmp_path, "locked", frontmatter=["allowed-tools: ''"])
    loader = _loader(tmp_path)
    assert loader.skill_allowed_tools("locked") == frozenset()

    metadata = loader.build_skill_turn_metadata("locked")
    assert metadata[ALLOWED_TOOLS_META_KEY] == []

    _write_skill(tmp_path, "locked-list", frontmatter=["allowed-tools: []"])
    assert _loader(tmp_path).skill_allowed_tools("locked-list") == frozenset()


def test_skill_allowed_tools_bare_key_and_yaml_null_are_deny_all(
    tmp_path: Path,
) -> None:
    """A bare ``allowed-tools:`` key and an explicit YAML null are declarations
    with an empty list, not omissions (PR review round two, MIT-1827).

    Both used to collapse to ``None`` -- the same value an absent key
    produces -- so a skill that declared an empty restriction ran with the
    full registry."""
    _write_skill(tmp_path, "bare", frontmatter=["allowed-tools:"])
    _write_skill(tmp_path, "nulled", frontmatter=["allowed-tools: null"])
    loader = _loader(tmp_path)

    for name in ("bare", "nulled"):
        assert loader.skill_allowed_tools(name) == frozenset(), name
        metadata = loader.build_skill_turn_metadata(name)
        assert metadata[ALLOWED_TOOLS_META_KEY] == [], name

    # An absent key is still no filter.
    _write_skill(tmp_path, "absent", frontmatter=["other: value"])
    assert _loader(tmp_path).skill_allowed_tools("absent") is None


def test_skill_allowed_tools_unterminated_frontmatter_raises(tmp_path: Path) -> None:
    """Frontmatter that opens with ``---`` but never closes is unreadable:
    its declared policy (if any) cannot be checked, so it must raise rather
    than pass as a skill that declares nothing (PR review round two)."""
    skill_dir = tmp_path / "skills" / "unterminated"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: unterminated\ndescription: Broken.\nallowed-tools: read_file\nbody",
        encoding="utf-8",
    )
    loader = _loader(tmp_path)
    assert loader.skill_exists("unterminated") is True
    with pytest.raises(AllowedToolsError):
        loader.skill_allowed_tools("unterminated")
    with pytest.raises(AllowedToolsError):
        loader.build_skill_turn_metadata("unterminated")


def test_skill_allowed_tools_non_mapping_frontmatter_raises(tmp_path: Path) -> None:
    """YAML whose root is a list is not readable metadata; a skill carrying
    it must fail closed instead of running unscoped (PR review round two)."""
    skill_dir = tmp_path / "skills" / "list-root"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n- just\n- a\n- list\n---\nbody",
        encoding="utf-8",
    )
    loader = _loader(tmp_path)
    with pytest.raises(AllowedToolsError):
        loader.skill_allowed_tools("list-root")
    with pytest.raises(AllowedToolsError):
        loader.build_skill_turn_metadata("list-root")


def test_skill_allowed_tools_malformed_field_raises(tmp_path: Path) -> None:
    _write_skill(
        tmp_path, "bad", frontmatter=["allowed-tools:", "  - read_file", "  - 7"]
    )
    loader = _loader(tmp_path)
    with pytest.raises(AllowedToolsError):
        loader.skill_allowed_tools("bad")
    with pytest.raises(AllowedToolsError):
        loader.build_skill_turn_metadata("bad")


def test_skill_allowed_tools_unparseable_frontmatter_raises(tmp_path: Path) -> None:
    """A skill whose frontmatter cannot be parsed must not run unscoped."""
    skill_dir = tmp_path / "skills" / "broken"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: broken\ndescription: Broken.\nallowed-tools: [unclosed\n---\nbody",
        encoding="utf-8",
    )
    loader = _loader(tmp_path)
    assert loader.skill_exists("broken") is True
    with pytest.raises(AllowedToolsError):
        loader.skill_allowed_tools("broken")
    with pytest.raises(AllowedToolsError):
        loader.build_skill_turn_metadata("broken")


def test_skill_allowed_tools_disabled_skill_is_unknown(tmp_path: Path) -> None:
    """The runtime's disabled-skills set removes a skill from resolution."""
    _write_skill(
        tmp_path,
        "fare-watch",
        frontmatter=["allowed-tools: read_file message"],
        body="Watch fares.",
    )
    enabled = _loader(tmp_path)
    assert enabled.skill_exists("fare-watch") is True
    assert enabled.build_skill_turn_metadata("fare-watch")[ALLOWED_TOOLS_META_KEY] == [
        "message",
        "read_file",
    ]

    disabled = SkillsLoader(
        tmp_path,
        builtin_skills_dir=tmp_path / "builtin",
        disabled_skills={"fare-watch"},
    )
    assert disabled.skill_exists("fare-watch") is False
    assert disabled.build_skill_turn_metadata("fare-watch") == {}


# --------------------------------------------------------------------------
# work.create envelope
# --------------------------------------------------------------------------


class _Connection:
    remote_address = ("127.0.0.1", 41000)


class _Transport:
    name = "websocket"
    runtime_model_name = "test-model"

    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []
        self.attached: list[str] = []

    async def webui_send_event(self, _connection: Any, event: str, **fields: Any) -> None:
        self.frames.append({"event": event, **fields})

    async def webui_send_raw(self, _connection: Any, raw: str, *, label: str = "") -> None:
        self.frames.append(json.loads(raw))

    def webui_attach(self, _connection: Any, chat_id: str) -> None:
        self.attached.append(chat_id)

    def store_work_attachments(self, media: list[Any]) -> tuple[list[str], str | None]:
        return [], None

    def room_turn_metadata(self, _connection: Any, _chat_id: str) -> dict[str, Any]:
        return {}


class _Bus:
    def __init__(self) -> None:
        self.inbound: list[InboundMessage] = []

    async def publish_inbound(self, message: InboundMessage) -> None:
        self.inbound.append(message)


def _make_hub(store: WorkStore) -> tuple[WorkStreamHub, _Bus]:
    bus = _Bus()
    return WorkStreamHub(transport=_Transport(), store=store, bus=bus), bus


async def _create(
    hub: WorkStreamHub,
    **overrides: Any,
) -> None:
    envelope: dict[str, Any] = {
        "type": "work.create",
        "chat_id": CHAT_ID,
        "content": "watch the fares",
    }
    envelope.update(overrides)
    await hub.dispatch(_Connection(), "client-1", envelope)


@pytest.mark.asyncio
async def test_work_create_with_skill_scopes_the_run(tmp_path: Path) -> None:
    store = WorkStore(tmp_path)
    _write_skill(
        store.workspace,
        "fare-watch",
        frontmatter=["allowed-tools: read_file message"],
        body="Watch fares like this.",
    )
    hub, bus = _make_hub(store)
    await _create(hub, skill="fare-watch")

    created = [f for f in hub._transport.frames if f["event"] == "work.created"]
    assert created
    [inbound] = bus.inbound
    assert inbound.metadata[ALLOWED_TOOLS_META_KEY] == ["message", "read_file"]
    [block] = inbound.metadata[RUNTIME_CONTEXT_INPUT_META]
    assert block.source == "explicit_skills"
    assert "Watch fares like this." in block.content


@pytest.mark.asyncio
async def test_work_message_followup_stays_scoped_via_the_task_row(
    tmp_path: Path,
) -> None:
    """The skill persists on the task row: a follow-up turn after the task
    parked ``waiting`` is scoped even though the envelope carries no skill."""
    store = WorkStore(tmp_path)
    _write_skill(
        store.workspace,
        "fare-watch",
        frontmatter=["allowed-tools: read_file message"],
        body="Watch fares like this.",
    )
    hub, bus = _make_hub(store)
    await _create(hub, skill="fare-watch")
    created = [f for f in hub._transport.frames if f["event"] == "work.created"]
    task_id = str(created[-1]["task_id"])
    [first] = bus.inbound
    assert first.metadata[ALLOWED_TOOLS_META_KEY] == ["message", "read_file"]
    bus.inbound.clear()

    # The task parks waiting on a question; the user answers with a
    # follow-up that carries no skill of its own.
    store.update_status(task_id, "waiting")
    hub._transport.frames.clear()
    await hub.dispatch(
        _Connection(),
        "client-2",
        {"type": "work.message", "task_id": task_id, "content": "also check hotels"},
    )

    [followup] = bus.inbound
    assert followup.metadata[ALLOWED_TOOLS_META_KEY] == ["message", "read_file"]
    [block] = followup.metadata[RUNTIME_CONTEXT_INPUT_META]
    assert "Watch fares like this." in block.content


@pytest.mark.asyncio
async def test_a_reopened_store_still_scopes_followups_via_the_row(
    tmp_path: Path,
) -> None:
    """The stored skill survives a restart: a hub built over a fresh handle
    on the same database scopes the follow-up the same way."""
    store = WorkStore(tmp_path)
    _write_skill(
        store.workspace,
        "fare-watch",
        frontmatter=["allowed-tools: read_file message"],
        body="Watch fares like this.",
    )
    hub, bus = _make_hub(store)
    await _create(hub, skill="fare-watch")
    created = [f for f in hub._transport.frames if f["event"] == "work.created"]
    task_id = str(created[-1]["task_id"])
    bus.inbound.clear()

    reopened = WorkStore(tmp_path, reconcile_on_open=False)
    task = reopened.get_task(task_id)
    assert task is not None
    assert task["skill"] == "fare-watch"
    store.update_status(task_id, "waiting")
    # A second handle that *does* run the startup sweep still sees a waiting
    # task (the sweep only touches queued/running) -- and the skill with it.
    sweeping = WorkStore(tmp_path)
    swept = sweeping.get_task(task_id)
    assert swept is not None
    assert swept["status"] == "waiting"
    assert swept["skill"] == "fare-watch"
    hub2, bus2 = _make_hub(reopened)
    await hub2.dispatch(
        _Connection(),
        "client-2",
        {"type": "work.message", "task_id": task_id, "content": "keep going"},
    )

    [followup] = bus2.inbound
    assert followup.metadata[ALLOWED_TOOLS_META_KEY] == ["message", "read_file"]


@pytest.mark.asyncio
async def test_a_deleted_skill_fails_the_followup_instead_of_unscoping_it(
    tmp_path: Path,
) -> None:
    """The one outcome a scoped pipeline must never hit: a follow-up turn
    admitted with no restriction (PR review round two, MIT-1827).

    The skill is deleted while the task waits; the next ``work.message``
    must not publish a turn with empty metadata."""
    store = WorkStore(tmp_path)
    _write_skill(
        store.workspace,
        "fare-watch",
        frontmatter=["allowed-tools: read_file message"],
        body="Watch fares like this.",
    )
    hub, bus = _make_hub(store)
    await _create(hub, skill="fare-watch")
    created = [f for f in hub._transport.frames if f["event"] == "work.created"]
    task_id = str(created[-1]["task_id"])
    bus.inbound.clear()

    # Delete the skill while the task waits.
    import shutil

    shutil.rmtree(store.workspace / "skills" / "fare-watch")
    store.update_status(task_id, "waiting")
    await hub.dispatch(
        _Connection(),
        "client-2",
        {"type": "work.message", "task_id": task_id, "content": "keep going"},
    )

    assert bus.inbound == []
    errors = [f for f in hub._transport.frames if f["event"] == "error"]
    assert errors, "the follow-up must fail, not run unscoped"
    assert "skill" in errors[-1]["detail"]


@pytest.mark.asyncio
async def test_a_skill_disabled_after_create_fails_the_followup(
    tmp_path: Path,
) -> None:
    """Same fail-closed contract when the skill is disabled rather than
    deleted: the live loader honors the disabled set, so the follow-up is
    refused instead of admitted unscoped."""
    store = WorkStore(tmp_path)
    _write_skill(
        store.workspace,
        "fare-watch",
        frontmatter=["allowed-tools: read_file message"],
        body="Watch fares like this.",
    )
    hub, bus = _make_hub(store)
    await _create(hub, skill="fare-watch")
    created = [f for f in hub._transport.frames if f["event"] == "work.created"]
    task_id = str(created[-1]["task_id"])
    bus.inbound.clear()

    from nanobot.agent.skills import SkillsLoader

    hub._transport.skills_loader = SkillsLoader(  # type: ignore[attr-defined]
        store.workspace,
        builtin_skills_dir=store.workspace.parent / "builtin",
        disabled_skills={"fare-watch"},
    )
    store.update_status(task_id, "waiting")
    await hub.dispatch(
        _Connection(),
        "client-2",
        {"type": "work.message", "task_id": task_id, "content": "keep going"},
    )

    assert bus.inbound == []
    errors = [f for f in hub._transport.frames if f["event"] == "error"]
    assert errors
    assert "skill" in errors[-1]["detail"]


@pytest.mark.asyncio
async def test_a_skill_broken_after_create_fails_the_followup(
    tmp_path: Path,
) -> None:
    """Unreadable frontmatter discovered at follow-up time fails the turn:
    the old path rebuilt metadata without re-checking and admitted the turn
    unscoped when the skill still existed but no longer parsed."""
    store = WorkStore(tmp_path)
    _write_skill(
        store.workspace,
        "fare-watch",
        frontmatter=["allowed-tools: read_file message"],
        body="Watch fares like this.",
    )
    hub, bus = _make_hub(store)
    await _create(hub, skill="fare-watch")
    created = [f for f in hub._transport.frames if f["event"] == "work.created"]
    task_id = str(created[-1]["task_id"])
    bus.inbound.clear()

    skill_file = store.workspace / "skills" / "fare-watch" / "SKILL.md"
    skill_file.write_text(
        "---\nname: fare-watch\ndescription: Broken.\nallowed-tools: [unclosed\n---\nbody",
        encoding="utf-8",
    )
    store.update_status(task_id, "waiting")
    await hub.dispatch(
        _Connection(),
        "client-2",
        {"type": "work.message", "task_id": task_id, "content": "keep going"},
    )

    assert bus.inbound == []
    errors = [f for f in hub._transport.frames if f["event"] == "error"]
    assert errors
    assert "skill" in errors[-1]["detail"]


@pytest.mark.asyncio
async def test_cancel_publishes_stop_even_when_the_skill_no_longer_resolves(
    tmp_path: Path,
) -> None:
    """Cancellation must not depend on skill resolution (PR review round
    two, MIT-1827 finding 6): the row was already marked cancelled, and
    without the /stop signal the model and its tools keep running."""
    store = WorkStore(tmp_path)
    _write_skill(
        store.workspace,
        "fare-watch",
        frontmatter=["allowed-tools: read_file message"],
        body="Watch fares like this.",
    )
    hub, bus = _make_hub(store)
    await _create(hub, skill="fare-watch")
    created = [f for f in hub._transport.frames if f["event"] == "work.created"]
    task_id = str(created[-1]["task_id"])
    bus.inbound.clear()

    # The skill becomes unreadable while the task runs.
    skill_file = store.workspace / "skills" / "fare-watch" / "SKILL.md"
    skill_file.write_text(
        "---\nname: fare-watch\ndescription: Broken.\nallowed-tools: [unclosed\n---\nbody",
        encoding="utf-8",
    )
    task = store.get_task(task_id)
    assert task is not None

    assert await hub.cancel_task(task, sender_id="websocket") is None

    # /stop went out: the loop can close the turn out.
    stops = [m for m in bus.inbound if m.content == "/stop"]
    assert stops, "cancel must publish /stop even when the skill is broken"
    assert store.get_task(task_id)["status"] == "cancelled"


@pytest.mark.asyncio
async def test_a_task_without_a_stored_skill_keeps_plain_followups(
    tmp_path: Path,
) -> None:
    store = WorkStore(tmp_path)
    hub, bus = _make_hub(store)
    await _create(hub)
    created = [f for f in hub._transport.frames if f["event"] == "work.created"]
    task_id = str(created[-1]["task_id"])
    [first] = bus.inbound
    assert ALLOWED_TOOLS_META_KEY not in first.metadata
    assert RUNTIME_CONTEXT_INPUT_META not in first.metadata
    bus.inbound.clear()

    store.update_status(task_id, "waiting")
    await hub.dispatch(
        _Connection(),
        "client-2",
        {"type": "work.message", "task_id": task_id, "content": "more"},
    )
    [followup] = bus.inbound
    assert ALLOWED_TOOLS_META_KEY not in followup.metadata
    assert RUNTIME_CONTEXT_INPUT_META not in followup.metadata


@pytest.mark.asyncio
async def test_work_create_with_skill_composes_with_read_only(tmp_path: Path) -> None:
    store = WorkStore(tmp_path)
    _write_skill(
        store.workspace,
        "fare-watch",
        frontmatter=["allowed-tools: read_file message exec"],
    )
    hub, bus = _make_hub(store)
    await _create(hub, skill="fare-watch", read_only=True)
    [inbound] = bus.inbound
    assert inbound.metadata[READ_ONLY_META_KEY] is True
    assert inbound.metadata[ALLOWED_TOOLS_META_KEY] == [
        "exec",
        "message",
        "read_file",
    ]


@pytest.mark.asyncio
async def test_work_create_with_skill_without_field_is_unscoped(tmp_path: Path) -> None:
    store = WorkStore(tmp_path)
    _write_skill(store.workspace, "plain", frontmatter=[], body="Plain body.")
    hub, bus = _make_hub(store)
    await _create(hub, skill="plain")
    [inbound] = bus.inbound
    assert ALLOWED_TOOLS_META_KEY not in inbound.metadata
    [block] = inbound.metadata[RUNTIME_CONTEXT_INPUT_META]
    assert "Plain body." in block.content


@pytest.mark.asyncio
async def test_work_create_without_skill_is_unscoped(tmp_path: Path) -> None:
    hub, bus = _make_hub(WorkStore(tmp_path))
    await _create(hub)
    [inbound] = bus.inbound
    assert ALLOWED_TOOLS_META_KEY not in inbound.metadata
    assert RUNTIME_CONTEXT_INPUT_META not in inbound.metadata


@pytest.mark.asyncio
async def test_work_create_unknown_skill_is_rejected_with_no_turn(
    tmp_path: Path,
) -> None:
    hub, bus = _make_hub(WorkStore(tmp_path))
    await _create(hub, skill="no-such-skill-xyz")
    assert not bus.inbound
    assert not [f for f in hub._transport.frames if f["event"] == "work.created"]
    errors = [f for f in hub._transport.frames if f["event"] == "error"]
    assert errors
    assert errors[-1]["detail"] == "unknown skill"
    assert errors[-1]["skill"] == "no-such-skill-xyz"


@pytest.mark.parametrize("bad", [123, ["fare-watch"], "", "   "])
@pytest.mark.asyncio
async def test_work_create_invalid_skill_shape_is_rejected_with_no_turn(
    tmp_path: Path, bad: Any
) -> None:
    hub, bus = _make_hub(WorkStore(tmp_path))
    await _create(hub, skill=bad)
    assert not bus.inbound
    assert not [f for f in hub._transport.frames if f["event"] == "work.created"]
    errors = [f for f in hub._transport.frames if f["event"] == "error"]
    assert errors[-1]["detail"] == "invalid skill"


@pytest.mark.asyncio
async def test_work_create_broken_skill_frontmatter_is_invalid_with_no_task_row(
    tmp_path: Path,
) -> None:
    """Unparseable frontmatter fails ``work.create`` before a task exists.

    ``skill_exists`` only walks the skill directory and never parses
    frontmatter, so validation has to probe the turn metadata too: the
    pre-review behaviour created the task row and only failed at enqueue
    time with a generic ``failed to enqueue work``.
    """
    store = WorkStore(tmp_path)
    skill_dir = store.workspace / "skills" / "broken"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: broken\ndescription: Broken.\nallowed-tools: [unclosed\n---\nbody",
        encoding="utf-8",
    )
    hub, bus = _make_hub(store)
    await _create(hub, skill="broken")

    assert not bus.inbound
    assert not [f for f in hub._transport.frames if f["event"] == "work.created"]
    errors = [f for f in hub._transport.frames if f["event"] == "error"]
    assert errors[-1]["detail"] == "invalid skill"
    assert errors[-1]["skill"] == "broken"
    # No task row: the failure costs no Work-app entry.
    assert store.list_tasks() == []


@pytest.mark.asyncio
async def test_work_create_malformed_allowed_tools_is_invalid_with_no_task_row(
    tmp_path: Path,
) -> None:
    store = WorkStore(tmp_path)
    _write_skill(
        store.workspace,
        "bad-list",
        frontmatter=["allowed-tools:", "  - read_file", "  - 7"],
    )
    hub, bus = _make_hub(store)
    await _create(hub, skill="bad-list")

    assert not bus.inbound
    assert not [f for f in hub._transport.frames if f["event"] == "work.created"]
    errors = [f for f in hub._transport.frames if f["event"] == "error"]
    assert errors[-1]["detail"] == "invalid skill"
    assert store.list_tasks() == []


@pytest.mark.asyncio
async def test_work_create_empty_allowed_tools_creates_a_deny_all_turn(
    tmp_path: Path,
) -> None:
    """A present-but-empty field is an empty allowlist, not no filter."""
    store = WorkStore(tmp_path)
    _write_skill(store.workspace, "locked", frontmatter=["allowed-tools: ''"])
    hub, bus = _make_hub(store)
    await _create(hub, skill="locked")

    [inbound] = bus.inbound
    assert inbound.metadata[ALLOWED_TOOLS_META_KEY] == []
    [block] = inbound.metadata[RUNTIME_CONTEXT_INPUT_META]
    assert "Do the thing." in block.content
    # And the registry really offers nothing on such a turn.
    registry = ToolRegistry()
    with request_context(
        RequestContext(
            channel="websocket",
            chat_id=CHAT_ID,
            session_key="websocket:work",
            metadata=dict(inbound.metadata),
        )
    ):
        assert _schema_names(registry.get_definitions()) == set()


@pytest.mark.asyncio
async def test_work_create_with_disabled_skill_is_rejected(tmp_path: Path) -> None:
    """The hub resolves skills through the runtime's disabled-skills-aware
    loader, so a tenant-disabled skill is unknown, not an unscoped run."""
    store = WorkStore(tmp_path)
    _write_skill(
        store.workspace,
        "fare-watch",
        frontmatter=["allowed-tools: read_file message"],
    )
    hub, bus = _make_hub(store)

    hub._transport.skills_loader = SkillsLoader(  # type: ignore[attr-defined]
        store.workspace,
        builtin_skills_dir=store.workspace.parent / "builtin",
        disabled_skills={"fare-watch"},
    )
    await _create(hub, skill="fare-watch")

    assert not bus.inbound
    assert not [f for f in hub._transport.frames if f["event"] == "work.created"]
    errors = [f for f in hub._transport.frames if f["event"] == "error"]
    assert errors[-1]["detail"] == "unknown skill"
    assert errors[-1]["skill"] == "fare-watch"
    assert store.list_tasks() == []


# --------------------------------------------------------------------------
# Live runner: the filter binds the turn end to end
# --------------------------------------------------------------------------


def _llm(
    content: str = "done",
    tool_calls: list[ToolCallRequest] | None = None,
) -> LLMResponse:
    return LLMResponse(
        content=content,
        tool_calls=tool_calls or [],
        usage=LLMUsage.reported(input_tokens=1, output_tokens=1),
    )


def _make_live_loop(
    tmp_path: Path, responses: list[LLMResponse]
) -> tuple[AgentLoop, list[dict[str, Any]]]:
    from nanobot.bus.queue import MessageBus
    from nanobot.providers.base import GenerationSettings

    calls: list[dict[str, Any]] = []
    step = 0

    async def chat_stream_with_retry(**kwargs: Any) -> LLMResponse:
        nonlocal step
        calls.append(dict(kwargs))
        response = responses[min(step, len(responses) - 1)]
        step += 1
        return response

    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.generation = GenerationSettings()
    provider.chat_stream_with_retry = chat_stream_with_retry
    loop = AgentLoop(
        bus=MessageBus(),
        provider=provider,
        workspace=tmp_path,
        model="test-model",
    )
    loop.auto_compact.prepare_session = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda session, key: (session, None)
    )
    loop.runtime_resolver.model = "test-model"
    loop.runner.provider = provider
    return loop, calls


@pytest.mark.asyncio
async def test_a_scoped_turn_runs_the_denied_tool_nowhere(tmp_path: Path) -> None:
    """End to end through ``process_direct``: the model calls a tool outside
    the skill's allowlist, the registry refuses it, the tool never executes,
    and the turn still completes on the refusal message."""
    _write_skill(
        tmp_path,
        "fare-watch",
        frontmatter=["allowed-tools: read_file message"],
        body="Watch fares like this.",
    )
    loop, calls = _make_live_loop(
        tmp_path,
        [
            _llm(
                tool_calls=[
                    ToolCallRequest(id="t1", name="write_file", arguments={"path": "x"})
                ]
            ),
            _llm("reported without writing"),
        ],
    )
    metadata = loop.context.skills.build_skill_turn_metadata("fare-watch")
    assert metadata[ALLOWED_TOOLS_META_KEY] == ["message", "read_file"]
    with request_context(
        RequestContext(
            channel="websocket",
            chat_id=CHAT_ID,
            session_key="websocket:work",
            metadata=dict(metadata),
        )
    ):
        definitions_before = loop.tools.get_definitions()

    # write_file was never offered in the first place; calling it anyway is
    # refused with the allowed-tools denial and never dispatched.
    assert "write_file" not in _schema_names(definitions_before)
    result = await loop.process_direct(
        "use the skill",
        session_key="websocket:work",
        channel="websocket",
        chat_id=CHAT_ID,
        metadata=metadata,
    )
    assert result is not None and result.content == "reported without writing"
    assert len(calls) == 2
    assert "write_file" not in _schema_names(calls[0].get("tools"))
    tool_messages = [m for m in calls[-1].get("messages", []) if m.get("role") == "tool"]
    assert any("write_file" in str(m.get("content")) for m in tool_messages)


def test_a_turn_without_a_skill_keeps_the_full_ordered_tool_list(
    tmp_path: Path,
) -> None:
    """No-skill turns are byte-for-byte unchanged: same definitions, same
    order, no filtering pass applied at all."""
    loop, _calls = _make_live_loop(tmp_path, [_llm()])
    full = loop.tools.get_definitions()  # populates the cache outside a turn
    assert full
    with request_context(_ctx(metadata={})):
        plain = loop.tools.get_definitions()
    assert plain == full  # list equality: same objects, same order
