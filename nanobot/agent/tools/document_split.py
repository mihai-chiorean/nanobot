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
import shutil
import tempfile
from pathlib import Path
from typing import Any, cast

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
# MIT-1968 review: the bookmark walk and the page-label scan are bounded
# before any output is built, so a hostile outline cannot blow the budget.
_MAX_BOOKMARKS = 500
_MAX_BOOKMARK_DEPTH = 10
# Same order of size as read_file's per-file cap: the whole bundle a split
# writes is bounded, and the cap is checked before anything is written.
_MAX_SPLIT_TOTAL_CHARS = ReadFileTool._MAX_FILE_SIZE_BYTES // 4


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


def _validate_title(title: str) -> str | None:
    """The index-table rejection for an unrenderable title, or None when fine.

    MIT-1968 review: a title with a newline breaks the table into two rows
    and a lone ``|`` splits cells; newlines are rejected outright and ``|``
    and ``\\`` are escaped where the title is rendered.
    """
    if "\n" in title or "\r" in title:
        return f"Document title {title!r} must be a single line (no newlines)."
    return None


def _escape_table_cell(title: str) -> str:
    """Escape a title for one row of the index's Markdown table."""
    return title.replace("\\", "\\\\").replace("|", "\\|")


def _escape_heading(title: str) -> str:
    """Escape a title used as the file's ``# `` heading (no injected headings)."""
    return title.replace("#", "\\#")


# ---------------------------------------------------------------------------
# Evidence gathering (outline mode).
# ---------------------------------------------------------------------------


