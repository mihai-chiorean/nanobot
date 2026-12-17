"""Split a multi-document PDF into one Markdown file per document (MIT-1968).

The tool gathers boundary evidence; the model chooses the page ranges; the
tool enforces full coverage. ``mode="outline"`` returns the evidence a model
needs to pick boundaries (bookmarks, page-label changes, per-page first and
last text lines). ``mode="split"`` validates that the chosen ranges cover
pages 1..total exactly — no gap, no overlap, nothing past the last page —
and writes one Markdown file per document plus an index.
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from nanobot.agent.tools.base import ToolResult, tool_parameters
from nanobot.agent.tools.filesystem import ReadFileTool, _FsTool
from nanobot.agent.tools.schema import (
    ArraySchema,
    IntegerSchema,
    ObjectSchema,
    StringSchema,
    tool_parameters_schema,
)
from nanobot.utils.helpers import safe_filename

_OUTLINE_CHARS = 40_000
_MAX_SPLIT_DOCUMENTS = 200


# ---------------------------------------------------------------------------
# Fixture-grade slug: filesystem-safe, workspace-contained.
# ---------------------------------------------------------------------------


def _slugify(title: str, fallback: str) -> str:
    slug = safe_filename(title).strip().strip(".").strip()
    slug = re.sub(r"\s+", "-", slug)
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", slug)
    slug = re.sub(r"-{2,}", "-", slug).strip("-")
    slug = slug.strip("_-")
    return slug[:80] or fallback


# ---------------------------------------------------------------------------
# Evidence gathering (outline mode).
# ---------------------------------------------------------------------------


def _first_and_last_lines(text: str) -> tuple[list[str], str | None]:
    """The first two non-empty lines and the last non-empty line of a page."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[:2], lines[-1] if lines else None


def _outline_entries(reader: Any) -> list[str]:
    """Flat list of bookmark lines with 1-based page numbers, if any."""
    entries: list[str] = []
    try:
        outline = reader.outline
    except Exception:  # noqa: BLE001 — a damaged outline must not kill the tool
        return ["(bookmarks could not be read)"]
    if not outline:
        return entries

    def walk(items: list[Any]) -> None:
        for item in items:
            if isinstance(item, list):
                walk(item)
                continue
            title = getattr(item, "title", None) or ""
            try:
                page = reader.get_destination_page_number(item)
            except Exception:  # noqa: BLE001 — unresolvable destinations stay listed
                entries.append(f"- {title} (page unknown)")
                continue
            entries.append(f"- {title} (page {page + 1})")

    walk(outline)
    return entries


def _page_label_lines(reader: Any, total_pages: int) -> list[str]:
    """Where the PDF's page labels change (a common bundle boundary hint)."""
    try:
        labels = list(reader.page_labels)
    except Exception:  # noqa: BLE001 — no /PageLabels means no changes to report
        return []
    changes: list[str] = []
    for index in range(1, len(labels)):
        if labels[index] != labels[index - 1] and not (
            labels[index].lstrip("0") == str(index + 1)
            and labels[index - 1].lstrip("0") == str(index)
        ):
            changes.append(f"- page {index + 1}: label changes to {labels[index]!r}")
    if total_pages and not changes:
        return ["(page labels are continuous 1..%d)" % total_pages]
    return changes


class DocumentSplitError(Exception):
    """The requested ranges do not cover pages 1..total exactly."""


def _validate_coverage(documents: list[tuple[str, int, int]], total_pages: int) -> list[str]:
    """Return the human-readable coverage errors, or an empty list when clean.

    Every failure names the pages involved, so no page can be silently left
    out and the model can correct the ranges in one step.
    """
    errors: list[str] = []
    expected = 1
    for index, (title, start, end) in enumerate(documents, 1):
        if start < 1 or end < start:
            errors.append(
                f"Document {index} ({title!r}): pages {start}-{end} is not a valid "
                "1-based range (end must be >= start)."
            )
            continue
        if start > expected:
            missing = f"{expected}" if start - expected == 1 else f"{expected}-{start - 1}"
            errors.append(f"Gap: pages {missing} are not covered by any document.")
        elif start < expected:
            overlap_start = start
            overlap_end = min(end, expected - 1)
            errors.append(
                f"Overlap: pages {overlap_start}-{overlap_end} are covered by more "
                "than one document."
            )
        expected = max(expected, end + 1)
    for index, (_title, _start, end) in enumerate(documents, 1):
        if end > total_pages:
            errors.append(
                f"Document {index}: range ends at page {end}, past the last page ({total_pages})."
            )
    if expected <= total_pages:
        missing = f"{expected}" if total_pages == expected else f"{expected}-{total_pages}"
        errors.append(f"Gap: pages {missing} are not covered by any document.")
    return errors


