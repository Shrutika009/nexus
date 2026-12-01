"""Structure-aware chunking (docs/adr/0005-chunking-strategy.md).

Units are sentences (or word windows for run-on "sentences" longer than a chunk),
tagged with whether they start a paragraph or a section. Units are packed
greedily; a chunk is closed when:

* the next unit would exceed ``max_tokens``; or
* the next unit is a heading and the chunk already has ``min_section_tokens``; or
* the next unit starts a paragraph and the chunk has reached ``target_tokens``.

Consecutive chunks in the same section share ~``overlap_tokens`` of trailing
sentences. A heading never ends a chunk; it moves to the next one.

Every chunk is a contiguous span of the document text:
``doc.text[c.char_start:c.char_end] == c.text``.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass

from nexus.ingest.parser import Block, ParsedDocument
from nexus.ingest.tokens import count_tokens, token_spans

# Split after . ! ? (plus closing quotes/brackets) when followed by whitespace and
# something that looks like a sentence start.
_SENTENCE_END = re.compile(r"(?<=[.!?])([\"'\u201d\u2019)\]]*)\s+(?=[\"'\u201c\u2018(\[]?[A-Z0-9])")


@dataclass(frozen=True, slots=True)
class ChunkingConfig:
    max_tokens: int = 700
    target_tokens: int = 550
    overlap_tokens: int = 80
    min_section_tokens: int = 150


@dataclass(frozen=True, slots=True)
class ChunkDraft:
    ordinal: int
    text: str
    token_count: int
    char_start: int
    char_end: int
    page_start: int
    page_end: int
    heading_path: tuple[str, ...]

    def context(self, title: str | None) -> str:
        """Document title and section path: what a short chunk means on its own.
        Stored with the chunk so keyword search sees the same context as dense search."""
        return "\n".join(h for h in (title, " > ".join(self.heading_path)) if h)

    def embedding_input(self, title: str | None) -> str:
        """What gets embedded. The stored ``text`` stays the exact source span, for citations."""
        context = self.context(title)
        return f"{context}\n\n{self.text}" if context else self.text


@dataclass(frozen=True, slots=True)
class _Unit:
    start: int
    end: int
    tokens: int
    page: int
    is_heading: bool
    starts_paragraph: bool
    heading_path: tuple[str, ...]


def _sentence_spans(text: str) -> Iterator[tuple[int, int]]:
    start = 0
    for m in _SENTENCE_END.finditer(text):
        yield start, m.end(1)  # keep closing quotes/brackets with their sentence
        start = m.end()
    yield start, len(text)


def _windows(text: str, base: int, max_tokens: int) -> Iterator[tuple[int, int, int]]:
    """Split an over-long span into windows of at most ``max_tokens`` tokens."""
    spans = list(token_spans(text))
    for i in range(0, len(spans), max_tokens):
        window = spans[i : i + max_tokens]
        yield base + window[0][0], base + window[-1][1], len(window)


def _units(blocks: list[Block], text: str, max_tokens: int) -> list[_Unit]:
    units: list[_Unit] = []
    path: list[tuple[int, str]] = []  # (level, heading text)
    for b in blocks:
        if b.is_heading:
            while path and path[-1][0] >= b.heading_level:
                path.pop()
            path.append((b.heading_level, b.text))
            hp = tuple(h for _, h in path)
            for s, e, n in _windows(b.text, b.char_start, max_tokens):
                units.append(_Unit(s, e, n, b.page, True, True, hp))
            continue

        hp = tuple(h for _, h in path)
        first = True
        for raw_s, raw_e in _sentence_spans(b.text):
            seg = b.text[raw_s:raw_e]
            # Trim so the unit is exactly its non-space content.
            s = raw_s + len(seg) - len(seg.lstrip())
            e = raw_s + len(seg.rstrip())
            if s >= e:
                continue
            n = count_tokens(text[b.char_start + s : b.char_start + e])
            if n == 0:
                continue
            pieces = (
                [(b.char_start + s, b.char_start + e, n)]
                if n <= max_tokens
                else list(_windows(b.text[s:e], b.char_start + s, max_tokens))
            )
            for ps, pe, pn in pieces:
                units.append(_Unit(ps, pe, pn, b.page, False, first, hp))
                first = False
    return units


def chunk_document(doc: ParsedDocument, cfg: ChunkingConfig | None = None) -> list[ChunkDraft]:
    cfg = cfg or ChunkingConfig()
    units = _units(doc.blocks, doc.text, cfg.max_tokens)
    groups: list[list[_Unit]] = []
    cur: list[_Unit] = []
    cur_tokens = 0

    for u in units:
        if cur:
            breaks = (
                cur_tokens + u.tokens > cfg.max_tokens
                or (u.is_heading and cur_tokens >= cfg.min_section_tokens)
                or (u.starts_paragraph and not u.is_heading and cur_tokens >= cfg.target_tokens)
            )
            if breaks:
                # Headings at the end of a chunk belong with what follows them.
                carried: list[_Unit] = []
                while cur and cur[-1].is_heading:
                    carried.insert(0, cur.pop())
                if cur:
                    groups.append(cur)
                    tail = [] if (u.is_heading or carried) else _overlap_tail(cur, cfg)
                else:
                    tail = []
                cur = tail + carried
                if sum(x.tokens for x in cur) + u.tokens > cfg.max_tokens:
                    cur = (
                        carried
                        if sum(x.tokens for x in carried) + u.tokens <= cfg.max_tokens
                        else []
                    )
                    if not cur and carried:
                        groups.append(carried)  # oversized heading run: keep it, alone
                cur_tokens = sum(x.tokens for x in cur)
        cur.append(u)
        cur_tokens += u.tokens
    if cur:
        groups.append(cur)

    drafts: list[ChunkDraft] = []
    for g in groups:
        start, end = g[0].start, g[-1].end
        body = doc.text[start:end]
        # A chunk that introduces a section is about that section (the innermost
        # heading before its first sentence); otherwise it continues the section
        # its first sentence belongs to.
        first_heading = next((i for i, x in enumerate(g) if x.is_heading), None)
        if first_heading is None:
            heading_path = g[0].heading_path
        else:
            heading_path = next(
                (x.heading_path for x in g[first_heading:] if not x.is_heading),
                g[-1].heading_path,
            )
        drafts.append(
            ChunkDraft(
                ordinal=len(drafts),
                text=body,
                token_count=count_tokens(body),
                char_start=start,
                char_end=end,
                page_start=g[0].page,
                page_end=g[-1].page,
                heading_path=heading_path,
            )
        )
    return drafts


def _overlap_tail(chunk: list[_Unit], cfg: ChunkingConfig) -> list[_Unit]:
    """Trailing sentences of ``chunk`` totalling at most ``overlap_tokens``."""
    if cfg.overlap_tokens == 0:
        return []
    tail: list[_Unit] = []
    total = 0
    for u in reversed(chunk[1:]):  # never the whole chunk, so packing always advances
        if u.is_heading or total + u.tokens > cfg.overlap_tokens:
            break
        tail.insert(0, u)
        total += u.tokens
    return tail