def _first_and_last_lines(text: str) -> tuple[list[str], str | None]:
    """The first two non-empty lines and the last non-empty line of a page."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[:2], lines[-1] if lines else None


def _page_texts_from_extraction(
    extraction: Any,
    window_start: int,
    window_end: int,
) -> dict[int, str]:
    """Split a shared-extractor window back into per-page texts.

    ``extract_pdf_pages`` renders one bounded block with ``--- Page N ---``
    markers. The outline needs each page's lines separately, so the window's
    markers are parsed back out; the collector only ever drops whole pages
    when the budget cuts (its contract), and a dropped page simply yields no
    entry here — the outline then shows it as "(no text)". No page text is
    ever produced outside ``extract_pdf_pages``.
    """
    texts: dict[int, str] = {}
    marker = "--- Page "
    current: int | None = None
    chunks: list[str] = []
    for line in extraction.text.splitlines():
        stripped = line.strip()
        if stripped.startswith(marker) and stripped.endswith(" ---"):
            if current is not None:
                texts[current] = "\n".join(chunks).strip()
            try:
                current = int(stripped[len(marker) : -len(" ---")])
            except ValueError:
                current = None
            chunks = []
            continue
        if current is not None:
            chunks.append(line)
    if current is not None:
        texts[current] = "\n".join(chunks).strip()
    # Markers are 1-based; keep only the requested window (0-based keys).
    return {page - 1: text for page, text in texts.items() if window_start <= page - 1 < window_end}


def _last_shown_page(lines: list[str]) -> int:
    """The 1-based page number of the last per-page evidence line appended."""
    for line in reversed(lines):
        stripped = line.strip()
        if stripped.startswith("p") and ":" in stripped:
            digits = stripped[1 : stripped.index(":")]
            if digits.isdigit():
                return int(digits)
    return 0


def _outline_entries(reader: Any) -> tuple[list[str], bool]:
    """Flat list of bookmark lines with 1-based page numbers, if any.

    The walk is bounded in depth and count (MIT-1968 review): a hostile or
    pathological outline cannot blow the output budget. The second return
    value says the bound cut entries, so the caller can disclose the cut.
    """
    entries: list[str] = []
    try:
        outline = reader.outline
    except Exception:  # noqa: BLE001 — a damaged outline must not kill the tool
        return ["(bookmarks could not be read)"], False
    if not outline:
        return entries, False

    def walk(items: list[Any], depth: int) -> bool:
        cut = False
        for item in items:
            if len(entries) >= _MAX_BOOKMARKS or depth > _MAX_BOOKMARK_DEPTH:
                return True
            if isinstance(item, list):
                if walk(cast(list[Any], item), depth + 1):
                    cut = True
                    if len(entries) >= _MAX_BOOKMARKS or depth > _MAX_BOOKMARK_DEPTH:
                        return True
                continue
            title = getattr(item, "title", None) or ""
            try:
                page = reader.get_destination_page_number(item)
            except Exception:  # noqa: BLE001 — unresolvable destinations stay listed
                entries.append(f"- {title} (page unknown)")
                continue
            entries.append(f"- {title} (page {page + 1})")
        return cut

    cut = walk(outline, 0)
    if cut:
        entries.append(
            f"(bookmarks truncated at {_MAX_BOOKMARKS} entries / "
            f"{_MAX_BOOKMARK_DEPTH} nesting levels)"
        )
    return entries, cut


def _page_label_lines(reader: Any, total_pages: int) -> list[str]:
    """Where the PDF's page labels change (a common bundle boundary hint).

    The scan runs over the label list bounded by the page count before any
    output is built (MIT-1968 review); ``page_labels`` itself is capped by
    the reader's page tree, which ``len(reader.pages)`` already bounds.
    """
    try:
        labels = list(reader.page_labels)
    except Exception:  # noqa: BLE001 — no /PageLabels means no changes to report
        return []
    # A label list longer than the page tree is pathological; scan the first
    # total_pages entries only.
    labels = labels[:total_pages] if total_pages else labels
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
                start_page=IntegerSchema(description="1-based first page, inclusive", minimum=1),
                end_page=IntegerSchema(description="1-based last page, inclusive", minimum=1),
                required=["title", "start_page", "end_page"],
            ),
            description=(
                "mode='split' only: ordered list of {title, start_page, end_page} "
                "covering pages 1 to the last page exactly — contiguous, "
                "non-overlapping, no gaps."
            ),
            min_items=1,
            max_items=_MAX_SPLIT_DOCUMENTS,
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
            for item in cast(list[Any], documents):
                if isinstance(item, dict):
                    entry = cast(dict[str, Any], item)
                    item = {
                        key: (
                            int(value)
                            if isinstance(value, float)
                            and value.is_integer()
                            and key in {"start_page", "end_page"}
                            else value
                        )
                        for key, value in entry.items()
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
            # The same authorization chain read_file runs — device blacklist,
            # sensitive paths raw + resolved, per-instance read denials — so a
            # PDF read_file refuses (e.g. `.env.pdf`) is refused here too with
            # the identical message (MIT-1968 review).
            fp, authorization_error = self._authorize_read(path)
            if authorization_error is not None:
                return ToolResult.error(authorization_error)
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
            extract_pdf_pages,
        )

        def read_pdf_error(e: Exception) -> str:
            if isinstance(e, PdfPasswordRequiredError):
                return (
                    "Error reading PDF: This PDF is password protected. "
                    "Ask the user for its password."
                )
            return f"Error reading PDF: {e}"

        try:
            extraction = extract_pdf_pages(
                fp,
                max_pages=self._MAX_PDF_PAGES,
                max_chars=1,
            )
        except Exception as e:  # noqa: BLE001 — mapped below, matching read_file
            return ToolResult.error(read_pdf_error(e))
        total_pages = extraction.total_pages
        if total_pages <= 0:
            return f"PDF has no pages: {original}"

        reader = PdfReader(fp, strict=False)
        lines: list[str] = [f"PDF: {original}", f"Total pages: {total_pages}"]

        bookmarks, _bookmarks_cut = _outline_entries(reader)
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
        while index < total_pages:
            # Every page's text comes from the shared extractor (MIT-1968
            # review), so the per-page limits in nanobot/utils/document.py —
            # the content-stream cap that raises PdfSafetyError — cover every
            # page, not just the first one the initial probe touched.
            window_end = min(index + self._MAX_PDF_PAGES, total_pages)
            try:
                page_extraction = extract_pdf_pages(
                    fp,
                    pages=f"{index + 1}-{window_end}",
                    max_pages=self._MAX_PDF_PAGES,
                    max_chars=_OUTLINE_CHARS,
                )
            except Exception as e:  # noqa: BLE001 — mapped below, matching read_file
                return ToolResult.error(read_pdf_error(e))
            page_texts = _page_texts_from_extraction(page_extraction, index, window_end)
            for page_index in range(index, window_end):
                text = page_texts.get(page_index, "")
                first, last = _first_and_last_lines(text)
                entry = f"  p{page_index + 1}: {' | '.join(first) if first else '(no text)'}"
                if last and (not first or last != first[-1]):
                    entry += f"  [last: {last}]"
                if evidence_budget - len(entry) - 1 < 0:
                    cut = True
                    index = total_pages  # stop the outer loop too
                    break
                evidence_budget -= len(entry) + 1
                lines.append(entry)
            if cut:
                break
            index = window_end
        if cut:
            shown_to = _last_shown_page(lines)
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
        items = cast(list[Any], raw)
        if len(items) > _MAX_SPLIT_DOCUMENTS:
            # MIT-1968 review: only raw[:200] used to be validated, so a
            # 201st range silently disappeared (or a valid 201-range list
            # got a misleading gap error). Reject explicitly; the schema
            # declares the same maxItems.
            raise ValueError(
                f"documents has {len(items)} entries; at most {_MAX_SPLIT_DOCUMENTS} "
                "are supported per split."
            )
        result: list[tuple[str, int, int]] = []
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("each document must be an object with title, start_page, end_page")
            title = cast(dict[str, Any], item).get("title")
            start = cast(dict[str, Any], item).get("start_page")
            end = cast(dict[str, Any], item).get("end_page")
            if not isinstance(title, str) or not title.strip():
                raise ValueError("each document needs a non-empty title string")
            title = title.strip()
            title_error = _validate_title(title)
            if title_error is not None:
                raise ValueError(title_error)
            # bool is an int subclass; True used to pass isinstance(value, int)
            # and land as page 1 (MIT-1968 review).
            if isinstance(start, float) and start.is_integer():
                start = int(start)
            if isinstance(end, float) and end.is_integer():
                end = int(end)
            if isinstance(start, bool) or isinstance(end, bool):
                raise ValueError(f"document {title!r} needs integer start_page and end_page")
            if not isinstance(start, int) or not isinstance(end, int):
                raise ValueError(f"document {title!r} needs integer start_page and end_page")
            result.append((title, start, end))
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

        from nanobot.utils.document import (
            PdfPasswordRequiredError,
            extract_pdf_pages,
        )

        def read_pdf_error(e: Exception) -> str:
            if isinstance(e, PdfPasswordRequiredError):
                return (
                    "Error reading PDF: This PDF is password protected. "
                    "Ask the user for its password."
                )
            return f"Error reading PDF: {e}"

        try:
            reader = PdfReader(fp, strict=False)
            if reader.is_encrypted:
                return ToolResult.error(
                    "Error reading PDF: This PDF is password protected. "
                    "Ask the user for its password."
                )
            total_pages = len(reader.pages)
        except Exception as e:  # noqa: BLE001 — mapped below, matching read_file
            return ToolResult.error(read_pdf_error(e))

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

        # Render every document file's content in memory first. Each page's
        # text comes from the shared extractor (MIT-1968 review), so
        # PdfSafetyError covers every page; the whole bundle is capped and
        # the cap is checked *before* anything is written.
        rendered: list[tuple[str, str, str, int, int]] = []  # name, title, content, start, end
        total_chars = 0
        for number, (title, start, end) in enumerate(documents, 1):
            slug = _slugify(title, f"document-{number:02d}")
            name = f"{number:02d}-{slug}.md"
            parts: list[str] = [
                f"# {_escape_heading(title)}",
                f"Source: {fp.name}, pages {start}–{end}",
                "",
            ]
            page_index = start - 1
            while page_index < end:
                window_end = min(page_index + self._MAX_PDF_PAGES, end)
                try:
                    page_extraction = extract_pdf_pages(
                        fp,
                        pages=f"{page_index + 1}-{window_end + 1}",
                        max_pages=self._MAX_PDF_PAGES,
                        max_chars=_MAX_SPLIT_TOTAL_CHARS,
                    )
                except Exception as e:  # noqa: BLE001 — mapped below, matching read_file
                    return ToolResult.error(read_pdf_error(e))
                page_texts = _page_texts_from_extraction(page_extraction, page_index, window_end)
                for page in range(page_index + 1, window_end + 1):
                    text = page_texts.get(page - 1, "").strip()
                    parts.append(f"--- Page {page} ---")
                    if text:
                        parts.append(text)
                    else:
                        parts.append("(no extractable text; may be a scan)")
                page_index = window_end
            content = "\n".join(parts).rstrip() + "\n"
            total_chars += len(content)
            if total_chars > _MAX_SPLIT_TOTAL_CHARS:
                limit_mib = _MAX_SPLIT_TOTAL_CHARS // (1024 * 1024)
                return ToolResult.error(
                    f"Error: the split bundle exceeds the {limit_mib} MiB total "
                    f"character cap ({total_chars} characters for {len(documents)} "
                    "documents). Split the PDF into smaller bundles."
                )
            rendered.append((name, title, content, start, end))

        index_rows: list[dict[str, Any]] = []
        try:
            out_dir, written_dir = self._prepare_bundle_dir(fp)
        except PermissionError as e:
            return ToolResult.error(f"Error: {e}")
        try:
            for name, title, content, start, end in rendered:
                target = out_dir / name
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

            index_text = self._render_index(original, total_pages, index_rows, written_dir)
            index_target = out_dir / "index.md"
            index_target.write_text(index_text, encoding="utf-8")
            self._file_states.record_write(index_target)
            # One atomic rename into place: a failure before this point left
            # only the temporary directory behind, and the rename publishes
            # the whole bundle at once (MIT-1968 review).
            out_dir.rename(written_dir)
        except Exception:
            shutil.rmtree(out_dir, ignore_errors=True)
            raise
        return index_text

    def _prepare_bundle_dir(self, pdf_path: Path) -> tuple[Path, Path]:
        """Create the temporary bundle directory and its final location.

        Returns ``(temp_dir, final_dir)``. The temp directory is a sibling
        under the resolved ``documents/`` write root; ``final_dir`` is the
        first unused ``<stem>``, ``<stem>-2``, ``<stem>-3`` … so an existing
        bundle is never touched (MIT-1968 review).
        """
        stem = _slugify(pdf_path.stem, "document")
        documents_root = self._resolve_write("documents")
        documents_root.mkdir(parents=True, exist_ok=True)
        final_dir = documents_root / stem
        candidate_number = 2
        while final_dir.exists():
            final_dir = documents_root / f"{stem}-{candidate_number}"
            candidate_number += 1
        temp_dir = Path(tempfile.mkdtemp(prefix=f".{stem}-", dir=documents_root))
        return temp_dir, final_dir

    def _render_index(
        self,
        original: str,
        total_pages: int,
        rows: list[dict[str, Any]],
        written_dir: Path | None = None,
    ) -> str:
        lines = [
            f"# Split index: {original}",
            "",
            "| File | Title | Pages | Characters | Est. tokens |",
            "| --- | --- | --- | --- | --- |",
        ]
        for row in rows:
            lines.append(
                f"| {row['file']} | {_escape_table_cell(row['title'])} | {row['pages']} "
                f"| {row['chars']} | {row['chars'] // 4} |"
            )
        lines.append("")
        lines.append(f"Pages covered: 1–{total_pages} of {total_pages}")
        if written_dir is not None:
            lines.append(f"Written to: {written_dir}")
        lines.append("")
        lines.append(
            "Review one document file at a time with read_file, reading each to "
            "its end before moving on. Cite the original PDF page numbers in your "
            "final answer. Never claim to have reviewed a document file you have "
            "not read to the end."
        )
        return "\n".join(lines)
