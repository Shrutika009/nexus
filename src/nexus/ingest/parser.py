"""PDF → structured text blocks with page numbers and character offsets.

Output invariant (relied on by the chunker and by citations):
``doc.text[b.char_start:b.char_end] == b.text`` for every block, and each
page's ``[char_start, char_end)`` covers exactly its blocks.

Uses PyMuPDF (AGPL-3.0; see docs/adr/0006-ingestion-pipeline.md).
"""

import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field

import pymupdf

BLOCK_SEP = "\n\n"
_BOLD_FLAG = 16  # pymupdf.TEXT_FONT_BOLD
_MARGIN = 0.08  # top/bottom fraction of the page where running headers/footers live
_MIN_PAGES_FOR_BOILERPLATE = 3
_MAX_HEADING_WORDS = 20
_MAX_TITLE_CHARS = 300
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")  # NUL breaks Postgres text columns
_SPACES = re.compile(r"[ \t\u00a0]+")


class ParseError(Exception):
    """The file can never be ingested as-is. Retrying won't help."""


class InvalidPdfError(ParseError):
    pass


class EncryptedPdfError(ParseError):
    pass


class NoTextError(ParseError):
    pass


class TooManyPagesError(ParseError):
    pass


@dataclass(frozen=True, slots=True)
class Block:
    text: str
    page: int  # 1-based
    char_start: int
    char_end: int
    is_heading: bool = False
    heading_level: int = 0  # 1 = most prominent


@dataclass(frozen=True, slots=True)
class Page:
    number: int
    char_start: int
    char_end: int


@dataclass(slots=True)
class ParsedDocument:
    text: str
    blocks: list[Block]
    pages: list[Page]
    title: str | None = None
    removed_boilerplate: int = 0
    meta: dict[str, str] = field(default_factory=dict)

    @property
    def page_count(self) -> int:
        return len(self.pages)

    def page_text(self, page: Page) -> str:
        return self.text[page.char_start : page.char_end]


@dataclass(slots=True)
class _RawBlock:
    text: str
    page: int
    size: float
    bold: bool
    single_line: bool
    top: float  # fraction of page height
    bottom: float
    numbered_level: int = 0  # >0 for "2.4.1. Title"-style section headings


# "2.4 Title", "2.4.1. Title": at least two numeric components (a bare "1." is
# usually a list item), a capitalised title, no sentence punctuation, no TOC dots.
_NUMBERED_HEADING = re.compile(r"^(\d+(?:\.\d+)+)\.?\s+[A-Z][^.:;]{0,100}$")
_MAX_NUMBERED_HEADING_WORDS = 12
_SECTION_NUMBER = re.compile(r"^\d+(?:\.\d+)+\.?$")


def _numbered_level(line: str) -> int:
    m = _NUMBERED_HEADING.match(line)
    if m is None or len(line.split()) > _MAX_NUMBERED_HEADING_WORDS:
        return 0
    return min(m.group(1).count(".") + 1, 6)


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)  # ligatures (ﬁ → fi), full-width forms
    text = _CONTROL.sub("", text)
    return _SPACES.sub(" ", text).strip()


def _join_lines(lines: list[str]) -> str:
    out = ""
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        if not out:
            out = line
        elif out.endswith("-") and len(out) > 1 and out[-2].isalpha() and line[:1].islower():
            out = out[:-1] + line  # de-hyphenate "hyphen-\nated" → "hyphenated"
        else:
            out = f"{out} {line}"
    return out


