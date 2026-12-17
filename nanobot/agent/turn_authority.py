"""The tool authority of one turn (MIT-1827, docs/design/turn-authority.md).

``TurnAuthority`` is the single value that says which tools a turn may see
and run. It is resolved in one place, stored with the session, and checked at
each enforcement point; nothing copies it through message metadata.

* ``UNRESTRICTED`` is an ordinary turn. Every helper returns its input object
  unchanged for it, so unrestricted turns behave exactly as before.
* ``intersect`` is the only way to combine two authorities. The result is never
  wider than either input.
* Two predicates, kept apart. ``restricts_registry`` (an allowlist, ``read_only``
  or a skill binding) narrows what the registry offers and runs, and denies the
  minting tools. ``hosted_denied`` acts only on the provider tool list: it
  removes every provider-hosted or configured tool and keeps the entries the
  call site passed itself.
* ``HOSTED_DENIED`` is the authority of an auxiliary call (title, evaluator,
  structured output, runner finalize) made for a restricted turn. It sets only
  ``hosted_denied``, so the registry sees it as unrestricted. Intersected with
  a real restriction it keeps that restriction. ``for_auxiliary`` picks it.
* A skill with no ``allowed-tools`` key has **no allowlist filter**; it is not
  unrestricted. The session stays bound to its skill: the binding is stored,
  the skill is resolved again every turn (and narrows the turn if it later
  gains a list), a different skill refuses, and the minting tools stay denied.
* Tool names (stored and granted) follow one identifier rule: ASCII letters,
  digits and ``_ - . :``, at most ``MAX_TOOL_NAME_LENGTH`` characters, at most
  ``MAX_TOOLS`` names. Anything else refuses.

This module is pure: no I/O, no provider or loop imports.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

from nanobot.agent.tools.allowed_tools import (
    MAX_ALLOWED_TOOL_NAME_LENGTH,
    MAX_ALLOWED_TOOLS,
    AllowedToolsError,
    allowed_tools_denial_message,
    hosted_tool_name,
    normalize_allowed_tools,
    tool_identifier_problem,
)
from nanobot.agent.tools.read_only import read_only_denial_message

#: Session-metadata key the stored authority lives under.
TURN_AUTHORITY_METADATA_KEY = "turn_authority"
#: Inbound-metadata key a minting site attaches a :class:`TurnGrant` under.
TURN_GRANT_METADATA_KEY = "turn_grant"
#: Version of the stored form; any other version refuses.
STORED_VERSION = 1
#: Longest tool name and most names an authority may hold; the reasons are on
#: the constants in ``allowed_tools`` (provider and MCP name limits).
MAX_TOOL_NAME_LENGTH = MAX_ALLOWED_TOOL_NAME_LENGTH
MAX_TOOLS = MAX_ALLOWED_TOOLS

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
    the session is scoped to; with no allowlist the turn is still bound to it
    and still denied the minting tools. ``origin_task_id`` is provenance for
    logs only: it is never read for ownership and takes no part in comparison,
    hashing or width. ``hosted_denied`` removes every provider-hosted or
    configured tool from the provider list and touches nothing in the
    registry; only the auxiliary value sets it, and it is never stored.
    """

    tools: frozenset[str] | None = None
    read_only: bool = False
    skill: str | None = None
    origin_task_id: str | None = field(default=None, compare=False)
    hosted_denied: bool = False

    @property
    def restricts_registry(self) -> bool:
        """An allowlist, ``read_only`` or a skill binding: the registry narrows."""
        return self.tools is not None or self.read_only or self.skill is not None

    @property
    def is_unrestricted(self) -> bool:
        """Nothing narrows anything: neither the registry nor the provider list."""
        return not self.restricts_registry and not self.hosted_denied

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
        if not self.restricts_registry:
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
        """Registry definitions this turn may see.

        Without a registry restriction (unrestricted or ``HOSTED_DENIED``
        alone): the same list object.
        """
        if not self.restricts_registry:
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
        call_site_tools: list[dict[str, Any]] | None,
        added_tools: list[dict[str, Any]] | None = None,
        *,
        keep_names: frozenset[str] = frozenset(),
    ) -> list[dict[str, Any]] | None:
        """The final provider tool list this call may send.

        Pure, and not yet called by any provider (step 6 wires it). The
        provider passes the two sources separately, because names cannot tell
        them apart:

        * *call_site_tools*: the list the call site passed (registry
          definitions for a turn, an auxiliary call's own functions), or
          ``None`` when the provider does not send it (Codex, when configured
          tools replace it).
        * *added_tools*: everything the provider adds or configuration
          supplies (``extra_body.tools``, hosted tools such as ``web_search``,
          protocol plumbing).

        The result is the provider's own concatenation, call site first.
        Unrestricted returns the input object whenever one source is empty.

        * ``hosted_denied`` drops every added entry: only call-site entries
          survive, so a configured function named like the call site's own
          is still dropped.
        * A registry restriction checks call-site entries again (allowlist,
          minting tools; the registry already applied ``read_only``) and
          checks added entries strictly: functions and hosted tools must be
          named by the allowlist (hosted tools by their ``type``), minting
          names never pass, and ``read_only`` drops them all, since nothing
          proves an added tool side-effect free.
        * With ``hosted_denied`` alone the call-site entries pass unchanged.
        * Added entries named in *keep_names* stay: protocol plumbing such as
          Bedrock's placeholder tool, which the model cannot act with.
        * Anything unrecognised is dropped on a restricted call.
        """
        if self.is_unrestricted:
            if not added_tools:
                return call_site_tools
            if call_site_tools is None:
                return added_tools
            return [*call_site_tools, *added_tools]
        if call_site_tools is None and added_tools is None:
            return None
        kept: list[dict[str, Any]] = []
        for entry in call_site_tools or []:
            if not self.restricts_registry or self._admits_call_site_entry(entry):
                kept.append(entry)
        for entry in added_tools or []:
            kind, name = provider_tool_identity(entry)
            if name is not None and kind != "unknown" and name in keep_names:
                kept.append(entry)
            elif not self.hosted_denied and self._admits_added_entry(kind, name):
                kept.append(entry)
        return kept

    def _admits_call_site_entry(self, entry: object) -> bool:
        kind, name = provider_tool_identity(entry)
        if name is None:
            return False
        if kind == "hosted":
            return self._admits_added_entry(kind, name)
        if self.tools is not None and name not in self.tools:
            return False
        return not is_minting_tool(name)

    def _admits_added_entry(self, kind: str, name: str | None) -> bool:
        if name is None or kind == "unknown" or self.read_only:
            return False
        listed = hosted_tool_name(name) if kind == "hosted" else name
        if self.tools is not None and listed not in self.tools:
            return False
        return not is_minting_tool(listed)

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
    elif isinstance(raw_tools, list):
        items = cast(list[object], raw_tools)
        if len(items) > MAX_TOOLS:
            raise AuthorityRefused(
                f"stored turn authority lists {len(items)} tools; at most {MAX_TOOLS}"
            )
        for item in items:
            # Stored entries are never split: each must already be one name.
            problem = tool_identifier_problem(item)
            if problem is not None:
                raise AuthorityRefused(f"stored turn authority has a malformed tool: {problem}")
        names = cast(list[str], items)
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


