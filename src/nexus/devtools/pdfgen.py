"""Generate realistic test PDFs: headings, wrapped paragraphs, bullets, one or two
columns, running headers/footers with page numbers, hyphenated line breaks,
image-only (scanned) pages and encryption.

Used by the test suite and by ``scripts/make_corpus.py``.
"""

import random
from dataclasses import dataclass, field
from typing import Any

import pymupdf

_WORDS = [
    "account",
    "agreement",
    "allocation",
    "analysis",
    "annual",
    "approval",
    "asset",
    "audit",
    "balance",
    "board",
    "budget",
    "capital",
    "clause",
    "client",
    "committee",
    "compliance",
    "contract",
    "cost",
    "coverage",
    "customer",
    "data",
    "deadline",
    "delivery",
    "department",
    "deposit",
    "design",
    "document",
    "employee",
    "equipment",
    "estimate",
    "evidence",
    "expense",
    "facility",
    "finance",
    "forecast",
    "funding",
    "governance",
    "guidance",
    "incident",
    "income",
    "insurance",
    "interest",
    "inventory",
    "invoice",
    "liability",
    "license",
    "maintenance",
    "management",
    "margin",
    "market",
    "measure",
    "meeting",
    "method",
    "migration",
    "milestone",
    "network",
    "notice",
    "obligation",
    "operation",
    "option",
    "order",
    "outcome",
    "owner",
    "payment",
    "penalty",
    "performance",
    "period",
    "policy",
    "portfolio",
    "premium",
    "pricing",
    "procedure",
    "process",
    "product",
    "project",
    "property",
    "proposal",
    "provider",
    "quality",
    "quarter",
    "rate",
    "record",
    "regulation",
    "renewal",
    "report",
    "requirement",
    "reserve",
    "resource",
    "revenue",
    "review",
    "risk",
    "schedule",
    "security",
    "service",
    "shareholder",
    "software",
    "source",
    "standard",
    "statement",
    "storage",
    "strategy",
    "supplier",
    "support",
    "system",
    "target",
    "tax",
    "team",
    "term",
    "termination",
    "threshold",
    "timeline",
    "transaction",
    "transfer",
    "update",
    "usage",
    "value",
    "vendor",
    "version",
    "warranty",
    "workflow",
]
_VERBS = [
    "requires",
    "covers",
    "defines",
    "limits",
    "describes",
    "includes",
    "affects",
    "supports",
    "reduces",
    "improves",
    "specifies",
    "exceeds",
    "replaces",
    "approves",
    "reviews",
    "tracks",
    "extends",
    "confirms",
]


def sentence(rng: random.Random, words: int | None = None) -> str:
    n = words or rng.randint(8, 22)
    body = [rng.choice(_WORDS) for _ in range(n)]
    body.insert(rng.randint(1, max(1, n - 2)), rng.choice(_VERBS))
    if rng.random() < 0.3:
        body.insert(rng.randint(1, n - 1), f"{rng.randint(2, 980)}")
    text = " ".join(body)
    return text[0].upper() + text[1:] + rng.choice(".....?!")


def paragraph(rng: random.Random, sentences: int | None = None) -> str:
    return " ".join(sentence(rng) for _ in range(sentences or rng.randint(2, 7)))


def title_case(rng: random.Random, words: int = 3) -> str:
    return " ".join(rng.choice(_WORDS).capitalize() for _ in range(words))