def _extract_raw_blocks(doc: pymupdf.Document) -> list[_RawBlock]:
    raw: list[_RawBlock] = []
    for index in range(doc.page_count):
        pno = index + 1
        page = doc.load_page(index)  # type: ignore[no-untyped-call]
        height = page.rect.height or 1.0
        data = page.get_text("dict", flags=pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES)
        for b in data["blocks"]:
            if b.get("type") != 0:
                continue
            lines: list[str] = []
            line_boxes: list[tuple[float, float]] = []
            size_weight: Counter[float] = Counter()
            bold_chars = total_chars = 0
            for line in b["lines"]:
                parts = []
                for span in line["spans"]:
                    t = span["text"]
                    parts.append(t)
                    n = len(t.strip())
                    size_weight[round(span["size"], 1)] += n
                    total_chars += n
                    if span["flags"] & _BOLD_FLAG or "bold" in span["font"].lower():
                        bold_chars += n
                if "".join(parts).strip():
                    lines.append("".join(parts))
                    line_boxes.append((line["bbox"][1], line["bbox"][3]))
            text = normalize(_join_lines(lines))
            if not text or total_chars == 0:
                continue
            _x0, y0, _x1, y1 = b["bbox"]
            size = size_weight.most_common(1)[0][0]
            bold = bold_chars >= 0.8 * total_chars

            # A numbered heading set in body type is often the first line of the
            # paragraph's block; split it off so it can be recognised.
            # Some PDFs place the number and the title as separate runs
            # ("2.4.1." | "Security Controls"); treat them as one heading line.
            numbered_run = _SECTION_NUMBER.match(lines[0].strip()) and len(lines) > 1
            head_lines = 2 if numbered_run else 1
            first = normalize(" ".join(ln.strip() for ln in lines[:head_lines]))
            level = _numbered_level(first)
            if level and len(lines) > head_lines:
                rest = normalize(_join_lines(lines[head_lines:]))
                raw.append(
                    _RawBlock(
                        first,
                        pno,
                        size,
                        bold,
                        True,
                        y0 / height,
                        line_boxes[head_lines - 1][1] / height,
                        numbered_level=level,
                    )
                )
                if rest:
                    raw.append(
                        _RawBlock(
                            rest,
                            pno,
                            size,
                            bold,
                            len(lines) == head_lines + 1,
                            line_boxes[head_lines][0] / height,
                            y1 / height,
                        )
                    )
                continue
            whole_is_heading = bool(level) and head_lines == len(lines)
            raw.append(
                _RawBlock(
                    text=first if whole_is_heading else text,
                    page=pno,
                    size=size,
                    bold=bold,
                    single_line=len(lines) == 1 or whole_is_heading,
                    top=y0 / height,
                    bottom=y1 / height,
                    numbered_level=level if whole_is_heading else 0,
                )
            )
    return raw


