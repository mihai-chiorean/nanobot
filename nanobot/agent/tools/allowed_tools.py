"""Parsing and wording for a skill's ``allowed-tools`` list (MIT-1827).

A skill's ``allowed-tools`` frontmatter names the tools a run of that skill
may use. ``nanobot.agent.turn_authority`` turns the parsed set into a turn's
tool ceiling; this module only parses the value and words the refusal.

The names are registry tool names: built-in names and ``mcp_<server>_<tool>``
for MCP tools. Hosted tools (run by the model provider) are named by their bare
``type``, for example ``web_search``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any, cast

#: Longest tool name an allowlist may hold. OpenAI-shaped function-calling
#: APIs cap a function name at 64 characters and the MCP wrapper limits its
#: registered names to 64, so no tool the registry can offer is longer.
MAX_ALLOWED_TOOL_NAME_LENGTH = 64
#: Most names one allowlist may hold: the 128 tools one OpenAI-shaped request
#: may carry.
MAX_ALLOWED_TOOLS = 128
#: One tool name: registry names (``[A-Za-z0-9_-]``) plus ``.`` and ``:`` for
#: hosted tool types. ASCII only, so no whitespace, comma or look-alike
#: character can hide inside a stored name.
_TOOL_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]+")


def tool_identifier_problem(name: object) -> str | None:
    """Why *name* is not one tool name, or ``None`` when it is.

    The single identifier rule for allowlists: applied to each token after a
    grant or skill value is split, and to each stored entry, which is never
    split.
    """
    if not isinstance(name, str):
        return f"expected a string, got {type(name).__name__}"
    if not name:
        return "empty name"
    if len(name) > MAX_ALLOWED_TOOL_NAME_LENGTH:
        return f"name longer than {MAX_ALLOWED_TOOL_NAME_LENGTH} characters"
    if _TOOL_IDENTIFIER.fullmatch(name) is None:
        return f"{name!r} has characters outside [A-Za-z0-9_.:-]"
    return None


class AllowedToolsError(ValueError):
    """The ``allowed-tools`` value itself is malformed.

    A key that is present but unreadable is distinct from one that is absent:
    silently running the turn unscoped would expose every tool, so the caller
    refuses instead of starting a turn.
    """


def normalize_allowed_tools(value: Any) -> frozenset[str] | None:
    """Parse an allowlist value into tool names.

    Accepts a space- and/or comma-separated string, or a list/tuple/set of
    such strings.

    * ``None`` (the key was absent) means no filter.
    * A present-but-empty value (``""``, whitespace, commas only, an empty or
      all-blank list) is an **empty allowlist**: every tool is denied.
    * Anything unrecognizable raises :class:`AllowedToolsError`: a malformed
      security-sensitive value must neither expose every tool nor be silently
      flattened into a denial the caller cannot distinguish from intent.
    * Each token must be one tool name (:func:`tool_identifier_problem`), and
      the list holds at most ``MAX_ALLOWED_TOOLS`` names.
    """
    if value is None:
        return None
    if isinstance(value, str):
        tokens = value.replace(",", " ").split()
    elif isinstance(value, (list, tuple, set, frozenset)):
        tokens = []
        for item in cast(Iterable[object], value):
            if not isinstance(item, str):
                raise AllowedToolsError(
                    f"allowed-tools entries must be strings, got {type(item).__name__}"
                )
            tokens.extend(item.replace(",", " ").split())
    else:
        raise AllowedToolsError(
            f"allowed-tools must be a string or a list of strings, got {type(value).__name__}"
        )
    for token in tokens:
        problem = tool_identifier_problem(token)
        if problem is not None:
            raise AllowedToolsError(f"allowed-tools has a malformed tool name: {problem}")
    names = frozenset(tokens)
    if len(names) > MAX_ALLOWED_TOOLS:
        raise AllowedToolsError(
            f"allowed-tools names {len(names)} tools; at most {MAX_ALLOWED_TOOLS}"
        )
    return names


def allowed_tools_denial_message(tool_name: str) -> str:
    return (
        f"Error: Tool '{tool_name}' is not available for this run. "
        "This turn is scoped to a fixed set of tools; use one of the tools it "
        "was given, or report the finding without taking the action."
    )


def hosted_tool_name(tool_type: str) -> str:
    """The registry-shaped name a hosted tool of *tool_type* maps to.

    Hosted tools (``web_search``, ``x_search``, ...) never appear in the
    registry, so a skill's ``allowed-tools`` names them by their bare type:
    ``allowed-tools: web_search`` admits the hosted search and nothing else.
    """
    return tool_type


__all__ = [
    "MAX_ALLOWED_TOOLS",
    "MAX_ALLOWED_TOOL_NAME_LENGTH",
    "AllowedToolsError",
    "allowed_tools_denial_message",
    "hosted_tool_name",
    "normalize_allowed_tools",
    "tool_identifier_problem",
]
