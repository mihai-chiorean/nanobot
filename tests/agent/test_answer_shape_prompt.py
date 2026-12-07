"""Tests for the answer-shape section in the agent identity template.

The section must be present in the rendered identity for every channel,
appear exactly once, and come before the ``## External Content`` section.
"""

from importlib.resources import files as pkg_files

import pytest

from nanobot.agent.context import ContextBuilder

CHANNELS = ["websocket", "telegram", "email", "cli", ""]


# ---------------------------------------------------------------------------
# Template content
# ---------------------------------------------------------------------------


class TestAnswerShapeTemplate:
    def test_template_contains_section_with_direct_answer_phrase(self):
        content = (
            (pkg_files("nanobot") / "templates" / "agent" / "identity.md")
            .read_text(encoding="utf-8")
        )
        assert "## Answer shape" in content
        assert "direct answer in your first sentence" in content

    def test_template_section_comes_before_external_content(self):
        content = (
            (pkg_files("nanobot") / "templates" / "agent" / "identity.md")
            .read_text(encoding="utf-8")
        )
        assert content.index("## Answer shape") < content.index("## External Content")

    def test_template_section_is_outside_channel_conditionals(self):
        content = (
            (pkg_files("nanobot") / "templates" / "agent" / "identity.md")
            .read_text(encoding="utf-8")
        )
        section = content.split("## Answer shape", 1)[1].split("## External Content", 1)[0]
        assert "{% if" not in section
        assert "{% endif %}" not in section


# ---------------------------------------------------------------------------
# Rendered identity
# ---------------------------------------------------------------------------


class TestAnswerShapeRenderedIdentity:
    @pytest.mark.parametrize("channel", CHANNELS)
    def test_identity_contains_section_exactly_once_per_channel(self, tmp_path, channel):
        identity = ContextBuilder(tmp_path)._get_identity(channel=channel)
        assert identity.count("## Answer shape") == 1
        assert "direct answer in your first sentence" in identity

    @pytest.mark.parametrize("channel", CHANNELS)
    def test_identity_section_comes_before_external_content(self, tmp_path, channel):
        identity = ContextBuilder(tmp_path)._get_identity(channel=channel)
        assert identity.index("## Answer shape") < identity.index("## External Content")


# ---------------------------------------------------------------------------
# Full system prompt
# ---------------------------------------------------------------------------


class TestAnswerShapeSystemPrompt:
    def test_build_system_prompt_contains_section(self, tmp_path):
        prompt = ContextBuilder(tmp_path).build_system_prompt()
        assert "## Answer shape" in prompt
        assert "direct answer in your first sentence" in prompt
