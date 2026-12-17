"""The tool authority of one turn (MIT-1827, docs/design/turn-authority.md).

``TurnAuthority`` is the single value that says which tools a turn may see
and run. It is resolved in one place, stored with the session, and checked at
each enforcement point; nothing copies it through message metadata.

* ``UNRESTRICTED`` is an ordinary turn. Every helper returns its input object
  unchanged for it, so unrestricted turns behave exactly as before.
* ``intersect`` is the only way to combine two authorities. The result is never
  wider than either input.
* ``HOSTED_DENIED`` is the authority of an auxiliary call (title, evaluator,
  structured output, runner finalize) made for a restricted turn: it removes
  every provider-hosted or configured tool and keeps the function definitions
  the call site passes itself. ``for_auxiliary`` picks it.

This module is pure: no I/O, no provider or loop imports.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, cast

from nanobot.agent.tools.allowed_tools import (
    AllowedToolsError,
    allowed_tools_denial_message,
    hosted_tool_name,
    normalize_allowed_tools,
)
from nanobot.agent.tools.read_only import read_only_denial_message

#: Session-metadata key the stored authority lives under.
TURN_AUTHORITY_METADATA_KEY = "turn_authority"
#: Inbound-metadata key a minting site attaches a :class:`TurnGrant` under.
TURN_GRANT_METADATA_KEY = "turn_grant"
#: Version of the stored form; any other version refuses.
STORED_VERSION = 1

#: Registry tools that start turns outside the session. Denied on every
#: restricted turn, even when an allowlist names them.
MINTING_TOOLS: frozenset[str] = frozenset({"send_session_message", "schedule_work", "cron"})
#: Work connector tools that create or change schedules, matched by their MCP
#: original name (the registered name carries the server prefix).
MINTING_MCP_ORIGINAL_NAMES: frozenset[str] = frozenset(
    {"work_schedule_create", "work_schedule_update"}
)


class AuthorityRefused(RuntimeError):  # noqa: N818 - the design's name
    """The authority could not be resolved; the turn must not run."""


def is_minting_tool(name: str, original_name: str | None = None) -> bool:
    return name in MINTING_TOOLS or (
        original_name is not None and original_name in MINTING_MCP_ORIGINAL_NAMES
    )


@dataclass(frozen=True)
class TurnAuthority:
    """What one turn may use.

    ``tools`` is the allowlist (``None``: no list). ``read_only`` admits only
    tools that declare themselves side-effect free. ``skill`` names the skill
    the session is scoped to. ``origin_task_id`` is provenance for logs only:
    it is never read for ownership and takes no part in comparison or width.
    ``hosted_denied`` removes every provider-hosted or configured tool; only
    the auxiliary value sets it, and it is never stored.
    """

    tools: frozenset[str] | None = None
    read_only: bool = False
    skill: str | None = None
    origin_task_id: str | None = field(default=None, compare=False)
    hosted_denied: bool = False

    @property
    def is_unrestricted(self) -> bool:
        return (
            self.tools is None
            and not self.read_only
            and self.skill is None
            and not self.hosted_denied
        )

    # -- combination -------------------------------------------------------

    def intersect(self, other: TurnAuthority) -> TurnAuthority:
        """The narrower of the two: sets intersect, flags OR, skills must agree."""
        if other.is_unrestricted:
            return self
        if self.is_unrestricted:
            return other
        if self.skill is not None and other.skill is not None and self.skill != other.skill:
            raise AuthorityRefused(
                f"skill '{self.skill}' and skill '{other.skill}' cannot share a turn"
            )
        if self.tools is None:
            tools = other.tools
        elif other.tools is None:
            tools = self.tools
        else:
            tools = self.tools & other.tools
        combined = TurnAuthority(
            tools=tools,
            read_only=self.read_only or other.read_only,
            skill=self.skill if self.skill is not None else other.skill,
            origin_task_id=(
                self.origin_task_id if self.origin_task_id is not None else other.origin_task_id
            ),
            hosted_denied=self.hosted_denied or other.hosted_denied,
        )
        return UNRESTRICTED if combined == UNRESTRICTED and combined.origin_task_id is None else combined

    def for_auxiliary(self) -> TurnAuthority:
        """Authority for an auxiliary call made on behalf of this turn.

        Unrestricted turns keep today's behaviour (``UNRESTRICTED``). Any
        restricted turn gets ``HOSTED_DENIED``. Consolidation is not an
        auxiliary call in this sense: it reuses the turn's prompt prefix and
        takes the turn's own authority.
        """
        return UNRESTRICTED if self.is_unrestricted else HOSTED_DENIED

    # -- registry checks ---------------------------------------------------

    def denial(
        self,
        name: str,
        tool_is_read_only: bool,
        original_name: str | None = None,
    ) -> str | None:
        """The refusal text for running *name*, or ``None`` when it may run."""
        if self.is_unrestricted:
            return None
        if self.tools is not None and name not in self.tools:
            return allowed_tools_denial_message(name)
        if self.read_only and not tool_is_read_only:
            return read_only_denial_message(name)
        if is_minting_tool(name, original_name):
            return allowed_tools_denial_message(name)
        return None

    def allows(
        self,
        name: str,
        tool_is_read_only: bool,
        original_name: str | None = None,
    ) -> bool:
        return self.denial(name, tool_is_read_only, original_name) is None

    def filter_definitions(
        self,
        definitions: list[dict[str, Any]],
        *,
        tool_is_read_only: Callable[[str], bool],
        original_name: Callable[[str], str | None] = lambda _name: None,
    ) -> list[dict[str, Any]]:
        """Registry definitions this turn may see. Unrestricted: the same list."""
        if self.is_unrestricted:
            return definitions
        return [
            schema
            for schema in definitions
            if self.allows(
                (name := definition_name(schema)),
                tool_is_read_only(name),
                original_name(name),
            )
        ]

    # -- provider checks ---------------------------------------------------

    def filter_provider_tools(
        self,
        tools: list[dict[str, Any]] | None,
        *,
        keep_names: frozenset[str] = frozenset(),
    ) -> list[dict[str, Any]] | None:
        """The final provider tool list this call may send.

        Pure, and not yet called by any provider (step 6 wires it). Entries:

        * Function tools (Chat ``{"type": "function", "function": {...}}``,
          Responses ``{"type": "function", "name": ...}``, Bedrock
          ``{"toolSpec": {...}}``) were already narrowed by the registry, which
          knows ``read_only``; here they are checked against the allowlist and
          the minting tools. ``hosted_denied`` keeps them: an auxiliary call's
          own function tools are harness devices, not registry tools.
        * Hosted tools (any other entry with a string ``type``) run at the
          provider and never pass the registry. They go when ``hosted_denied``
          or ``read_only`` is set (nothing proves a hosted tool side-effect
          free), and otherwise only when the allowlist names their type.
        * Entries named in *keep_names* stay: protocol plumbing such as
          Bedrock's placeholder tool, which the model cannot act with.
        * Anything unrecognised is dropped on a restricted call.
        """
        if self.is_unrestricted or tools is None:
            return tools
        kept: list[dict[str, Any]] = []
        for entry in tools:
            kind, name = provider_tool_identity(entry)
            if name is not None and name in keep_names:
                kept.append(entry)
            elif kind == "function" and name is not None:
                if self.tools is not None and name not in self.tools:
                    continue
                if is_minting_tool(name):
                    continue
                kept.append(entry)
            elif kind == "hosted" and name is not None:
                if self.hosted_denied or self.read_only:
                    continue
                if self.tools is not None and hosted_tool_name(name) not in self.tools:
                    continue
                kept.append(entry)
        return kept

    # -- stored form -------------------------------------------------------

    def to_stored(self) -> dict[str, Any]:
        """The session-metadata form ``{v, skill, tools, read_only, origin_task_id}``."""
        if self.hosted_denied:
            raise ValueError("the auxiliary authority is never stored")
        return {
            "v": STORED_VERSION,
            "skill": self.skill,
            "tools": None if self.tools is None else sorted(self.tools),
            "read_only": self.read_only,
            "origin_task_id": self.origin_task_id,
        }


UNRESTRICTED = TurnAuthority()
HOSTED_DENIED = TurnAuthority(hosted_denied=True)

_STORED_KEYS = frozenset({"v", "skill", "tools", "read_only", "origin_task_id"})


def from_stored(value: object) -> TurnAuthority:
    """Read the stored form strictly; anything malformed refuses.

    A malformed stored value never reads as unrestricted: the session held a
    restriction once, and guessing would widen it.
    """
    if not isinstance(value, Mapping):
        raise AuthorityRefused(f"stored turn authority is not a mapping: {type(value).__name__}")
    stored = cast(Mapping[object, object], value)
    keys = set(stored)
    if keys != _STORED_KEYS:
        raise AuthorityRefused(
            "stored turn authority has the wrong fields: "
            f"missing {sorted(map(str, _STORED_KEYS - keys))}, "
            f"unknown {sorted(map(str, keys - _STORED_KEYS))}"
        )
    version = stored["v"]
    if type(version) is not int or version != STORED_VERSION:
        raise AuthorityRefused(f"stored turn authority has unknown version {version!r}")
    skill = stored["skill"]
    if skill is not None and (not isinstance(skill, str) or not skill.strip()):
        raise AuthorityRefused("stored turn authority has a malformed skill")
    raw_tools = stored["tools"]
    tools: frozenset[str] | None
    if raw_tools is None:
        tools = None
    elif isinstance(raw_tools, list) and all(
        isinstance(item, str) and item and item == item.strip() and " " not in item
        for item in cast(list[object], raw_tools)
    ):
        names = cast(list[str], raw_tools)
        if len(set(names)) != len(names):
            raise AuthorityRefused("stored turn authority lists a tool twice")
        tools = frozenset(names)
    else:
        raise AuthorityRefused("stored turn authority has a malformed tools list")
    read_only = stored["read_only"]
    if type(read_only) is not bool:
        raise AuthorityRefused("stored turn authority has a malformed read_only flag")
    origin = stored["origin_task_id"]
    if origin is not None and (not isinstance(origin, str) or not origin):
        raise AuthorityRefused("stored turn authority has a malformed origin_task_id")
    authority = TurnAuthority(
        tools=tools,
        read_only=read_only,
        skill=cast(str | None, skill),
        origin_task_id=cast(str | None, origin),
    )
    if authority == UNRESTRICTED and authority.origin_task_id is None:
        return UNRESTRICTED
    return authority


@dataclass(frozen=True)
class TurnGrant:
    """A minting site's request to narrow a turn: ``{skill, allowed_tools, read_only}``."""

    skill: str | None = None
    allowed_tools: frozenset[str] | None = None
    read_only: bool = False

    def as_authority(self, *, origin_task_id: str | None = None) -> TurnAuthority:
        return TurnAuthority(
            tools=self.allowed_tools,
            read_only=self.read_only,
            skill=self.skill,
            origin_task_id=origin_task_id,
        )


