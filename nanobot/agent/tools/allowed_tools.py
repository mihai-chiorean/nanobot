"""Turn-scoped tool allowlist (skill-scoped runs).

A scheduled run created for a skill knows in advance which tools the skill
uses, so the run can be narrowed to exactly those tools instead of the full
registry. The allowlist arrives via turn metadata (the same mechanism as the
read-only turn filter in ``read_only.py``), and the registry both hides the
other tools from the advertised definitions and refuses calls to them.

The names are registry tool names: built-in names and ``mcp_<server>_<tool>``
for MCP tools. Both this filter and the read-only filter apply to a turn, so
the effective tool set is their intersection.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Mapping, cast

ALLOWED_TOOLS_META_KEY = "allowed_tools"


class AllowedToolsError(ValueError):
    """The ``allowed-tools`` value itself is malformed.

    A key that is present but unreadable is distinct from one that is absent:
    silently running the turn unscoped would expose every tool, so the caller
    fails the request (``invalid skill``) instead of starting a turn.
    """


def normalize_allowed_tools(value: Any) -> frozenset[str] | None:
    """Parse an allowlist value into tool names.

    Accepts a space- and/or comma-separated string, or a list/tuple/set of
    such strings.

    * ``None`` (the key was absent) means no filter.
    * A present-but-empty value (``""``, whitespace, commas only, an empty or
      all-blank list) is an **empty allowlist**: every tool is denied.  A
      skill that declares an unreadable list must not run with the full
      registry.
    * Anything unrecognizable raises :class:`AllowedToolsError` -- a malformed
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


def allowed_tools_for_turn(metadata: Mapping[str, Any] | None) -> frozenset[str] | None:
    """Return the tool names the current turn may use, or ``None`` for all.

    A missing ``allowed_tools`` key means the turn carries no skill scoping.
    A present-but-empty value (blank string, blank list) is an empty
    allowlist: the turn is scoped to nothing. A malformed value raises
    :class:`AllowedToolsError` rather than guessing.
    """
    if not isinstance(metadata, Mapping):
        return None
    if ALLOWED_TOOLS_META_KEY not in metadata:
        return None
    return normalize_allowed_tools(metadata[ALLOWED_TOOLS_META_KEY])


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


def hosted_tool_allowed(tool_type: object, allowed: frozenset[str]) -> bool:
    """Whether a hosted tool of *tool_type* is inside the turn's allowlist.

    Used by providers that append hosted tools after the registry filter
    (openai_compat ``web_search``, xAI ``x_search``): on a scoped turn a
    hosted tool must be named by the allowlist explicitly, because it runs
    remotely and never passes ``prepare_call``.
    """
    if not isinstance(tool_type, str):
        return False
    return hosted_tool_name(tool_type) in allowed


class SkillResolutionError(RuntimeError):
    """A stored skill could not be resolved into turn metadata at admission.

    The one outcome a skill-scoped pipeline must never hit is running with
    the full registry. When the skill named on a task or job no longer
    resolves (deleted, disabled, or its frontmatter became unreadable), the
    admission fails the turn instead of silently starting an unscoped one.
    """


def resolve_skill_turn_metadata(loader: Any, skill: str) -> dict[str, Any]:
    """Build the turn metadata for a skill-scoped turn, failing closed.

    The single admission helper every skill-naming turn goes through (PR
    review round two, MIT-1827): the loader is read fresh at each admission,
    so a skill deleted, disabled or broken since the task was created makes
    this raise :class:`SkillResolutionError` rather than return ``{}`` --
    the empty dict an unresolvable name used to produce, which admitted the
    turn with no restriction at all.

    Raises :class:`AllowedToolsError` unchanged when the skill's declared
    policy itself is malformed, and :class:`SkillResolutionError` when the
    name no longer resolves at all.
    """
    try:
        metadata = loader.build_skill_turn_metadata(skill)
    except AllowedToolsError:
        raise
    except AttributeError as exc:  # a loader stub without the resolver
        raise SkillResolutionError(str(exc)) from exc
    except Exception as exc:
        raise SkillResolutionError(
            f"skill '{skill}' could not be resolved: {type(exc).__name__}: {exc}"
        ) from exc
    resolves = getattr(loader, "skill_exists", None)
    if resolves is not None:
        try:
            known = bool(resolves(skill))
        except Exception as exc:
            raise SkillResolutionError(
                f"skill '{skill}' could not be resolved: {type(exc).__name__}: {exc}"
            ) from exc
        if not known:
            raise SkillResolutionError(
                f"skill '{skill}' is not installed or is disabled"
            )
    if not metadata and resolves is None:
        # No way to ask the loader whether the name resolves: an empty
        # metadata build is indistinguishable from a deleted skill, so fail
        # closed rather than admit an unscoped turn.
        raise SkillResolutionError(
            f"skill '{skill}' could not be resolved; refusing to run unscoped"
        )
    return metadata


__all__ = [
    "ALLOWED_TOOLS_META_KEY",
    "AllowedToolsError",
    "SkillResolutionError",
    "allowed_tools_denial_message",
    "allowed_tools_for_turn",
    "hosted_tool_allowed",
    "hosted_tool_name",
    "normalize_allowed_tools",
    "resolve_skill_turn_metadata",
]
