import random

import pytest

from nexus.devtools.pdfgen import PdfWriter, image_only_pdf, report_pdf
from nexus.ingest.parser import (
    EncryptedPdfError,
    InvalidPdfError,
    NoTextError,
    TooManyPagesError,
    normalize,
    parse_pdf,
)


@pytest.fixture
def rng() -> random.Random:
    return random.Random(42)


def test_blocks_and_pages_are_exact_slices_of_document_text(rng: random.Random) -> None:
    doc = parse_pdf(report_pdf(rng, sections=6))

    for b in doc.blocks:
        assert doc.text[b.char_start : b.char_end] == b.text
    covered = 0
    for p in doc.pages:
        on_page = [b for b in doc.blocks if b.page == p.number]
        assert p.char_start == on_page[0].char_start
        assert p.char_end == on_page[-1].char_end
        covered += len(on_page)
    assert covered == len(doc.blocks)
    assert [p.number for p in doc.pages] == list(range(1, doc.page_count + 1))


def test_detects_heading_hierarchy_and_title() -> None:
    w = PdfWriter()
    w.heading("Master Services Agreement", 1)
    w.paragraph("This agreement is made between the parties named below. It sets the terms.")
    w.heading("Payment Terms", 2)
    w.paragraph("Invoices are payable within thirty days. Late payments accrue interest.")
    w.heading("Late Fees", 3)
    w.paragraph("A fee of two percent applies per month. It is capped at the legal maximum.")

    doc = parse_pdf(w.to_bytes())

    headings = [(b.text, b.heading_level) for b in doc.blocks if b.is_heading]
    assert headings == [
        ("Master Services Agreement", 1),
        ("Payment Terms", 2),
        ("Late Fees", 3),
    ]
    assert doc.title == "Master Services Agreement"


def test_metadata_title_preferred_unless_junk(rng: random.Random) -> None:
    w = PdfWriter()
    w.heading("Body Heading", 1)
    w.paragraph("Some text here. More text.")
    assert parse_pdf(w.to_bytes(title="Real Title")).title == "Real Title"

    w2 = PdfWriter()
    w2.heading("Body Heading", 1)
    w2.paragraph("Some text here. More text.")
    assert parse_pdf(w2.to_bytes(title="Microsoft Word - draft.docx")).title == "Body Heading"


def test_strips_running_headers_and_page_numbers(rng: random.Random) -> None:
    data = report_pdf(rng, sections=10, running_header="ACME CONFIDENTIAL", page_numbers=True)
    doc = parse_pdf(data)

    assert doc.page_count >= 3
    assert "ACME CONFIDENTIAL" not in doc.text
    assert "Page 2" not in doc.text
    assert doc.removed_boilerplate >= 2 * doc.page_count


def test_keeps_short_documents_margin_text() -> None:
    # Fewer than 3 pages: too little evidence that margin text is boilerplate.
    w = PdfWriter(running_header="Only Header", page_numbers=True)
    w.paragraph("Short body text. Nothing else.")
    assert "Only Header" in parse_pdf(w.to_bytes()).text


def test_dehyphenates_line_breaks() -> None:
    w = PdfWriter(hyphenate=True, width=300)
    w.paragraph(" ".join(["documentation"] * 40) + ".")
    doc = parse_pdf(w.to_bytes())
    assert "docu- mentation" not in doc.text
    assert "documen-" not in doc.text
    assert doc.text.count("documentation") == 40


def test_two_column_layout_reads_columns_in_order(rng: random.Random) -> None:
    w = PdfWriter(columns=2)
    for i in range(1, 80):
        w.paragraph(f"Marker{i:03d} sentence about the column. Another sentence follows.")
    doc = parse_pdf(w.to_bytes())
    positions = [doc.text.index(f"Marker{i:03d}") for i in range(1, 80)]
    assert positions == sorted(positions)


def test_normalize_removes_nul_and_ligatures() -> None:
    assert (
        normalize("\N{LATIN SMALL LIGATURE FI}nal\x00 report\t\N{NO-BREAK SPACE} here ")
        == "final report here"
    )


def test_image_only_pdf_is_rejected_as_no_text(rng: random.Random) -> None:
    with pytest.raises(NoTextError, match="OCR"):
        parse_pdf(image_only_pdf(rng))


def test_encrypted_pdf_is_rejected() -> None:
    w = PdfWriter()
    w.paragraph("Secret text. More secret text.")
    with pytest.raises(EncryptedPdfError):
        parse_pdf(w.to_bytes(password="hunter2"))


@pytest.mark.parametrize("data", [b"", b"%PDF-1.7\n" + b"garbage" * 100, b"hello world"])
def test_garbage_is_invalid(data: bytes) -> None:
    with pytest.raises(InvalidPdfError):
        parse_pdf(data)


def test_page_limit(rng: random.Random) -> None:
    with pytest.raises(TooManyPagesError):
        parse_pdf(report_pdf(rng, sections=8), max_pages=2)