_GRANT_KEYS = frozenset({"skill", "allowed_tools", "read_only"})


def parse_turn_grant(metadata: Mapping[str, Any] | None) -> TurnGrant | None:
    """The message's ``turn_grant``, or ``None`` when it carries none.

    A present but malformed grant refuses: a minting site meant to narrow the
    turn, and dropping the grant would run it wider.
    """
    if not isinstance(metadata, Mapping) or TURN_GRANT_METADATA_KEY not in metadata:
        return None
    raw = metadata[TURN_GRANT_METADATA_KEY]
    if not isinstance(raw, Mapping):
        raise AuthorityRefused(f"turn_grant is not a mapping: {type(raw).__name__}")
    grant = cast(Mapping[object, object], raw)
    unknown = set(grant) - _GRANT_KEYS
    if unknown:
        raise AuthorityRefused(f"turn_grant has unknown fields {sorted(map(str, unknown))}")
    skill = grant.get("skill")
    if skill is not None and (not isinstance(skill, str) or not skill.strip()):
        raise AuthorityRefused("turn_grant has a malformed skill")
    try:
        allowed = normalize_allowed_tools(grant.get("allowed_tools"))
    except AllowedToolsError as exc:
        raise AuthorityRefused(f"turn_grant has malformed allowed_tools: {exc}") from exc
    read_only = grant.get("read_only", False)
    if type(read_only) is not bool:
        raise AuthorityRefused("turn_grant has a malformed read_only flag")
    return TurnGrant(skill=cast(str | None, skill), allowed_tools=allowed, read_only=read_only)


