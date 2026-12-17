"""Tests for the split_document tool (MIT-1968).

A multi-document PDF bundle is split into one Markdown file per document,
with the tool enforcing that the chosen ranges cover pages 1..total exactly.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from nanobot.agent.tools.context import RequestContext, request_context
from nanobot.agent.tools.document_split import SplitDocumentTool
from nanobot.agent.tools.read_only import READ_ONLY_META_KEY
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.agent.turn_authority import TurnAuthority

# ---------------------------------------------------------------------------
# Fixture builder: a 3-document bundle (12 + 30 + 5 pages). Each document's
# first page carries its title, every page carries a unique marker and a
# "Page k of n" footer that resets per document, so true boundaries are
# visible in the outline evidence.
# ---------------------------------------------------------------------------

DOCS: list[tuple[str, int]] = [("Document A", 12), ("Document B", 30), ("Document C", 5)]
TOTAL_PAGES = sum(count for _title, count in DOCS)


def make_bundle_pdf(path: Path, *, blank_pages: set[int] | None = None) -> None:
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    blank_pages = blank_pages or set()

    def add_page(writer: PdfWriter, lines: list[str]) -> None:
        page = writer.add_blank_page(width=300, height=900)
        if not lines:
            return
        ops = ["BT /F1 12 Tf 10 860 Td"]
        for line in lines:
            ops.append(f"({line}) Tj 0 -14 Td")
        ops.append("ET")
        stream = DecodedStreamObject()
        stream.set_data(" ".join(ops).encode())
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
        )
        page[NameObject("/Contents")] = writer._add_object(stream)

    writer = PdfWriter()
    page_no = 0
    for title, count in DOCS:
        for within in range(1, count + 1):
            page_no += 1
            lines: list[str] = []
            if within == 1:
                lines.append(title)
            lines.append(f"PAGE-{page_no:03d}-MARKER")
            lines.append(f"Page {within} of {count}")
            add_page(writer, [] if page_no in blank_pages else lines)
    writer.write(path)


def _split_tool(workspace: Path) -> SplitDocumentTool:
    return SplitDocumentTool(workspace=workspace, allowed_dir=workspace)


def _true_ranges() -> list[dict[str, object]]:
    ranges: list[dict[str, object]] = []
    start = 1
    for title, count in DOCS:
        ranges.append({"title": title, "start_page": start, "end_page": start + count - 1})
        start += count
    return ranges


@pytest.fixture()
def bundle(tmp_path: Path) -> Path:
    pdf = tmp_path / "bundle.pdf"
    make_bundle_pdf(pdf)
    return pdf


# ---------------------------------------------------------------------------
# Outline mode
# ---------------------------------------------------------------------------


class TestOutline:
    @pytest.mark.asyncio
    async def test_outline_returns_total_pages_and_titles(
        self, bundle: Path, tmp_path: Path
    ) -> None:
        result = await _split_tool(tmp_path).execute(mode="outline", path=str(bundle))
        assert f"Total pages: {TOTAL_PAGES}" in result
        assert "Document A" in result
        assert "Document B" in result
        assert "Document C" in result

    @pytest.mark.asyncio
    async def test_outline_shows_footer_resets_at_true_boundaries(
        self, bundle: Path, tmp_path: Path
    ) -> None:
        result = await _split_tool(tmp_path).execute(mode="outline", path=str(bundle))
        # Document A's last page footer, then Document B's first page footer.
        assert "Page 12 of 12" in result
        b_first = result.index("Page 1 of 30")
        assert b_first > result.index("Page 12 of 12")
        c_first = result.index("Page 1 of 5")
        assert c_first > result.index("Page 30 of 30")
        # The running titles appear in the per-page evidence lines.
        assert "p13:" in result
        assert "p43:" in result

    @pytest.mark.asyncio
    async def test_outline_reports_bookmarks_with_page_numbers(self, tmp_path: Path) -> None:
        from pypdf import PdfReader, PdfWriter

        pdf = tmp_path / "bookmarked.pdf"
        make_bundle_pdf(pdf)
        writer = PdfWriter()
        writer.append(str(pdf))
        writer.add_outline_item("Part One", 0)
        writer.add_outline_item("Part Two", 12)
        outlined = tmp_path / "outlined.pdf"
        with open(outlined, "wb") as fh:
            writer.write(fh)
        result = await _split_tool(tmp_path).execute(mode="outline", path=str(outlined))
        assert "- Part One (page 1)" in result
        assert "- Part Two (page 13)" in result
        assert PdfReader(str(outlined)).outline  # the fixture itself has bookmarks

    @pytest.mark.asyncio
    async def test_outline_is_bounded_and_discloses_truncation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import nanobot.agent.tools.document_split as mod

        pdf = tmp_path / "big.pdf"
        make_bundle_pdf(pdf)
        # With the default budget the 47-page bundle fits; shrink it and the
        # outline must cut its evidence and say so.
        full = await _split_tool(tmp_path).execute(mode="outline", path=str(pdf))
        assert len(full) < mod._OUTLINE_CHARS
        assert "truncated" not in full
        monkeypatch.setattr(mod, "_OUTLINE_CHARS", 1_500)
        result = await _split_tool(tmp_path).execute(mode="outline", path=str(pdf))
        assert len(result) < 1_500
        assert "truncated" in result

    @pytest.mark.asyncio
    async def test_outline_refuses_missing_file_and_non_pdf(self, tmp_path: Path) -> None:
        tool = _split_tool(tmp_path)
        result = await tool.execute(mode="outline", path=str(tmp_path / "nope.pdf"))
        assert "not found" in str(result).lower()
        other = tmp_path / "notes.txt"
        other.write_text("plain text")
        result = await tool.execute(mode="outline", path=str(other))
        assert "pdf" in str(result).lower()

    @pytest.mark.asyncio
    async def test_outline_refuses_mode_and_path_errors(self, bundle: Path, tmp_path: Path) -> None:
        tool = _split_tool(tmp_path)
        result = await tool.execute(mode="bogus", path=str(bundle))
        assert "mode must be" in str(result)
        result = await tool.execute(mode="outline")
        assert "path" in str(result).lower()


# ---------------------------------------------------------------------------
# Split mode: happy path
# ---------------------------------------------------------------------------


class TestSplit:
    @pytest.mark.asyncio
    async def test_split_writes_three_files_plus_index(self, bundle: Path, tmp_path: Path) -> None:
        result = await _split_tool(tmp_path).execute(
            mode="split", path=str(bundle), documents=_true_ranges()
        )
        out_dir = tmp_path / "documents" / "bundle"
        files = sorted(p.name for p in out_dir.iterdir())
        assert files == [
            "01-Document-A.md",
            "02-Document-B.md",
            "03-Document-C.md",
            "index.md",
        ]
        assert "Pages covered: 1–47 of 47" in str(result)
        # The tool returns the index text.
        assert str(result) == (out_dir / "index.md").read_text(encoding="utf-8")

    @pytest.mark.asyncio
    async def test_concatenated_files_yield_every_page_marker_exactly_once_in_order(
        self, bundle: Path, tmp_path: Path
    ) -> None:
        await _split_tool(tmp_path).execute(
            mode="split", path=str(bundle), documents=_true_ranges()
        )
        out_dir = tmp_path / "documents" / "bundle"
        combined = "\n".join(
            (out_dir / name).read_text(encoding="utf-8")
            for name in ("01-Document-A.md", "02-Document-B.md", "03-Document-C.md")
        )
        markers = re.findall(r"--- Page (\d+) ---", combined)
        assert [int(m) for m in markers] == list(range(1, TOTAL_PAGES + 1))
        for page in range(1, TOTAL_PAGES + 1):
            assert combined.count(f"PAGE-{page:03d}-MARKER") == 1, f"page {page} marker"

    @pytest.mark.asyncio
    async def test_each_file_has_title_heading_and_source_line(
        self, bundle: Path, tmp_path: Path
    ) -> None:
        await _split_tool(tmp_path).execute(
            mode="split", path=str(bundle), documents=_true_ranges()
        )
        out_dir = tmp_path / "documents" / "bundle"
        first = (out_dir / "01-Document-A.md").read_text(encoding="utf-8")
        assert first.startswith("# Document A\n")
        assert "Source: bundle.pdf, pages 1–12" in first
        second = (out_dir / "02-Document-B.md").read_text(encoding="utf-8")
        assert second.startswith("# Document B\n")
        assert "Source: bundle.pdf, pages 13–42" in second

    @pytest.mark.asyncio
    async def test_index_table_lists_files_chars_and_tokens(
        self, bundle: Path, tmp_path: Path
    ) -> None:
        result = await _split_tool(tmp_path).execute(
            mode="split", path=str(bundle), documents=_true_ranges()
        )
        index = str(result)
        assert "| 01-Document-A.md | Document A | 1–12 |" in index
        # Estimated tokens are chars/4.
        row = next(line for line in index.splitlines() if line.startswith("| 01-Document-A.md"))
        chars = int(row.split("|")[4])
        tokens = int(row.split("|")[5])
        assert tokens == chars // 4

    @pytest.mark.asyncio
    async def test_page_with_no_text_gets_the_no_text_marker(self, tmp_path: Path) -> None:
        pdf = tmp_path / "scan.pdf"
        make_bundle_pdf(pdf, blank_pages={2})
        await _split_tool(tmp_path).execute(
            mode="split",
            path=str(pdf),
            documents=[{"title": "Whole", "start_page": 1, "end_page": TOTAL_PAGES}],
        )
        content = (tmp_path / "documents" / "scan" / "01-Whole.md").read_text(encoding="utf-8")
        assert "--- Page 2 ---\n(no extractable text; may be a scan)" in content
        assert "--- Page 1 ---\n" in content and "PAGE-001-MARKER" in content


# ---------------------------------------------------------------------------
# Split mode: coverage validation
# ---------------------------------------------------------------------------


class TestCoverageValidation:
    @pytest.mark.asyncio
    async def test_gap_is_rejected_and_names_the_missing_pages(
        self, bundle: Path, tmp_path: Path
    ) -> None:
        result = await _split_tool(tmp_path).execute(
            mode="split",
            path=str(bundle),
            documents=[
                {"title": "Document A", "start_page": 1, "end_page": 12},
                {"title": "Document C", "start_page": 15, "end_page": TOTAL_PAGES},
            ],
        )
        text = str(result)
        assert "Gap" in text and "13-14" in text

    @pytest.mark.asyncio
    async def test_overlap_is_rejected_and_names_the_pages(
        self, bundle: Path, tmp_path: Path
    ) -> None:
        result = await _split_tool(tmp_path).execute(
            mode="split",
            path=str(bundle),
            documents=[
                {"title": "Document A", "start_page": 1, "end_page": 14},
                {"title": "Document B", "start_page": 13, "end_page": TOTAL_PAGES},
            ],
        )
        text = str(result)
        assert "Overlap" in text and "13-14" in text

    @pytest.mark.asyncio
    async def test_range_past_last_page_is_rejected_and_names_the_page(
        self, bundle: Path, tmp_path: Path
    ) -> None:
        result = await _split_tool(tmp_path).execute(
            mode="split",
            path=str(bundle),
            documents=[
                {"title": "Document A", "start_page": 1, "end_page": 12},
                {"title": "Document B", "start_page": 13, "end_page": TOTAL_PAGES + 3},
            ],
        )
        text = str(result)
        assert "past the last page" in text and str(TOTAL_PAGES + 3) in text

    @pytest.mark.asyncio
    async def test_ranges_not_starting_at_one_are_rejected(
        self, bundle: Path, tmp_path: Path
    ) -> None:
        result = await _split_tool(tmp_path).execute(
            mode="split",
            path=str(bundle),
            documents=[{"title": "Document A", "start_page": 2, "end_page": TOTAL_PAGES}],
        )
        text = str(result)
        assert "Gap" in text and "1" in text

    @pytest.mark.asyncio
    async def test_nothing_is_written_when_validation_fails(
        self, bundle: Path, tmp_path: Path
    ) -> None:
        await _split_tool(tmp_path).execute(
            mode="split",
            path=str(bundle),
            documents=[
                {"title": "Document A", "start_page": 1, "end_page": 12},
                {"title": "Document C", "start_page": 15, "end_page": TOTAL_PAGES},
            ],
        )
        assert not (tmp_path / "documents").exists()

    @pytest.mark.asyncio
    async def test_documents_argument_shape_errors(self, bundle: Path, tmp_path: Path) -> None:
        tool = _split_tool(tmp_path)
        result = await tool.execute(mode="split", path=str(bundle), documents=None)
        assert "documents" in str(result)
        result = await tool.execute(mode="split", path=str(bundle), documents="not json")
        assert "documents" in str(result)
        result = await tool.execute(
            mode="split",
            path=str(bundle),
            documents=[{"title": "A", "start_page": "1", "end_page": 2}],
        )
        assert "integer" in str(result)


# ---------------------------------------------------------------------------
# Workspace containment and tenant/chat isolation
# ---------------------------------------------------------------------------


class TestPathContainment:
    @pytest.mark.asyncio
    async def test_escaping_title_is_slugified_inside_the_workspace(
        self, bundle: Path, tmp_path: Path
    ) -> None:
        await _split_tool(tmp_path).execute(
            mode="split",
            path=str(bundle),
            documents=[{"title": "../../x", "start_page": 1, "end_page": TOTAL_PAGES}],
        )
        out_dir = tmp_path / "documents" / "bundle"
        assert sorted(p.name for p in out_dir.iterdir()) == ["01-x.md", "index.md"]
        assert not (tmp_path / "x.md").exists()

    @pytest.mark.asyncio
    async def test_read_of_another_chat_file_is_refused(self, tmp_path: Path) -> None:
        mine = tmp_path / "chat-a"
        other = tmp_path / "chat-b"
        mine.mkdir()
        other.mkdir()
        pdf = other / "s.pdf"
        make_bundle_pdf(pdf)
        tool = _split_tool(mine)
        result = await tool.execute(mode="outline", path=str(pdf))
        assert "Error" in str(result)
        assert "outside" in str(result).lower()

    @pytest.mark.asyncio
    async def test_split_output_stays_inside_the_workspace(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        pdf = workspace / "s.pdf"
        make_bundle_pdf(pdf)
        await _split_tool(workspace).execute(
            mode="split",
            path=str(pdf),
            documents=[{"title": "Whole", "start_page": 1, "end_page": TOTAL_PAGES}],
        )
        assert (workspace / "documents" / "s" / "index.md").exists()
        assert not (tmp_path / "documents").exists()


# ---------------------------------------------------------------------------
# PDF safety limits shared with read_file
# ---------------------------------------------------------------------------


class TestPdfSafety:
    @pytest.mark.asyncio
    async def test_encrypted_pdf_is_refused_with_the_password_message(self, tmp_path: Path) -> None:
        fixture = Path(__file__).parents[1] / "fixtures" / "pdf" / "rc4-r4.pdf"
        if not fixture.exists():
            pytest.skip("fixture rc4-r4.pdf not generated")
        # Copy into the workspace: a path outside it must be refused first.
        pdf = tmp_path / "locked.pdf"
        pdf.write_bytes(fixture.read_bytes())
        tool = _split_tool(tmp_path)
        outline = await tool.execute(mode="outline", path=str(pdf))
        assert "password protected" in str(outline)
        split = await tool.execute(
            mode="split",
            path=str(pdf),
            documents=[{"title": "A", "start_page": 1, "end_page": 1}],
        )
        assert "password protected" in str(split)

    @pytest.mark.asyncio
    async def test_oversized_page_stream_is_refused_like_read_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A page past the shared content-stream limit gets the same refusal
        message from split_document as from read_file's PDF branch."""
        from nanobot.agent.tools.filesystem import ReadFileTool
        from nanobot.utils import document as doc

        pdf = tmp_path / "huge.pdf"
        make_bundle_pdf(pdf)
        monkeypatch.setattr(
            doc,
            "_MAX_PDF_CONTENT_STREAM_SIZE",
            1,
            raising=False,
        )
        tool = _split_tool(tmp_path)
        result = await tool.execute(mode="outline", path=str(pdf))
        read_file = ReadFileTool(workspace=tmp_path, allowed_dir=tmp_path)
        read_result = await read_file.execute(path=str(pdf))
        assert str(result) == str(read_result)
        assert "content stream exceeds" in str(result)


