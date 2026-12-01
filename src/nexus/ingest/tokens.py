"""Token counting for chunk sizing.

This is a model-agnostic approximation (words and punctuation marks), not the
embedding model's tokenizer. Chunk sizes only need to be consistent and roughly
proportional to real tokens; the Phase 2 eval tunes the actual numbers. For
English prose it lands within ~15% of BPE/WordPiece counts, and nomic-embed-text
accepts 8k tokens, so a 700-"token" chunk is nowhere near truncation.
"""

import re
from collections.abc import Iterator

TOKEN_RE = re.compile(r"\w+|[^\w\s]")


def count_tokens(text: str) -> int:
    return sum(1 for _ in TOKEN_RE.finditer(text))


def token_spans(text: str) -> Iterator[tuple[int, int]]:
    for m in TOKEN_RE.finditer(text):
        yield m.start(), m.end()
