"""A skill's ``allowed-tools`` list: parsing (MIT-1827, kept from the first branch).

The parser tests below are the ones the turn-authority design keeps
(docs/design/turn-authority.md §8). Absent means no list; present but empty
means an empty list; malformed or unreadable refuses.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from nanobot.agent.skills import SkillsLoader, skill_frontmatter_is_unparseable
from nanobot.agent.tools.allowed_tools import (
    AllowedToolsError,
    allowed_tools_denial_message,
    hosted_tool_name,
    normalize_allowed_tools,
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (["read_file", "message"], {"read_file", "message"}),
        (("read_file", "message"), {"read_file", "message"}),
        ("read_file message", {"read_file", "message"}),
        ("read_file,message", {"read_file", "message"}),
        (" read_file ,  message ", {"read_file", "message"}),
        ("read_file, message exec", {"read_file", "message", "exec"}),
        # Present-but-empty values are an EMPTY allowlist, not "no filter".
        ([], set()),
        ("", set()),
        ("   ", set()),
        (",,", set()),
        (" , ", set()),
        ([""], set()),
        (["  ", ""], set()),
        # Malformed values raise instead of guessing.
        (["read_file", 7], AllowedToolsError),
        (5, AllowedToolsError),
        ({"read_file": 1}, AllowedToolsError),
        # Each token after splitting is one identifier.
        ("read_file;exec", AllowedToolsError),
        (["caf\u00e9"], AllowedToolsError),
        ("a" * 65, AllowedToolsError),
        (" ".join(f"t{index}" for index in range(129)), AllowedToolsError),
        ("mcp_work-conn_x openrouter:web_search", {"mcp_work-conn_x", "openrouter:web_search"}),
        # Absent means no list.
        (None, None),
    ],
)
def test_normalize_allowed_tools(value: Any, expected: Any) -> None:
    if expected is AllowedToolsError:
        with pytest.raises(AllowedToolsError):
            normalize_allowed_tools(value)
        return
    result = normalize_allowed_tools(value)
    assert result == (None if expected is None else frozenset(expected))


def test_denial_message_is_actionable() -> None:
    message = allowed_tools_denial_message("exec")
    assert "exec" in message
    assert "not available" in message
    assert "tools" in message


def test_hosted_tools_are_named_by_type() -> None:
    assert hosted_tool_name("web_search") == "web_search"


@pytest.mark.parametrize(
    ("content", "unparseable"),
    [
        ("no frontmatter", False),
        ("---\nname: a\n---\nbody", False),
        ("---\nname: a\nbody", True),
        ("---\n- a\n---\nbody", True),
        ("---\nkey: [unclosed\n---\nbody", True),
    ],
)
def test_skill_frontmatter_is_unparseable(content: str, unparseable: bool) -> None:
    assert skill_frontmatter_is_unparseable(content) is unparseable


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






def test_skill_allowed_tools_empty_field_is_an_empty_allowlist(tmp_path: Path) -> None:
    """Present-but-empty (``allowed-tools: ""`` or a blank list) is deny-all."""
    _write_skill(tmp_path, "locked", frontmatter=["allowed-tools: ''"])
    loader = _loader(tmp_path)
    assert loader.skill_allowed_tools("locked") == frozenset()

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


def test_skill_allowed_tools_malformed_field_raises(tmp_path: Path) -> None:
    _write_skill(
        tmp_path, "bad", frontmatter=["allowed-tools:", "  - read_file", "  - 7"]
    )
    loader = _loader(tmp_path)
    with pytest.raises(AllowedToolsError):
        loader.skill_allowed_tools("bad")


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
    assert enabled.skill_allowed_tools("fare-watch") == frozenset({"message", "read_file"})

    disabled = SkillsLoader(
        tmp_path,
        builtin_skills_dir=tmp_path / "builtin",
        disabled_skills={"fare-watch"},
    )
    assert disabled.skill_exists("fare-watch") is False
    assert disabled.skill_allowed_tools("fare-watch") is None