# ---------------------------------------------------------------------------
# The tool.
# ---------------------------------------------------------------------------


@tool_parameters(
    tool_parameters_schema(
        mode=StringSchema(
            "'outline' to see the document boundaries, then 'split' to write the files."
        ),
        path=StringSchema("Path to the PDF file"),
        documents=ArraySchema(
            items=ObjectSchema(
                title=StringSchema("Document title, used as the Markdown heading and file name"),
                start_page=IntegerSchema(description="1-based first page, inclusive"),
                end_page=IntegerSchema(description="1-based last page, inclusive"),
                required=["title", "start_page", "end_page"],
            ),
            description=(
                "mode='split' only: ordered list of {title, start_page, end_page} "
                "covering pages 1 to the last page exactly — contiguous, "
                "non-overlapping, no gaps."
            ),
            min_items=1,
        ),
        required=["mode", "path"],
    )
)
class SplitDocumentTool(_FsTool):
    """Split a multi-document PDF into per-document Markdown files."""

    _scopes = {"core", "subagent", "memory"}

    _MAX_PDF_PAGES = 20  # read_file's window; outline evidence is gathered per page
    # Same per-file cap read_file applies before opening anything; a PDF that
    # read_file refuses must be refused here with the same message shape.
    _MAX_FILE_SIZE_BYTES = ReadFileTool._MAX_FILE_SIZE_BYTES

    def cast_params(self, params: dict[str, Any]) -> dict[str, Any]:
        """Normalize whole-number floats in ``documents`` to ints before validation.

        Some providers emit ``start_page: 13.0`` for an integer parameter; the
        shared schema cast only handles strings, and a float would otherwise
        fail validation with a confusing type error.
        """
        casted = super().cast_params(params)
        documents = casted.get("documents") if isinstance(casted, dict) else None
        if isinstance(documents, list):
            normalized: list[Any] = []
            for item in documents:
                if isinstance(item, dict):
                    item = {
                        key: (
                            int(value)
                            if isinstance(value, float)
                            and value.is_integer()
                            and key in {"start_page", "end_page"}
                            else value
                        )
                        for key, value in item.items()
                    }
                normalized.append(item)
            casted["documents"] = normalized
        return casted

    @property
    def name(self) -> str:
        return "split_document"

    @property
    def description(self) -> str:
        return (
            "Split a multi-document PDF (one file bundling several documents) into one "
            "Markdown file per document, with checked full page coverage. First run "
            "mode='outline' to see total pages, bookmarks, page-label changes and each "
            "page's first/last lines; then run mode='split' with documents=[{title, "
            "start_page, end_page}] whose ranges must cover pages 1..total exactly. "
            "Files land under documents/<pdf-stem>/ with an index.md. Afterwards review "
            "one document file at a time with read_file, reading each file to its end "
            "before moving to the next, cite the original PDF page numbers in your "
            "final answer, and never claim to have reviewed a document file you have "
            "not read to the end."
        )

    async def execute(
        self,
        mode: str | None = None,
        path: str | None = None,
        documents: Any = None,
        **kwargs: Any,
    ) -> str:
        try:
            if mode not in {"outline", "split"}:
                return ToolResult.error("Error: mode must be 'outline' or 'split'.")
            if not path:
                return ToolResult.error("Error: path to a PDF file is required.")
            if not path.lower().endswith(".pdf"):
                return ToolResult.error(f"Error: {path} is not a PDF file (expected a .pdf path).")
            fp = self._resolve_read(path)
            if not fp.exists():
                return ToolResult.error(f"Error: File not found: {path}")
            if not fp.is_file():
                return ToolResult.error(f"Error: Not a file: {path}")
            file_size = fp.stat().st_size
            if file_size > self._MAX_FILE_SIZE_BYTES:
                size_mib = file_size / (1024 * 1024)
                max_mib = self._MAX_FILE_SIZE_BYTES // (1024 * 1024)
                return ToolResult.error(
                    f"Error: File too large to read ({size_mib:.1f} MiB). Maximum is {max_mib} MiB."
                )
            if mode == "outline":
                return self._outline(fp, path)
            return await self._split(fp, path, documents)
        except PermissionError as e:
            return ToolResult.error(f"Error: {e}")
        except Exception as e:
            return ToolResult.error(f"Error splitting document: {e}")

    # -- outline ------------------------------------------------------------

    def _outline(self, fp: Path, original: str) -> str:
        from pypdf import PdfReader

        from nanobot.utils.document import (
            PdfPasswordRequiredError,
            PdfSafetyError,
            extract_pdf_pages,
        )

        try:
            extraction = extract_pdf_pages(
                fp,
                max_pages=self._MAX_PDF_PAGES,
                max_chars=1,
            )
        except PdfPasswordRequiredError:
            return ToolResult.error(
                "Error reading PDF: This PDF is password protected. Ask the user for its password."
            )
        except PdfSafetyError as e:
            return ToolResult.error(f"Error reading PDF: {e}")
        except Exception as e:
            return ToolResult.error(f"Error reading PDF: {e}")
        total_pages = extraction.total_pages
        if total_pages <= 0:
            return f"PDF has no pages: {original}"

        reader = PdfReader(fp, strict=False)
        lines: list[str] = [f"PDF: {original}", f"Total pages: {total_pages}"]

        bookmarks = _outline_entries(reader)
        lines.append("Bookmarks:" if bookmarks else "Bookmarks: (none)")
        lines.extend(bookmarks or [])

        labels = _page_label_lines(reader, total_pages)
        lines.append("Page labels:" if labels else "Page labels: (continuous)")
        lines.extend(labels or [])

        lines.append("Per page (first 2 lines / last line):")
        # The whole outline — preamble and per-page evidence — stays within
        # _OUTLINE_CHARS; the budget counts the rendered output, not one section.
        evidence_budget = _OUTLINE_CHARS - len("\n".join(lines)) - 1
        cut = False
        index = 0
        for index in range(total_pages):
            try:
                text = reader.pages[index].extract_text() or ""
            except Exception:  # noqa: BLE001 — one bad page must not hide the rest
                text = ""
            first, last = _first_and_last_lines(text)
            entry = f"  p{index + 1}: {' | '.join(first) if first else '(no text)'}"
            if last and (not first or last != first[-1]):
                entry += f"  [last: {last}]"
            if evidence_budget - len(entry) - 1 < 0:
                cut = True
                break
            evidence_budget -= len(entry) + 1
            lines.append(entry)
        if cut:
            shown_to = index  # first dropped page (0-based) == last shown 1-based
            lines.append(
                f"(outline truncated at ~{_OUTLINE_CHARS} chars; showing evidence "
                f"for pages 1-{shown_to} of {total_pages})"
            )
        text = "\n".join(lines)
        if len(text) > _OUTLINE_CHARS - 40:  # leave room for the truncation marker
            # A single evidence line longer than the whole budget: cut the
            # rendered output itself so the bound always holds.
            text = text[: _OUTLINE_CHARS - 40] + f"... (truncated at {_OUTLINE_CHARS} chars)"
        return text

    # -- split --------------------------------------------------------------

    def _documents_from(self, raw: Any) -> list[tuple[str, int, int]]:
        # Some providers deliver array parameters as an encoded JSON string;
        # the registry only coerces a whole-payload string, so parse here too.
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except json.JSONDecodeError as e:
                raise ValueError("documents is not valid JSON.") from e
        if not isinstance(raw, list) or not raw:
            raise ValueError("documents must be a list of {title, start_page, end_page} objects.")
        result: list[tuple[str, int, int]] = []
        for item in raw[:_MAX_SPLIT_DOCUMENTS]:
            if not isinstance(item, dict):
                raise ValueError("each document must be an object with title, start_page, end_page")
            title = item.get("title")
            start = item.get("start_page")
            end = item.get("end_page")
            if not isinstance(title, str) or not title.strip():
                raise ValueError("each document needs a non-empty title string")
            if isinstance(start, float) and start.is_integer():
                start = int(start)
            if isinstance(end, float) and end.is_integer():
                end = int(end)
            if not isinstance(start, int) or not isinstance(end, int):
                raise ValueError(f"document {title!r} needs integer start_page and end_page")
            result.append((title.strip(), start, end))
        return result

    def _write_dir(self, pdf_path: Path) -> Path:
        """The workspace-resolved output directory for this PDF's files."""
        stem = _slugify(pdf_path.stem, "document")
        return self._resolve_write(f"documents/{stem}")

    async def _split(self, fp: Path, original: str, documents_raw: Any) -> str:
        try:
            documents = self._documents_from(documents_raw)
        except (ValueError, TypeError) as e:
            return ToolResult.error(f"Error: {e}")

        from pypdf import PdfReader

        from nanobot.utils.document import PdfSafetyError

        try:
            reader = PdfReader(fp, strict=False)
            if reader.is_encrypted:
                return ToolResult.error(
                    "Error reading PDF: This PDF is password protected. "
                    "Ask the user for its password."
                )
            total_pages = len(reader.pages)
        except PdfSafetyError as e:
            return ToolResult.error(f"Error reading PDF: {e}")
        except Exception as e:
            return ToolResult.error(f"Error reading PDF: {e}")

        if total_pages == 0:
            return ToolResult.error(f"Error reading PDF: {original} has no pages.")

        errors = _validate_coverage(documents, total_pages)
        if errors:
            return ToolResult.error(
                "Error: the document ranges do not cover pages 1-%d exactly.\n" % total_pages
                + "\n".join(errors)
                + "\nAdjust the ranges so they are contiguous from page 1 to page "
                "%d with no gaps or overlaps." % total_pages
            )

        try:
            out_dir = self._write_dir(fp)
        except PermissionError as e:
            return ToolResult.error(f"Error: {e}")
        out_dir.mkdir(parents=True, exist_ok=True)

        index_rows: list[dict[str, Any]] = []
        for number, (title, start, end) in enumerate(documents, 1):
            slug = _slugify(title, f"document-{number:02d}")
            name = f"{number:02d}-{slug}.md"
            parts: list[str] = [f"# {title}", f"Source: {fp.name}, pages {start}–{end}", ""]
            for page in range(start, end + 1):
                try:
                    text = (reader.pages[page - 1].extract_text() or "").strip()
                except Exception:  # noqa: BLE001 — a damaged page still gets its marker
                    text = ""
                parts.append(f"--- Page {page} ---")
                if text:
                    parts.append(text)
                else:
                    parts.append("(no extractable text; may be a scan)")
            content = "\n".join(parts).rstrip() + "\n"
            target = self._resolve_write(f"documents/{out_dir.name}/{name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            self._file_states.record_write(target)
            index_rows.append(
                {
                    "file": name,
                    "title": title,
                    "pages": f"{start}–{end}",
                    "chars": len(content),
                }
            )

        index_text = self._render_index(original, total_pages, index_rows)
        index_target = self._resolve_write(f"documents/{out_dir.name}/index.md")
        index_target.write_text(index_text, encoding="utf-8")
        self._file_states.record_write(index_target)
        return index_text

    def _render_index(self, original: str, total_pages: int, rows: list[dict[str, Any]]) -> str:
        lines = [
            f"# Split index: {original}",
            "",
            "| File | Title | Pages | Characters | Est. tokens |",
            "| --- | --- | --- | --- | --- |",
        ]
        for row in rows:
            lines.append(
                f"| {row['file']} | {row['title']} | {row['pages']} "
                f"| {row['chars']} | {row['chars'] // 4} |"
            )
        lines.append("")
        lines.append(f"Pages covered: 1–{total_pages} of {total_pages}")
        lines.append("")
        lines.append(
            "Review one document file at a time with read_file, reading each to "
            "its end before moving on. Cite the original PDF page numbers in your "
            "final answer. Never claim to have reviewed a document file you have "
            "not read to the end."
        )
        return "\n".join(lines)