# ---------------------------------------------------------------------------
# Registration and read-only turns
# ---------------------------------------------------------------------------


class TestRegistration:
    def test_tool_is_discovered_and_not_read_only(self) -> None:
        registry = ToolRegistry()
        registry.register(SplitDocumentTool())
        assert registry.has("split_document")
        assert registry.is_read_only("split_document") is False

    @pytest.mark.asyncio
    async def test_read_only_turn_refuses_split_document(
        self, bundle: Path, tmp_path: Path
    ) -> None:
        registry = ToolRegistry()
        registry.register(_split_tool(tmp_path))
        ctx = RequestContext(
            channel="websocket",
            chat_id="chat",
            metadata={READ_ONLY_META_KEY: True},
            authority=TurnAuthority(read_only=True),
        )
        with request_context(ctx):
            _tool, _params, refused = registry.prepare_call(
                "split_document", {"mode": "outline", "path": str(bundle)}
            )
        assert refused is not None
        assert "read-only" in str(refused)

    def test_schema_offers_the_documents_array(self) -> None:
        tool = _split_tool(Path("/tmp"))
        schema = tool.parameters["properties"]
        assert schema["documents"]["type"] == "array"
        items = schema["documents"]["items"]
        assert set(items["required"]) == {"title", "start_page", "end_page"}
        assert {"mode", "path"} <= set(schema)

    @pytest.mark.asyncio
    async def test_whole_float_pages_are_cast_to_ints(self, bundle: Path, tmp_path: Path) -> None:
        registry = ToolRegistry()
        tool = _split_tool(tmp_path)
        registry.register(tool)
        documents = [
            {"title": title, "start_page": float(start), "end_page": float(end)}
            for doc in _true_ranges()
            for title, start, end in [(doc["title"], doc["start_page"], doc["end_page"])]  # type: ignore[misc]
        ]
        result = await registry.execute(
            "split_document", {"mode": "split", "path": str(bundle), "documents": documents}
        )
        assert "Pages covered: 1–47 of 47" in str(result)