#: ``resolve``'s *stored* argument when the session holds no authority key.
#: A key that is present but null is not absent: it refuses.
ABSENT: Any = object()

#: The authority a held refusal leaves on the turn: nothing may run. Only the
#: safe controls (``REFUSED_SESSION_COMMANDS``) still dispatch, and anything
#: they build from the turn's authority fails closed.
DENY_ALL = TurnAuthority(tools=frozenset(), read_only=True)

#: The commands a refused session still runs. None of them sends a model
#: request or runs a tool: ``/help`` prints text, ``/stop`` cancels,
#: ``/status`` reads state, ``/restart`` restarts the process. Every other
#: command (``/new``, ``/compact``, ``!cmd`` ...) gets the refusal instead.
#: ``/new`` is deliberately not among them: it keeps the session's binding,
#: and an unbinding ``/new`` would also unbind a skill that is only
#: unreadable for a moment. The way out is a new chat.
REFUSED_SESSION_COMMANDS = frozenset({"/help", "/stop", "/status", "/restart"})

#: What the user sees when admission refuses a turn. Says nothing about the
#: skill or the stored value, and names the way out: a new chat where one gets
#: a new session (the WebUI), the operator elsewhere (a direct message on a
#: chat network always reaches the same session).
AUTHORITY_REFUSED_MESSAGE = (
    "This conversation's permissions could not be confirmed, so I did not run "
    "this request. Start a new chat to continue."
)
AUTHORITY_REFUSED_FIXED_CHAT_MESSAGE = (
    "This conversation's permissions could not be confirmed, so I did not run "
    "this request. It stays blocked until the person who runs this assistant "
    "resets it."
)