def _drop_running_boilerplate(raw: list[_RawBlock], page_count: int) -> tuple[list[_RawBlock], int]:
    """Remove headers/footers: margin blocks whose text (digits masked) repeats on most pages."""
    if page_count < _MIN_PAGES_FOR_BOILERPLATE:
        return raw, 0

    def key(b: _RawBlock) -> str | None:
        # A header *starts* near the top; a footer *ends* near the bottom.
        in_margin = b.top <= _MARGIN or b.bottom >= 1 - _MARGIN
        return re.sub(r"\d+", "#", b.text.lower()) if in_margin else None

    pages_by_key: defaultdict[str, set[int]] = defaultdict(set)
    for b in raw:
        if (k := key(b)) is not None:
            pages_by_key[k].add(b.page)
    threshold = max(_MIN_PAGES_FOR_BOILERPLATE, page_count // 2)
    boiler = {k for k, pages in pages_by_key.items() if len(pages) >= threshold}
    kept = [b for b in raw if key(b) not in boiler]
    return kept, len(raw) - len(kept)


def _body_size(raw: list[_RawBlock]) -> float:
    weight: Counter[float] = Counter()
    for b in raw:
        weight[b.size] += len(b.text)
    return weight.most_common(1)[0][0]


_BULLETS = ("\N{BULLET}", "\N{BLACK SMALL SQUARE}", "\N{EN DASH}", "-", "*", "\N{WHITE BULLET}")


def _looks_like_heading(b: _RawBlock, body: float) -> bool:
    words = len(b.text.split())
    if words == 0 or words > _MAX_HEADING_WORDS or b.text.endswith((".", ",", ";")):
        return False
    if b.text.startswith(_BULLETS):  # a bold list item is not a section
        return False
    if b.numbered_level:
        return True
    bigger = b.size >= body * 1.15
    bold_line = b.bold and b.single_line and b.size >= body * 0.95
    return bigger or bold_line


def _merge_split_headings(raw: list[_RawBlock], body: float) -> list[_RawBlock]:
    """Join a heading that the PDF laid out as several blocks (a long title wrapped
    onto two lines) so it becomes one heading rather than a stack of nested ones."""
    out: list[_RawBlock] = []
    for b in raw:
        prev = out[-1] if out else None
        if (
            prev is not None
            and prev.page == b.page
            and prev.size == b.size
            and _looks_like_heading(prev, body)
            and _looks_like_heading(b, body)
            and not prev.numbered_level
            and not b.numbered_level
            and prev.text.lower() != b.text.lower()
        ):
            out[-1] = _RawBlock(
                text=f"{prev.text} {b.text}",
                page=b.page,
                size=b.size,
                bold=prev.bold and b.bold,
                single_line=True,
                top=prev.top,
                bottom=b.bottom,
            )
        else:
            out.append(b)
    return out


def parse_pdf(data: bytes, *, max_pages: int = 2000) -> ParsedDocument:
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")  # type: ignore[no-untyped-call]
    except Exception as exc:
        raise InvalidPdfError(f"not a readable PDF: {exc}") from exc

    with doc:
        if doc.needs_pass:
            raise EncryptedPdfError("PDF is password-protected")
        if doc.page_count == 0:
            raise InvalidPdfError("PDF has no pages")
        if doc.page_count > max_pages:
            raise TooManyPagesError(f"PDF has {doc.page_count} pages (limit {max_pages})")
        page_count = doc.page_count
        meta = {
            k: normalize(v) for k, v in (doc.metadata or {}).items() if isinstance(v, str) and v
        }
        try:
            raw = _extract_raw_blocks(doc)
        except Exception as exc:  # damaged content streams
            raise InvalidPdfError(f"failed to extract text: {exc}") from exc

    raw, removed = _drop_running_boilerplate(raw, page_count)
    if not raw:
        raise NoTextError(
            "no extractable text (scanned or image-only PDF? OCR is not supported yet)"
        )

    body = _body_size(raw)
    raw = _merge_split_headings(raw, body)
    heading_sizes = sorted(
        {b.size for b in raw if _looks_like_heading(b, body) and not b.numbered_level},
        reverse=True,
    )
    level_of = {size: min(i + 1, 6) for i, size in enumerate(heading_sizes)}

    blocks: list[Block] = []
    parts: list[str] = []
    pos = 0
    for b in raw:
        if parts:
            parts.append(BLOCK_SEP)
            pos += len(BLOCK_SEP)
        heading = _looks_like_heading(b, body)
        blocks.append(
            Block(
                text=b.text,
                page=b.page,
                char_start=pos,
                char_end=pos + len(b.text),
                is_heading=heading,
                # Numbered sections nest by their numbering ("2.4.1" is below "2.4"),
                # one level under the document's top-size heading.
                heading_level=(
                    min(b.numbered_level + 1, 6)
                    if heading and b.numbered_level
                    else (level_of[b.size] if heading else 0)
                ),
            )
        )
        parts.append(b.text)
        pos += len(b.text)
    text = "".join(parts)

    pages: list[Page] = []
    by_page: defaultdict[int, list[Block]] = defaultdict(list)
    for blk in blocks:
        by_page[blk.page].append(blk)
    cursor = 0
    for n in range(1, page_count + 1):
        if on_page := by_page.get(n):
            pages.append(Page(n, on_page[0].char_start, on_page[-1].char_end))
            cursor = on_page[-1].char_end
        else:
            pages.append(Page(n, cursor, cursor))  # blank / image-only page

    return ParsedDocument(
        text=text,
        blocks=blocks,
        pages=pages,
        title=_pick_title(meta.get("title"), blocks),
        removed_boilerplate=removed,
        meta=meta,
    )


_JUNK_TITLES = re.compile(r"^(untitled|microsoft (word|powerpoint)|document\d*)\b", re.I)


def _pick_title(meta_title: str | None, blocks: list[Block]) -> str | None:
    if meta_title and not _JUNK_TITLES.match(meta_title) and len(meta_title) <= _MAX_TITLE_CHARS:
        return meta_title
    first_heading = next((b for b in blocks[:10] if b.is_heading and b.page == 1), None)
    return first_heading.text if first_heading else None
