"""Parsing and wording for a skill's ``allowed-tools`` list (MIT-1827).

A skill's ``allowed-tools`` frontmatter names the tools a run of that skill
may use. ``nanobot.agent.turn_authority`` turns the parsed set into a turn's
tool ceiling; this module only parses the value and words the refusal.

The names are registry tool names: built-in names and ``mcp_<server>_<tool>``
for MCP tools. Hosted tools (run by the model provider) are named by their bare
``type``, for example ``web_search``.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, cast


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
    """
    if value is None:
        return None
    if isinstance(value, str):
        return frozenset(token for token in value.replace(",", " ").split())
    if isinstance(value, (list, tuple, set, frozenset)):
        collected: set[str] = set()
        for item in cast(Iterable[object], value):
            if not isinstance(item, str):
                raise AllowedToolsError(
                    f"allowed-tools entries must be strings, got {type(item).__name__}"
                )
            collected.update(item.replace(",", " ").split())
        return frozenset(collected)
    raise AllowedToolsError(
        f"allowed-tools must be a string or a list of strings, got {type(value).__name__}"
    )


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
    "AllowedToolsError",
    "allowed_tools_denial_message",
    "hosted_tool_name",
    "normalize_allowed_tools",
]