@dataclass
class PdfWriter:
    width: float = 595  # A4 in points
    height: float = 842
    margin: float = 72
    body_size: float = 11
    columns: int = 1
    running_header: str | None = None
    page_numbers: bool = False
    hyphenate: bool = False
    doc: pymupdf.Document = field(default_factory=pymupdf.Document)
    _page: Any = None
    _col: int = 0
    _y: float = 0.0

    @property
    def _col_width(self) -> float:
        gap = 24
        usable = self.width - 2 * self.margin
        return (usable - gap * (self.columns - 1)) / self.columns

    def _x(self) -> float:
        return self.margin + self._col * (self._col_width + 24)

    def new_page(self) -> None:
        self._page = self.doc.new_page(width=self.width, height=self.height)
        self._col = 0
        self._y = self.margin
        number = self.doc.page_count
        if self.running_header:
            self._page.insert_text((self.margin, 36), self.running_header, fontsize=8)
        if self.page_numbers:
            self._page.insert_text(
                (self.width / 2 - 20, self.height - 30), f"Page {number}", fontsize=8
            )

    def _ensure_room(self, needed: float) -> None:
        if self._page is None:
            self.new_page()
        if self._y + needed > self.height - self.margin:
            if self._col + 1 < self.columns:
                self._col += 1
                self._y = self.margin
            else:
                self.new_page()

    def _wrap(self, text: str, size: float, font: str) -> list[str]:
        lines: list[str] = []
        line = ""
        for word in text.split():
            candidate = f"{line} {word}".strip()
            if pymupdf.get_text_length(candidate, fontname=font, fontsize=size) <= self._col_width:
                line = candidate
                continue
            if self.hyphenate and len(word) > 6 and line:
                head = f"{line} {word[: len(word) // 2]}-"
                if pymupdf.get_text_length(head, fontname=font, fontsize=size) <= self._col_width:
                    lines.append(head)
                    line = word[len(word) // 2 :]
                    continue
            if line:
                lines.append(line)
            line = word
        if line:
            lines.append(line)
        return lines

    def _write_lines(self, lines: list[str], size: float, font: str, indent: float = 0) -> None:
        leading = size * 1.35
        for ln in lines:
            self._ensure_room(leading)
            self._page.insert_text(
                (self._x() + indent, self._y + size), ln, fontsize=size, fontname=font
            )
            self._y += leading

    def heading(self, text: str, level: int = 1) -> None:
        size = {1: 20, 2: 15, 3: 12.5}.get(level, 12)
        font = "hebo" if level <= 3 else "helv"
        self._ensure_room(size * 4)  # keep a heading with its first lines
        self._y += size * 0.6
        self._write_lines(self._wrap(text, size, font), size, font)
        self._y += size * 0.3

    def paragraph(self, text: str) -> None:
        self._write_lines(self._wrap(text, self.body_size, "helv"), self.body_size, "helv")
        self._y += self.body_size * 0.8

    def bullet(self, text: str) -> None:
        lines = self._wrap(text, self.body_size, "helv")
        self._write_lines(["• " + lines[0], *lines[1:]], self.body_size, "helv", indent=12)

    def to_bytes(self, *, title: str | None = None, password: str | None = None) -> bytes:
        if self.doc.page_count == 0:
            self.new_page()
        if title:
            self.doc.set_metadata({"title": title})
        if password:
            return bytes(
                self.doc.tobytes(  # type: ignore[no-untyped-call]
                    encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw=password, owner_pw=password
                )
            )
        return bytes(self.doc.tobytes(garbage=3, deflate=True))  # type: ignore[no-untyped-call]


def report_pdf(
    rng: random.Random,
    *,
    sections: int = 4,
    columns: int = 1,
    running_header: str | None = None,
    page_numbers: bool = True,
    hyphenate: bool = False,
) -> bytes:
    w = PdfWriter(
        columns=columns,
        running_header=running_header,
        page_numbers=page_numbers,
        hyphenate=hyphenate,
    )
    title = title_case(rng, 4)
    w.heading(title, 1)
    w.paragraph(paragraph(rng, 3))
    for i in range(1, sections + 1):
        w.heading(f"{i}. {title_case(rng)}", 2)
        for _ in range(rng.randint(2, 6)):
            w.paragraph(paragraph(rng))
        if rng.random() < 0.5:
            w.heading(f"{i}.1 {title_case(rng, 2)}", 3)
            for _ in range(rng.randint(1, 4)):
                w.paragraph(paragraph(rng))
        if rng.random() < 0.4:
            for _ in range(rng.randint(2, 5)):
                w.bullet(sentence(rng))
    return w.to_bytes(title=title)


def image_only_pdf(rng: random.Random, pages: int = 2) -> bytes:
    """A 'scanned' document: each page is a picture of text, with no text layer."""
    data = report_pdf(rng, sections=pages)
    src = pymupdf.Document(stream=data, filetype="pdf")  # type: ignore[no-untyped-call]
    out = pymupdf.Document()  # type: ignore[no-untyped-call]
    for index in range(src.page_count):
        page = src.load_page(index)  # type: ignore[no-untyped-call]
        pix = page.get_pixmap(dpi=60)
        new = out.new_page(width=page.rect.width, height=page.rect.height)
        new.insert_image(new.rect, stream=pix.tobytes("png"))  # type: ignore[no-untyped-call]
    return bytes(out.tobytes())  # type: ignore[no-untyped-call]
