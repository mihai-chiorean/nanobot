"""Skills loader for agent capabilities."""

import hashlib
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any, cast

import yaml

from nanobot.runtime_context import RuntimeContextBlock

# Default builtin skills directory (relative to this file)
BUILTIN_SKILLS_DIR = Path(__file__).parent.parent / "skills"
# MIT-1850: agent/Dream skill drafts live under <workspace>/skills/_proposed/;
# never a live skill, only the user activates one (/skill accept).
PROPOSED_SKILLS_DIR = "_proposed"

# Opening ---, YAML body (group 1), closing --- on its own line; supports CRLF.
_STRIP_SKILL_FRONTMATTER = re.compile(
    r"^---\s*\r?\n(.*?)\r?\n---\s*\r?\n?",
    re.DOTALL,
)
_SKILL_NAME = re.compile(r"^(?!.*--)[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")
_SKILL_REFERENCE = re.compile(r"(?<![\w$])\$([A-Za-z0-9_-]+)")


def skill_file_sha(path: Path | str) -> str:
    """First 16 hex chars of sha256 over a skill file's bytes (TP-06)."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]


def parse_skill_metadata(content: str) -> dict[str, object] | None:
    """Parse a skill document's YAML frontmatter.

    Returns ``None`` both for "no frontmatter at all" and for a malformed
    one; :func:`skill_frontmatter_is_unparseable` tells the two apart when
    the difference matters (an unreadable ``allowed-tools`` must not pass as
    "no policy").
    """
    if not (match := _STRIP_SKILL_FRONTMATTER.match(content)):
        return None
    try:
        parsed = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return None
    if not isinstance(parsed, dict):
        return None
    return {str(key): value for key, value in cast(dict[object, object], parsed).items()}


def skill_frontmatter_is_unparseable(content: str) -> bool:
    """Whether *content* has a ``---`` frontmatter block that fails to read.

    Distinguishes "no frontmatter at all" (``False``) from "frontmatter
    present but unreadable" (``True``): a skill whose metadata cannot be read
    must not silently look like one that simply declares nothing, or its
    ``allowed-tools`` restriction would be dropped.

    "Unreadable" covers more than a YAML syntax error (PR review, MIT-1827):
    frontmatter that never terminates, and YAML whose root is not a mapping
    (a bare list or scalar), also leave the policy unreadable -- reading it
    as "declares nothing" would run the skill with the full registry.
    """
    if not (match := _STRIP_SKILL_FRONTMATTER.match(content or "")):
        # Unterminated frontmatter: a block that opens with ``---`` but never
        # closes. The regex above needs the closing delimiter, so treat an
        # unterminated block as unreadable rather than "no frontmatter".
        if re.match(r"^---\s*\r?\n", content or ""):
            return True
        return False
    try:
        parsed = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return True
    return not isinstance(parsed, dict)


def valid_skill_metadata(metadata: dict[str, object], name: str) -> bool:
    """Return whether metadata satisfies the Agent Skills identity contract."""
    description = metadata.get("description")
    return (
        metadata.get("name") == name
        and len(name) <= 64
        and _SKILL_NAME.fullmatch(name) is not None
        and isinstance(description, str)
        and 1 <= len(description.strip()) <= 1024
    )


class SkillsLoader:
    """
    Loader for agent skills.

    Skills are markdown files (SKILL.md) that teach the agent how to use
    specific tools or perform certain tasks.
    """

    def __init__(self, workspace: Path, builtin_skills_dir: Path | None = None, disabled_skills: set[str] | None = None):
        self.workspace = workspace
        self.workspace_skills = workspace / "skills"
        self.builtin_skills = builtin_skills_dir or BUILTIN_SKILLS_DIR
        self.disabled_skills = disabled_skills or set()

    def _skill_aliases(self) -> dict[str, str]:
        """Return compatibility aliases owned by installed CLI Apps."""
        from nanobot.apps.cli import CliAppManager

        try:
            return CliAppManager(workspace=self.workspace).installed_skill_aliases()
        except OSError:
            return {}

    def _skill_entries_from_dir(self, base: Path, source: str, *, skip_names: set[str] | None = None) -> list[dict[str, str]]:
        if not base.exists():
            return []
        entries: list[dict[str, str]] = []
        for skill_dir in base.iterdir():
            if not skill_dir.is_dir() or skill_dir.name == PROPOSED_SKILLS_DIR:
                continue
            skill_file = skill_dir / "SKILL.md"
            if not skill_file.exists():
                continue
            name = skill_dir.name
            if skip_names is not None and name in skip_names:
                continue
            entries.append({"name": name, "path": str(skill_file), "source": source})
        return entries

    def list_skills(self, filter_unavailable: bool = True) -> list[dict[str, str]]:
        """
        List all available skills.

        Args:
            filter_unavailable: If True, filter out skills with unmet requirements.

        Returns:
            List of skill info dicts with 'name', 'path', 'source'.
        """
        from nanobot.agent.plugins import enabled_agent_plugin_skills

        plugin_skills = enabled_agent_plugin_skills(self.workspace)
        skills = self._skill_entries_from_dir(self.workspace_skills, "workspace")
        seen_names = {entry["name"] for entry in skills}
        for name, path in plugin_skills:
            if name in seen_names:
                continue
            skills.append(
                {
                    "name": name,
                    "path": str(path),
                    "source": "plugin",
                }
            )
            seen_names.add(name)
        if self.builtin_skills and self.builtin_skills.exists():
            skills.extend(
                self._skill_entries_from_dir(self.builtin_skills, "builtin", skip_names=seen_names)
            )

        if self.disabled_skills:
            disabled = set(self.disabled_skills)
            for legacy, canonical in self._skill_aliases().items():
                if legacy in disabled or canonical in disabled:
                    disabled.update((legacy, canonical))
            skills = [s for s in skills if s["name"] not in disabled]

        if filter_unavailable:
            return [skill for skill in skills if self._check_requirements(self._get_skill_meta(skill["name"]))]
        return skills

    def load_skill(self, name: str) -> str | None:
        """
        Load a skill by name.

        Args:
            name: Skill name (directory name).

        Returns:
            Skill content or None if not found.
        """
        skills = self.list_skills(filter_unavailable=False)
        available = {skill["name"] for skill in skills}
        resolved = name if name in available else self._skill_aliases().get(name, name)
        entry = next((skill for skill in skills if skill["name"] == resolved), None)
        return Path(entry["path"]).read_text(encoding="utf-8") if entry else None

    def load_skills_for_context(self, skill_names: list[str]) -> str:
        """
        Load specific skills for inclusion in agent context.

        Args:
            skill_names: List of skill names to load.

        Returns:
            Formatted skills content.
        """
        parts = [
            f"### Skill: {name}\n\n{self._strip_frontmatter(markdown)}"
            for name in skill_names
            if (markdown := self.load_skill(name))
        ]
        return "\n\n---\n\n".join(parts)

    def get_explicitly_invoked_skills(self, text: str) -> list[str]:
        """Resolve ``$skill-name`` references to enabled, available skills."""
        if not text:
            return []
        available = {
            entry["name"]
            for entry in self.list_skills(filter_unavailable=True)
        }
        aliases = self._skill_aliases()
        invoked: list[str] = []
        for match in _SKILL_REFERENCE.finditer(text):
            requested = match.group(1)
            name = requested if requested in available else aliases.get(requested, requested)
            if name in available and name not in invoked:
                invoked.append(name)
        return invoked

    def build_explicit_skill_runtime_context(
        self,
        text: str,
    ) -> RuntimeContextBlock | None:
        """Load non-always skills explicitly invoked by the current message."""
        skill_names = self.get_explicitly_invoked_skills(text)
        if not skill_names:
            return None
        always_active = set(self.get_always_skills())
        skill_names = [name for name in skill_names if name not in always_active]
        content = self.load_skills_for_context(skill_names)
        if not content:
            return None
        return RuntimeContextBlock(
            source="explicit_skills",
            content=(
                "[Active Skills — instructions for this user turn]\n"
                f"{content}\n"
                "[/Active Skills]"
            ),
        )

    def build_skills_summary(
        self,
        exclude: set[str] | None = None,
        *,
        workspace: Path | None = None,
    ) -> str:
        """
        Build a summary of all skills (name, description, path, availability).

        This is used for progressive loading - the agent can read the full
        skill content using read_file when needed.

        Args:
            exclude: Set of skill names to omit from the summary.
            workspace: Effective project workspace used to choose safe display paths.

        Returns:
            Markdown-formatted skills summary.
        """
        all_skills = self.list_skills(filter_unavailable=False)
        if not all_skills:
            return ""

        agent_workspace = self.workspace.expanduser().resolve()
        project_workspace = (workspace or self.workspace).expanduser().resolve()
        use_relative_roots = project_workspace == agent_workspace
        sections: list[str] = []
        groups = (
            ("Workspace skills", "workspace", self.workspace_skills),
            ("Agent Plugin skills", "plugin", self.workspace / "plugins"),
            ("Built-in skills", "builtin", self.builtin_skills),
        )
        for label, source, root in groups:
            entries = [
                entry
                for entry in all_skills
                if entry["source"] == source and (not exclude or entry["name"] not in exclude)
            ]
            if not entries:
                continue

            resolved_root = root.expanduser().resolve()
            if use_relative_roots:
                display_root = Path("plugins" if source == "plugin" else "skills")
            else:
                display_root = resolved_root
            lines = [f"### {label} (`{display_root}`)"]
            for entry in entries:
                skill_name = entry["name"]
                meta = self._get_skill_meta(skill_name)
                available = self._check_requirements(meta)
                desc = self.get_skill_description(skill_name)
                suffix = ""
                if not available:
                    missing = self._get_missing_requirements(meta)
                    suffix = f" (unavailable: {missing})" if missing else " (unavailable)"
                relative_path = Path(entry["path"]).relative_to(root).as_posix()
                lines.append(f"- **{skill_name}** — {desc}{suffix}  `{relative_path}`")
            sections.append("\n".join(lines))
        return "\n\n".join(sections)

    def skills_listed_sha(self, exclude: set[str] | None = None) -> str | None:
        """Content hash of the skills ``build_skills_summary`` lists (TP-06).

        First 16 hex chars of sha256 over the sorted ``name:skill_file_sha``
        lines of the same skill set the summary shows (same sources, same
        ``exclude``); ``None`` when it lists nothing. Kept apart from the
        summary so hashing never runs inside prompt rendering. May raise
        (an unreadable file): callers run it inside the provenance boundary.
        """
        listed_sources = {"workspace", "plugin", "builtin"}
        lines = sorted(
            f"{entry['name']}:{skill_file_sha(entry['path'])}"
            for entry in self.list_skills(filter_unavailable=False)
            if entry["source"] in listed_sources
            and (not exclude or entry["name"] not in exclude)
        )
        if not lines:
            return None
        return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _requirement_lists(skill_meta: dict[str, Any]) -> tuple[list[str], list[str]]:
        """Return (bins, env) lists from skill metadata, tolerating null/wrong shapes."""
        requires = cast(dict[str, Any], skill_meta.get("requires") or {})
        if not isinstance(skill_meta.get("requires") or {}, dict):
            return [], []
        bins_raw: object = requires.get("bins") or []
        env_raw: object = requires.get("env") or []
        bins = [value for value in cast(list[object], bins_raw) if isinstance(value, str) and value.strip()] if isinstance(bins_raw, list) else []
        env = [value for value in cast(list[object], env_raw) if isinstance(value, str) and value.strip()] if isinstance(env_raw, list) else []
        return bins, env

    def _get_missing_requirements(self, skill_meta: dict[str, Any]) -> str:
        """Get a description of missing requirements."""
        required_bins, required_env_vars = self._requirement_lists(skill_meta)
        return ", ".join(
            [f"CLI: {command_name}" for command_name in required_bins if not shutil.which(command_name)]
            + [f"ENV: {env_name}" for env_name in required_env_vars if not os.environ.get(env_name)]
        )

    def get_skill_availability(self, name: str) -> tuple[bool, str]:
        """Return whether a skill can run and why not when it cannot."""
        meta = self._get_skill_meta(name)
        available = self._check_requirements(meta)
        return available, "" if available else self._get_missing_requirements(meta)

    def get_skill_requirements(self, name: str) -> dict[str, list[str]]:
        """Return explicit command/env requirements and currently missing entries."""
        bins, env = self._requirement_lists(self._get_skill_meta(name))
        return {
            "bins": bins,
            "env": env,
            "missing_bins": [value for value in bins if not shutil.which(value)],
            "missing_env": [value for value in env if not os.environ.get(value)],
        }

    def skill_exists(self, name: str) -> bool:
        """Whether *name* resolves to an installed, non-disabled skill."""
        return self.load_skill(name) is not None

    def skill_allowed_tools(self, name: str) -> frozenset[str] | None:
        """Parse the skill's ``allowed-tools`` frontmatter field.

        The Agent Skills spec declares the field as space-separated tool
        names; comma-separated strings and YAML lists are accepted too.

        * A skill with no readable frontmatter at all (plain markdown, an
          unknown skill) means no filter.
        * A key that is absent from readable frontmatter means no filter.
        * A field that is present but empty (``allowed-tools:`` bare, an
          explicit YAML ``null``, ``""``, blank, an empty list) parses to an
          **empty allowlist**: the run is scoped to nothing (PR review,
          MIT-1827 -- a bare key is a declaration, not an omission).
        * A field of the wrong shape raises :class:`AllowedToolsError`.
        * A skill whose frontmatter cannot be read at all (unparseable,
          unterminated, or a non-mapping root) raises
          :class:`AllowedToolsError` too: its declared restriction is
          unreadable, and running it unscoped would expose every tool.
        """
        from nanobot.agent.tools.allowed_tools import AllowedToolsError, normalize_allowed_tools

        content = self.load_skill(name)
        if content is None:
            return None
        if skill_frontmatter_is_unparseable(content):
            raise AllowedToolsError(
                f"skill '{name}' has unreadable frontmatter; "
                "its allowed-tools list cannot be read"
            )
        metadata = parse_skill_metadata(content)
        if metadata is None:
            # No frontmatter block at all: the skill declares nothing.
            return None
        if "allowed-tools" not in metadata:
            return None
        if metadata["allowed-tools"] is None:
            # A bare ``allowed-tools:`` key and an explicit YAML null are a
            # declaration with an empty list, not an omission (PR review,
            # MIT-1827): scope the run to nothing instead of everything.
            return frozenset()
        return normalize_allowed_tools(metadata["allowed-tools"])

    def build_skill_turn_metadata(self, name: str) -> dict[str, object]:
        """Turn metadata that scopes a turn to *name*.

        Carries the skill's ``allowed-tools`` filter and, when the skill is
        available and not already always-on, the same explicit-``$skill``
        runtime context block an interactive ``$name`` invocation injects.
        Returns ``{}`` when the skill declares nothing and injects nothing.

        Raises :class:`AllowedToolsError` when the skill's ``allowed-tools``
        field (or its frontmatter) is malformed -- callers fail the request
        instead of starting an unscoped turn.
        """
        from nanobot.agent.tools.allowed_tools import ALLOWED_TOOLS_META_KEY
        from nanobot.runtime_context import RUNTIME_CONTEXT_INPUT_META

        metadata: dict[str, object] = {}
        allowed = self.skill_allowed_tools(name)
        if allowed is not None:
            # Sorted list, not frozenset: turn metadata stays JSON-safe for
            # recovery journaling; the registry normalizes it back to a set.
            # An empty allowlist is carried as an empty list, so "deny all"
            # survives the round trip.
            metadata[ALLOWED_TOOLS_META_KEY] = sorted(allowed)
        elif "allowed-tools" in (self.get_skill_metadata(name) or {}):
            # Defense in depth (PR review, MIT-1827): the skill declared the
            # key but the value resolved to "no allowlist". Unreadable
            # frontmatter already raised above, so this branch is only
            # reachable through a metadata shape ``skill_allowed_tools``
            # treats as absent. Deny all rather than run unscoped.
            metadata[ALLOWED_TOOLS_META_KEY] = []
        block = self.build_explicit_skill_runtime_context(f"${name}")
        if block is not None:
            metadata[RUNTIME_CONTEXT_INPUT_META] = [block]
        return metadata

    def get_skill_description(self, name: str) -> str:
        """Get the description of a skill from its frontmatter."""
        meta = self.get_skill_metadata(name)
        description = meta.get("description") if meta else None
        if isinstance(description, str) and description:
            return description
        return name  # Fallback to skill name

    def _strip_frontmatter(self, content: str) -> str:
        """Remove YAML frontmatter from markdown content."""
        if not content.startswith("---"):
            return content
        match = _STRIP_SKILL_FRONTMATTER.match(content)
        if match:
            return content[match.end():].strip()
        return content

    def _parse_nanobot_metadata(self, raw: object) -> dict[str, Any]:
        """Extract nanobot/openclaw metadata from a frontmatter field.

        ``raw`` may be a dict (already parsed by yaml.safe_load) or a JSON str.
        """
        if isinstance(raw, dict):
            data = cast(dict[str, Any], raw)
        elif isinstance(raw, str):
            try:
                data = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                return {}
        else:
            return {}
        if not isinstance(data, dict):
            return {}
        data_object = cast(dict[str, Any], data)
        payload = data_object.get("nanobot", data_object.get("openclaw", {}))
        return cast(dict[str, Any], payload) if isinstance(payload, dict) else {}

    def _check_requirements(self, skill_meta: dict[str, Any]) -> bool:
        """Check if skill requirements are met (bins, env vars)."""
        required_bins, required_env_vars = self._requirement_lists(skill_meta)
        return all(shutil.which(cmd) for cmd in required_bins) and all(
            os.environ.get(var) for var in required_env_vars
        )

    def _get_skill_meta(self, name: str) -> dict[str, Any]:
        """Get nanobot metadata for a skill (cached in frontmatter)."""
        raw_meta = self.get_skill_metadata(name) or {}
        return self._parse_nanobot_metadata(raw_meta.get("metadata"))

    def get_always_skills(self) -> list[str]:
        """Get skills marked as always=true that meet requirements."""
        return [
            entry["name"]
            for entry in self.list_skills(filter_unavailable=True)
            if (meta := self.get_skill_metadata(entry["name"]) or {})
            and (
                self._parse_nanobot_metadata(meta.get("metadata")).get("always")
                or meta.get("always")
            )
        ]

    def get_skill_metadata(self, name: str) -> dict[str, object] | None:
        """
        Get metadata from a skill's frontmatter.

        Args:
            name: Skill name.

        Returns:
            Metadata dict or None.
        """
        return parse_skill_metadata(self.load_skill(name) or "")