# ---------------------------------------------------------------------------
# Model guidance in the attachment note
# ---------------------------------------------------------------------------


class TestAttachmentNoteGuidance:
    @staticmethod
    def _make_pdf(path: Path, pages: int) -> None:
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

        writer = PdfWriter()
        for index in range(1, pages + 1):
            page = writer.add_blank_page(width=200, height=900)
            ops = ["BT /F1 12 Tf 10 860 Td", f"(PAGE-{index:03d}-MARKER) Tj 0 -14 Td", "ET"]
            stream = DecodedStreamObject()
            stream.set_data(" ".join(ops).encode())
            font = DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Font"),
                    NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject("/Helvetica"),
                }
            )
            page[NameObject("/Resources")] = DictionaryObject(
                {
                    NameObject("/Font"): DictionaryObject(
                        {NameObject("/F1"): writer._add_object(font)}
                    )
                }
            )
            page[NameObject("/Contents")] = writer._add_object(stream)
        writer.write(path)

    @pytest.mark.asyncio
    async def test_long_pdf_note_suggests_split_document(self, tmp_path: Path) -> None:
        from nanobot.webui.pdf_attachments import prepare_pdfs

        path = tmp_path / "bundle.pdf"
        self._make_pdf(path, 40)
        note, statuses = await prepare_pdfs([str(path)], ["bundle.pdf"])
        assert statuses[0]["error"] is None
        assert "split_document" in note
        assert "one document file at a time" in note
        assert "original PDF page numbers" in note

    @pytest.mark.asyncio
    async def test_short_pdf_note_does_not_suggest_split_document(self, tmp_path: Path) -> None:
        from nanobot.webui.pdf_attachments import prepare_pdfs

        path = tmp_path / "short.pdf"
        self._make_pdf(path, 5)
        note, _statuses = await prepare_pdfs([str(path)], ["short.pdf"])
        assert "split_document" not in note
