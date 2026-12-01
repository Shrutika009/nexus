import itertools
import random

import pytest

from nexus.devtools.pdfgen import PdfWriter, paragraph, report_pdf
from nexus.ingest.chunker import ChunkingConfig, chunk_document
from nexus.ingest.parser import Block, Page, ParsedDocument, parse_pdf
from nexus.ingest.tokens import count_tokens

CFG = ChunkingConfig(max_tokens=200, target_tokens=150, overlap_tokens=30, min_section_tokens=40)


def _doc(*blocks: tuple[str, bool, int, int]) -> ParsedDocument:
    """Build a ParsedDocument from (text, is_heading, level, page) tuples."""
    out: list[Block] = []
    parts: list[str] = []
    pos = 0
    for text, heading, level, page in blocks:
        if parts:
            parts.append("\n\n")
            pos += 2
        out.append(Block(text, page, pos, pos + len(text), heading, level))
        parts.append(text)
        pos += len(text)
    pages_n = max(p for *_, p in blocks)
    pages = []
    for n in range(1, pages_n + 1):
        on = [b for b in out if b.page == n]
        pages.append(Page(n, on[0].char_start, on[-1].char_end))
    return ParsedDocument(text="".join(parts), blocks=out, pages=pages)


@pytest.fixture(params=[1, 7, 99])
def real_doc(request: pytest.FixtureRequest) -> ParsedDocument:
    rng = random.Random(request.param)
    return parse_pdf(report_pdf(rng, sections=12, columns=1 + request.param % 2))


def test_chunks_are_exact_source_spans_within_limits(real_doc: ParsedDocument) -> None:
    chunks = chunk_document(real_doc, CFG)

    assert chunks
    assert [c.ordinal for c in chunks] == list(range(len(chunks)))
    for c in chunks:
        assert real_doc.text[c.char_start : c.char_end] == c.text
        assert c.token_count == count_tokens(c.text)
        assert c.token_count <= CFG.max_tokens
        assert c.text == c.text.strip()
        assert 1 <= c.page_start <= c.page_end <= real_doc.page_count


def test_chunks_cover_all_text(real_doc: ParsedDocument) -> None:
    chunks = chunk_document(real_doc, CFG)
    covered = [False] * len(real_doc.text)
    for c in chunks:
        for i in range(c.char_start, c.char_end):
            covered[i] = True
    missed = "".join(ch for ch, ok in zip(real_doc.text, covered, strict=True) if not ok)
    assert missed.strip() == "", f"text not in any chunk: {missed.strip()[:80]!r}"


def test_chunks_advance(real_doc: ParsedDocument) -> None:
    chunks = chunk_document(real_doc, CFG)
    for a, b in itertools.pairwise(chunks):
        assert b.char_start > a.char_start
        assert b.char_end > a.char_end


def test_consecutive_chunks_in_a_section_overlap() -> None:
    rng = random.Random(3)
    body = [(paragraph(rng, 6), False, 0, 1) for _ in range(8)]
    chunks = chunk_document(_doc(("Only Section", True, 1, 1), *body), CFG)

    assert len(chunks) >= 3
    for a, b in itertools.pairwise(chunks):
        assert b.char_start < a.char_end, "expected overlap"
        assert a.char_end - b.char_start <= len(a.text) // 2


def test_new_section_starts_new_chunk_without_overlap() -> None:
    rng = random.Random(4)
    doc = _doc(
        ("Alpha", True, 1, 1),
        (paragraph(rng, 5), False, 0, 1),
        ("Beta", True, 1, 1),
        (paragraph(rng, 5), False, 0, 1),
    )
    chunks = chunk_document(doc, CFG)

    beta = next(c for c in chunks if c.text.startswith("Beta"))
    prev = chunks[beta.ordinal - 1]
    assert prev.char_end <= beta.char_start
    assert beta.heading_path == ("Beta",)
    assert chunks[0].heading_path == ("Alpha",)


def test_tiny_sections_are_merged_not_split() -> None:
    doc = _doc(
        ("Intro", True, 1, 1),
        ("One short line.", False, 0, 1),
        ("Next", True, 1, 1),
        ("Another short line.", False, 0, 1),
    )
    chunks = chunk_document(doc, CFG)
    assert len(chunks) == 1


def test_heading_never_ends_a_chunk() -> None:
    rng = random.Random(5)
    blocks: list[tuple[str, bool, int, int]] = []
    for i in range(10):
        blocks.append((f"Section {i}", True, 2, 1))
        blocks.append((paragraph(rng, rng.randint(1, 9)), False, 0, 1))
    chunks = chunk_document(_doc(*blocks), CFG)
    for c in chunks[:-1]:
        last_line = c.text.split("\n\n")[-1]
        assert not last_line.startswith("Section "), c.text[-60:]


def test_heading_path_tracks_nesting() -> None:
    rng = random.Random(6)
    doc = _doc(
        ("Guide", True, 1, 1),
        ("Setup", True, 2, 1),
        (paragraph(rng, 12), False, 0, 1),
        ("Linux", True, 3, 2),
        (paragraph(rng, 12), False, 0, 2),
        ("Usage", True, 2, 3),
        (paragraph(rng, 12), False, 0, 3),
    )
    paths = {c.heading_path for c in chunk_document(doc, CFG)}
    assert ("Guide", "Setup", "Linux") in paths
    assert ("Guide", "Usage") in paths
    assert all(p[0] == "Guide" for p in paths)


def test_run_on_sentence_is_windowed() -> None:
    huge = " ".join(["word"] * 1000)  # one 'sentence', 1000 tokens
    chunks = chunk_document(_doc((huge, False, 0, 1)), CFG)
    assert len(chunks) == 5
    assert all(c.token_count <= CFG.max_tokens for c in chunks)


def test_page_range_spans_pages() -> None:
    rng = random.Random(8)
    doc = _doc((paragraph(rng, 2), False, 0, 1), (paragraph(rng, 2), False, 0, 2))
    [chunk] = chunk_document(doc, CFG)
    assert (chunk.page_start, chunk.page_end) == (1, 2)


def test_embedding_input_adds_context_but_text_stays_exact() -> None:
    w = PdfWriter()
    w.heading("Handbook", 1)
    w.heading("Leave Policy", 2)
    w.paragraph("Employees get twenty days. Requests need approval.")
    doc = parse_pdf(w.to_bytes())
    [chunk] = chunk_document(doc)

    emb = chunk.embedding_input("Employee Handbook")
    assert emb.startswith("Employee Handbook\nHandbook > Leave Policy\n\n")
    assert emb.endswith(chunk.text)
    assert chunk.embedding_input(None) == "Handbook > Leave Policy\n\n" + chunk.text


def test_sentence_split_keeps_closing_quotes() -> None:
    text = "He said “stop.” Then it rained. Done!"
    doc = _doc((text, False, 0, 1))
    cfg = ChunkingConfig(max_tokens=6, target_tokens=5, overlap_tokens=0, min_section_tokens=0)
    texts = [c.text for c in chunk_document(doc, cfg)]
    assert texts[0] == "He said “stop.”"