def definition_name(schema: Mapping[str, Any]) -> str:
    """The tool name of a registry definition (OpenAI or flat shape)."""
    function = schema.get("function")
    if isinstance(function, Mapping):
        name = cast(Mapping[str, Any], function).get("name")
        if isinstance(name, str):
            return name
    name = schema.get("name")
    return name if isinstance(name, str) else ""


def provider_tool_identity(entry: object) -> tuple[str, str | None]:
    """``("function" | "hosted" | "unknown", name)`` for one provider tool entry."""
    if not isinstance(entry, Mapping):
        return "unknown", None
    record = cast(Mapping[str, Any], entry)
    spec = record.get("toolSpec")
    if isinstance(spec, Mapping):
        name = cast(Mapping[str, Any], spec).get("name")
        return ("function", name) if isinstance(name, str) and name else ("unknown", None)
    kind = record.get("type")
    if kind == "function":
        name = definition_name(record)
        return ("function", name) if name else ("unknown", None)
    if isinstance(kind, str) and kind:
        return "hosted", kind
    return "unknown", None


def intersect_all(authorities: Iterable[TurnAuthority]) -> TurnAuthority:
    result = UNRESTRICTED
    for authority in authorities:
        result = result.intersect(authority)
    return result


__all__ = [
    "AuthorityRefused",
    "HOSTED_DENIED",
    "MINTING_MCP_ORIGINAL_NAMES",
    "MINTING_TOOLS",
    "STORED_VERSION",
    "TURN_AUTHORITY_METADATA_KEY",
    "TURN_GRANT_METADATA_KEY",
    "TurnAuthority",
    "TurnGrant",
    "UNRESTRICTED",
    "definition_name",
    "from_stored",
    "intersect_all",
    "is_minting_tool",
    "parse_turn_grant",
    "provider_tool_identity",
]
