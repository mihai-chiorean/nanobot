"""The turn-authority value (MIT-1827 step 1, docs/design/turn-authority.md §1).

Properties are checked exhaustively over a small universe of authorities
rather than sampled, so every pair and triple is covered.
"""

from __future__ import annotations

import itertools
from typing import Any

import pytest

from nanobot.agent.tools.allowed_tools import allowed_tools_denial_message
from nanobot.agent.tools.read_only import read_only_denial_message
from nanobot.agent.turn_authority import (
    HOSTED_DENIED,
    MINTING_MCP_ORIGINAL_NAMES,
    MINTING_TOOLS,
    STORED_VERSION,
    TURN_GRANT_METADATA_KEY,
    UNRESTRICTED,
    AuthorityRefused,
    TurnAuthority,
    TurnGrant,
    from_stored,
    parse_turn_grant,
)

_TOOL_SETS: list[frozenset[str] | None] = [
    None,
    frozenset(),
    frozenset({"read_file"}),
    frozenset({"read_file", "exec"}),
    frozenset({"exec", "web_search"}),
]
_SKILLS: list[str | None] = [None, "fare-watch"]

UNIVERSE: list[TurnAuthority] = [
    TurnAuthority(tools=tools, read_only=read_only, skill=skill, hosted_denied=hosted)
    if (tools, read_only, skill, hosted) != (None, False, None, False)
    else UNRESTRICTED
    for tools, read_only, skill, hosted in itertools.product(
        _TOOL_SETS, (False, True), _SKILLS, (False, True)
    )
]
NAMES = ["read_file", "exec", "web_search", "message", "send_session_message"]


def _allowed_names(authority: TurnAuthority, *, read_only_tools: frozenset[str]) -> set[str]:
    return {name for name in NAMES if authority.allows(name, name in read_only_tools)}


def _at_most(narrow: TurnAuthority, wide: TurnAuthority) -> bool:
    """``narrow`` admits nothing ``wide`` refuses, for every read-only labelling."""
    for read_only_tools in (frozenset(), frozenset({"read_file", "web_search"}), frozenset(NAMES)):
        if not _allowed_names(narrow, read_only_tools=read_only_tools) <= _allowed_names(
            wide, read_only_tools=read_only_tools
        ):
            return False
    hosted = [{"type": "web_search"}, {"type": "x_search"}]
    narrow_hosted = narrow.filter_provider_tools(hosted) or []
    wide_hosted = wide.filter_provider_tools(hosted) or []
    return all(entry in wide_hosted for entry in narrow_hosted)


def _pairs():
    for left, right in itertools.product(UNIVERSE, repeat=2):
        if left.skill is not None and right.skill is not None and left.skill != right.skill:
            continue
        yield left, right


# -- intersect --------------------------------------------------------------


def test_intersect_is_commutative() -> None:
    for left, right in _pairs():
        assert left.intersect(right) == right.intersect(left), (left, right)


def _outcome(compute: Any) -> TurnAuthority | str:
    try:
        return compute()
    except AuthorityRefused:
        return "refused"


def test_intersect_is_associative() -> None:
    for a, b, c in itertools.product(UNIVERSE, repeat=3):
        left = _outcome(lambda: a.intersect(b).intersect(c))
        right = _outcome(lambda: a.intersect(b.intersect(c)))
        assert left == right, (a, b, c)


def test_intersect_is_idempotent() -> None:
    for authority in UNIVERSE:
        assert authority.intersect(authority) == authority


def test_intersect_is_never_wider_than_either_input() -> None:
    for left, right in _pairs():
        combined = left.intersect(right)
        assert _at_most(combined, left), (left, right, combined)
        assert _at_most(combined, right), (left, right, combined)


def test_unrestricted_is_the_identity_and_returns_the_same_object() -> None:
    for authority in UNIVERSE:
        assert UNRESTRICTED.intersect(authority) is authority
        assert authority.intersect(UNRESTRICTED) is authority
    assert UNRESTRICTED.intersect(UNRESTRICTED) is UNRESTRICTED


def test_different_skills_refuse() -> None:
    with pytest.raises(AuthorityRefused):
        TurnAuthority(skill="a").intersect(TurnAuthority(skill="b"))
    assert TurnAuthority(skill="a").intersect(TurnAuthority(skill="a")).skill == "a"
    assert TurnAuthority(skill="a").intersect(TurnAuthority(read_only=True)).skill == "a"


def test_read_only_ors_and_tools_intersect() -> None:
    combined = TurnAuthority(tools=frozenset({"a", "b"})).intersect(
        TurnAuthority(tools=frozenset({"b", "c"}), read_only=True)
    )
    assert combined.tools == frozenset({"b"})
    assert combined.read_only is True
    assert TurnAuthority(read_only=False).intersect(TurnAuthority(read_only=True)).read_only


def test_origin_task_id_is_provenance_only() -> None:
    tagged = TurnAuthority(read_only=True, origin_task_id="task-1")
    assert tagged == TurnAuthority(read_only=True)
    assert tagged.intersect(TurnAuthority(tools=frozenset({"x"}))).origin_task_id == "task-1"