def authority_refused_message(*, new_chat_available: bool) -> str:
    """The refusal sentence, true for where the person is talking."""
    return AUTHORITY_REFUSED_MESSAGE if new_chat_available else AUTHORITY_REFUSED_FIXED_CHAT_MESSAGE


#: Stored when two stored values cannot be merged (two different skills). Not
#: a mapping, so it refuses like any malformed stored value.
CONFLICTING_STORED_AUTHORITY = "conflicting-turn-authority"

def merge_stored(memory: object, disk: object) -> object:
    """The narrower of two stored values; :data:`ABSENT` means no key.

    A value on disk is never dropped or widened by a save of an older copy:
    with nothing in memory the disk value is kept; with both, their
    intersection. A malformed value on either side wins (it refuses), and two
    values that cannot share a turn become :data:`CONFLICTING_STORED_AUTHORITY`.
    """
    if disk is ABSENT or memory == disk:
        return memory
    if memory is ABSENT:
        return disk
    try:
        kept = from_stored(memory)
    except AuthorityRefused:
        return memory
    try:
        other = from_stored(disk)
    except AuthorityRefused:
        return disk
    try:
        merged = kept.intersect(other)
    except AuthorityRefused:
        return CONFLICTING_STORED_AUTHORITY
    return merged.to_stored()


class SkillSource(Protocol):
    """What admission needs from the live skills loader."""

    def skill_exists(self, name: str) -> bool: ...

    def skill_allowed_tools(self, name: str) -> frozenset[str] | None: ...


def resolve(
    stored: object,
    grant: TurnGrant | None,
    inherited: TurnAuthority | None,
    skills: SkillSource | None,
    *,
    origin_task_id: str | None = None,
) -> TurnAuthority:
    """The one authority of a turn: ``stored ∧ grant ∧ inherited ∧ live skill list``.

    *stored* is the session's ``turn_authority`` value, or :data:`ABSENT`.
    With nothing stored, no grant and nothing inherited the result is the
    ``UNRESTRICTED`` singleton and the skills loader is never asked.

    A named skill is resolved again on every call: a missing, disabled or
    unreadable skill, or a malformed ``allowed-tools``, refuses. The skill's
    current list is intersected in, so editing a skill can narrow a session
    but never widen it. Raises :class:`AuthorityRefused`.
    """
    authority = UNRESTRICTED if stored is ABSENT else from_stored(stored)
    if grant is not None:
        authority = authority.intersect(grant.as_authority(origin_task_id=origin_task_id))
    if inherited is not None:
        authority = authority.intersect(inherited)
    skill = authority.skill
    if skill is None:
        return authority
    if skills is None:
        raise AuthorityRefused(f"skill '{skill}' is not available")
    try:
        if not skills.skill_exists(skill):
            raise AuthorityRefused(f"skill '{skill}' is not available")
        listed = skills.skill_allowed_tools(skill)
    except AllowedToolsError as exc:
        raise AuthorityRefused(f"skill '{skill}' has an unreadable allowed-tools list") from exc
    except (OSError, UnicodeError) as exc:
        # A skill file that cannot be read or decoded: its restriction is
        # unknown, so the turn is refused like a missing skill.
        raise AuthorityRefused(f"skill '{skill}' cannot be read: {type(exc).__name__}") from exc
    if listed is None:
        return authority
    return authority.intersect(TurnAuthority(tools=listed, skill=skill))


def intersect_all(authorities: Iterable[TurnAuthority]) -> TurnAuthority:
    result = UNRESTRICTED
    for authority in authorities:
        result = result.intersect(authority)
    return result


__all__ = [
    "ABSENT",
    "AUTHORITY_REFUSED_FIXED_CHAT_MESSAGE",
    "AUTHORITY_REFUSED_MESSAGE",
    "AuthorityRefused",
    "CONFLICTING_STORED_AUTHORITY",
    "DENY_ALL",
    "HOSTED_DENIED",
    "MAX_TOOLS",
    "MAX_TOOL_NAME_LENGTH",
    "MINTING_MCP_ORIGINAL_NAMES",
    "MINTING_TOOLS",
    "REFUSED_SESSION_COMMANDS",
    "STORED_VERSION",
    "TURN_AUTHORITY_METADATA_KEY",
    "TURN_GRANT_METADATA_KEY",
    "TurnAuthority",
    "TurnGrant",
    "UNRESTRICTED",
    "authority_refused_message",
    "definition_name",
    "from_stored",
    "intersect_all",
    "is_minting_tool",
    "merge_stored",
    "parse_turn_grant",
    "provider_tool_identity",
    "resolve",
    "SkillSource",
]
