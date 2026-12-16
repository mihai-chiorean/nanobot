"""Render untrusted text as one literal line inside a Markdown message."""

from __future__ import annotations

MARKDOWN_INLINE_SPECIALS = frozenset(r"\`*_{}[]()<>#+-.!|~")


def markdown_inline_literal(value: str, max_chars: int) -> str:
    """Return ``value`` as one bounded line whose Markdown syntax is inert.

    Whitespace (newlines included) collapses to single spaces, the result is
    cut to ``max_chars`` before escaping, and every inline Markdown special
    character is backslash-escaped, so links, images, HTML tags, code spans
    and emphasis render as the literal characters.
    """
    normalized = " ".join(value.split())[:max_chars]
    return "".join(
        f"\\{char}" if char in MARKDOWN_INLINE_SPECIALS else char
        for char in normalized
    )