# -- registry checks ----------------------------------------------------------


def test_unrestricted_allows_everything_including_minting_tools() -> None:
    for name in [*NAMES, *MINTING_TOOLS]:
        assert UNRESTRICTED.denial(name, False) is None


@pytest.mark.parametrize("name", sorted(MINTING_TOOLS))
def test_minting_tools_are_denied_on_any_restricted_turn_even_when_listed(name: str) -> None:
    for authority in (
        TurnAuthority(tools=frozenset({name})),
        TurnAuthority(skill="fare-watch"),
        TurnAuthority(read_only=True),
    ):
        assert not authority.allows(name, True), authority


def test_minting_mcp_tools_match_by_original_name() -> None:
    authority = TurnAuthority(tools=frozenset({"mcp_work_work_schedule_create"}))
    for original in MINTING_MCP_ORIGINAL_NAMES:
        assert not authority.allows("mcp_work_work_schedule_create", True, original)
    assert authority.allows("mcp_work_work_schedule_create", True, "work_schedule_list")


def test_denial_texts() -> None:
    assert TurnAuthority(tools=frozenset({"read_file"})).denial("exec", False) == (
        allowed_tools_denial_message("exec")
    )
    assert TurnAuthority(read_only=True).denial("exec", False) == read_only_denial_message("exec")
    assert TurnAuthority(read_only=True).denial("read_file", True) is None


def test_filter_definitions_returns_the_same_list_when_unrestricted() -> None:
    definitions = [{"type": "function", "function": {"name": "exec"}}]
    assert (
        UNRESTRICTED.filter_definitions(definitions, tool_is_read_only=lambda _name: False)
        is definitions
    )


def test_filter_definitions_applies_list_read_only_and_minting() -> None:
    definitions = [
        {"type": "function", "function": {"name": name}}
        for name in ("cron", "exec", "read_file", "send_session_message")
    ]
    kept = TurnAuthority(tools=frozenset({"cron", "exec", "read_file"})).filter_definitions(
        definitions, tool_is_read_only=lambda name: name == "read_file"
    )
    assert [entry["function"]["name"] for entry in kept] == ["exec", "read_file"]
    kept = TurnAuthority(read_only=True).filter_definitions(
        definitions, tool_is_read_only=lambda name: name == "read_file"
    )
    assert [entry["function"]["name"] for entry in kept] == ["read_file"]


# -- provider tool lists ------------------------------------------------------

_CHAT_FN = {"type": "function", "function": {"name": "read_file", "parameters": {}}}
_RESPONSES_FN = {"type": "function", "name": "exec", "parameters": {}}
_MINTING_FN = {"type": "function", "function": {"name": "send_session_message"}}
_BEDROCK_FN = {"toolSpec": {"name": "read_file", "inputSchema": {"json": {}}}}
_BEDROCK_PLACEHOLDER = {"toolSpec": {"name": "nanobot_noop", "inputSchema": {"json": {}}}}
_HOSTED_SEARCH = {"type": "web_search"}
_HOSTED_CODE = {"type": "code_interpreter", "container": {"type": "auto"}}
_ODD = {"something": "else"}


def test_filter_provider_tools_returns_the_same_object_when_unrestricted() -> None:
    tools: list[dict[str, Any]] = [_CHAT_FN, _HOSTED_SEARCH, _ODD]
    assert UNRESTRICTED.filter_provider_tools(tools) is tools
    assert UNRESTRICTED.filter_provider_tools(None) is None


def test_hosted_denied_keeps_call_site_functions_and_drops_every_hosted_tool() -> None:
    tools = [_CHAT_FN, _HOSTED_SEARCH, _RESPONSES_FN, _HOSTED_CODE, _ODD]
    assert HOSTED_DENIED.filter_provider_tools(tools) == [_CHAT_FN, _RESPONSES_FN]


def test_allowlist_names_hosted_tools_by_type() -> None:
    authority = TurnAuthority(tools=frozenset({"read_file", "web_search"}))
    tools = [_CHAT_FN, _RESPONSES_FN, _HOSTED_SEARCH, _HOSTED_CODE, _MINTING_FN]
    assert authority.filter_provider_tools(tools) == [_CHAT_FN, _HOSTED_SEARCH]


def test_read_only_drops_hosted_tools_and_keeps_registry_functions() -> None:
    authority = TurnAuthority(read_only=True)
    assert authority.filter_provider_tools([_CHAT_FN, _HOSTED_SEARCH]) == [_CHAT_FN]


def test_minting_functions_never_reach_a_restricted_provider_call() -> None:
    authority = TurnAuthority(tools=frozenset({"send_session_message"}))
    assert authority.filter_provider_tools([_MINTING_FN]) == []


