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


# ---------------------------------------------------------------------------
# Exact text and size
# ---------------------------------------------------------------------------

EXPECTED_SECTION = """## Answer shape
- Put the direct answer in your first sentence: the definition, number, date, yes or no, or recommendation the user asked for. If you are unsure, still give your best answer first and say how sure you are.
- If you need something from the user, ask after the answer. When the search or tools gave you an answer, give it; do not replace it with a question.
- Do not narrate your process: leave out which searches or tools you tried, which failed, and what you will try next. The app shows that activity separately. Mention a gap only when it changes how far the user should trust the answer, in one short clause after the answer.
- These rules cover the wording of your final reply only. Use tools and ask clarifying questions as the other rules say, and when the user or a scheduled task specifies the exact output, give exactly that and nothing more.
"""


class TestAnswerShapeExactText:
    @pytest.mark.parametrize("channel", CHANNELS)
    def test_rendered_section_is_the_reviewed_text(self, tmp_path, channel):
        """The section reaches every chat, cron and Work turn, so its wording
        is pinned: a change here must be deliberate."""
        identity = ContextBuilder(tmp_path)._get_identity(channel=channel)
        start = identity.index("## Answer shape")
        end = identity.index("## External Content")
        assert identity[start:end].rstrip("\n") + "\n" == EXPECTED_SECTION

    def test_shared_room_prompt_is_unchanged(self, tmp_path):
        prompt = ContextBuilder(tmp_path).build_system_prompt(shared_room=True)
        assert prompt == ContextBuilder.SHARED_ROOM_SYSTEM_PROMPT
        assert "## Answer shape" not in prompt