def test_bedrock_shapes_and_the_kept_placeholder() -> None:
    authority = TurnAuthority(tools=frozenset())
    tools = [_BEDROCK_FN, _BEDROCK_PLACEHOLDER]
    assert authority.filter_provider_tools(tools, keep_names=frozenset({"nanobot_noop"})) == [
        _BEDROCK_PLACEHOLDER
    ]
    assert TurnAuthority(tools=frozenset({"read_file"})).filter_provider_tools(tools) == [
        _BEDROCK_FN
    ]


def test_for_auxiliary() -> None:
    assert UNRESTRICTED.for_auxiliary() is UNRESTRICTED
    for authority in UNIVERSE:
        if not authority.is_unrestricted:
            assert authority.for_auxiliary() is HOSTED_DENIED


# -- stored form -------------------------------------------------------------


def test_round_trip() -> None:
    for authority in UNIVERSE:
        if authority.hosted_denied:
            with pytest.raises(ValueError):
                authority.to_stored()
            continue
        tagged = TurnAuthority(
            tools=authority.tools,
            read_only=authority.read_only,
            skill=authority.skill,
            origin_task_id="task-7",
        )
        for value in (authority, tagged):
            restored = from_stored(value.to_stored())
            assert restored == value
            assert restored.origin_task_id == value.origin_task_id
            assert restored.to_stored() == value.to_stored()
    assert from_stored(UNRESTRICTED.to_stored()) is UNRESTRICTED


def test_stored_form_shape() -> None:
    stored = TurnAuthority(
        tools=frozenset({"b", "a"}), read_only=True, skill="s", origin_task_id="t"
    ).to_stored()
    assert stored == {
        "v": STORED_VERSION,
        "skill": "s",
        "tools": ["a", "b"],
        "read_only": True,
        "origin_task_id": "t",
    }


_VALID = {"v": 1, "skill": "s", "tools": ["a"], "read_only": False, "origin_task_id": None}

MALFORMED: list[Any] = [
    None,
    [],
    "turn",
    {},
    {**_VALID, "v": 2},
    {**_VALID, "v": 0},
    {**_VALID, "v": "1"},
    {**_VALID, "v": True},
    {**_VALID, "v": 1.0},
    {key: value for key, value in _VALID.items() if key != "v"},
    {key: value for key, value in _VALID.items() if key != "tools"},
    {key: value for key, value in _VALID.items() if key != "read_only"},
    {key: value for key, value in _VALID.items() if key != "skill"},
    {key: value for key, value in _VALID.items() if key != "origin_task_id"},
    {**_VALID, "extra": 1},
    {**_VALID, "hosted_denied": True},
    {**_VALID, "tools": "a b"},
    {**_VALID, "tools": ["a", 1]},
    {**_VALID, "tools": [""]},
    {**_VALID, "tools": ["a b"]},
    {**_VALID, "tools": [" a"]},
    {**_VALID, "tools": ["a", "a"]},
    {**_VALID, "tools": {"a": True}},
    {**_VALID, "read_only": "false"},
    {**_VALID, "read_only": 0},
    {**_VALID, "read_only": None},
    {**_VALID, "skill": ""},
    {**_VALID, "skill": "  "},
    {**_VALID, "skill": 3},
    {**_VALID, "origin_task_id": 5},
    {**_VALID, "origin_task_id": ""},
]


@pytest.mark.parametrize("value", MALFORMED, ids=[str(i) for i in range(len(MALFORMED))])
def test_every_malformed_stored_form_refuses(value: Any) -> None:
    with pytest.raises(AuthorityRefused):
        from_stored(value)


def test_valid_stored_form_reads() -> None:
    assert from_stored(_VALID) == TurnAuthority(tools=frozenset({"a"}), skill="s")


# -- grants ---------------------------------------------------------------------


def test_no_grant() -> None:
    assert parse_turn_grant(None) is None
    assert parse_turn_grant({}) is None
    assert parse_turn_grant({"read_only": True}) is None


def test_grant_parses_and_narrows() -> None:
    grant = parse_turn_grant(
        {TURN_GRANT_METADATA_KEY: {"skill": "s", "allowed_tools": "a, b", "read_only": True}}
    )
    assert grant == TurnGrant(skill="s", allowed_tools=frozenset({"a", "b"}), read_only=True)
    authority = grant.as_authority(origin_task_id="t")
    assert authority == TurnAuthority(tools=frozenset({"a", "b"}), read_only=True, skill="s")
    assert authority.origin_task_id == "t"
    empty = parse_turn_grant({TURN_GRANT_METADATA_KEY: {"allowed_tools": []}})
    assert empty is not None and empty.allowed_tools == frozenset()


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "s",
        [],
        {"unknown": 1},
        {"skill": ""},
        {"skill": 4},
        {"allowed_tools": 5},
        {"allowed_tools": ["a", 1]},
        {"read_only": "yes"},
        {"read_only": 1},
    ],
)
def test_malformed_grant_refuses(raw: Any) -> None:
    with pytest.raises(AuthorityRefused):
        parse_turn_grant({TURN_GRANT_METADATA_KEY: raw})
