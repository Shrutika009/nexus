"""Citation checking: every ``[n]`` the model writes must point at a real source.

Instructing a model to cite is not the same as it citing correctly, so nothing
reaches a caller unchecked. A citation is *fabricated* when its number is not
one of the numbered sources the model was given. Fabricated markers are removed
from the answer and counted, so the number served to users is zero by
construction and the count is still measurable in the eval.

:class:`CitationFilter` does the same job incrementally for streaming, holding
back only the few characters of an unfinished ``[...]`` marker.
"""

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field

# A marker is one or more numbers in brackets: [1], [1, 2], [1;2].
_MARKER = re.compile(r"\[\s*(\d+(?:\s*[,;]\s*\d+)*)\s*\]")
# While streaming: could these characters still grow into a marker?
_PARTIAL = re.compile(r"\[\s*\d*(?:\s*[,;]\s*\d*)*\s*\Z")
# Tidy up spacing left behind when a marker is deleted.
_SPACE_BEFORE_PUNCT = re.compile(r" +([.,;:!?)])")
_DOUBLE_SPACE = re.compile(r"[ \t]{2,}")

ABSTENTION = "I don't know based on the available documents."
_ABSTENTION_KEYS = ("i don't know", "i do not know", "cannot be answered", "not in the sources")


def is_abstention(answer: str) -> bool:
    """Whether the model declined to answer. Deliberately generous: a near-miss of
    the scripted wording still counts as an abstention, not as a grounded answer."""
    head = answer.strip().lower()[:160]
    return any(key in head for key in _ABSTENTION_KEYS)


def _numbers(group: str) -> list[int]:
    return [int(n) for n in re.split(r"[,;]", group) if n.strip()]


def _rewrite(group: str, valid: range, seen_valid: set[int], seen_bad: set[int]) -> str:
    """Rewrite one marker's contents, dropping numbers that aren't real sources."""
    keep = []
    for n in _numbers(group):
        if n in valid:
            seen_valid.add(n)
            keep.append(n)
        else:
            seen_bad.add(n)
    return "".join(f"[{n}]" for n in keep)


def _tidy(text: str) -> str:
    return _SPACE_BEFORE_PUNCT.sub(r"\1", _DOUBLE_SPACE.sub(" ", text))


@dataclass(frozen=True, slots=True)
class CitationCheck:
    text: str
    """The answer with fabricated markers removed."""
    cited: tuple[int, ...]
    """Source numbers actually cited, in ascending order."""
    fabricated: tuple[int, ...]
    """Numbers the model cited that were not among the sources."""
    abstained: bool

    @property
    def grounded(self) -> bool:
        """A non-abstaining answer that cites at least one real source."""
        return self.abstained or bool(self.cited)


def check_citations(answer: str, n_sources: int) -> CitationCheck:
    valid = range(1, n_sources + 1)
    seen_valid: set[int] = set()
    seen_bad: set[int] = set()
    text = _MARKER.sub(lambda m: _rewrite(m.group(1), valid, seen_valid, seen_bad), answer)
    return CitationCheck(
        text=_tidy(text).strip(),
        cited=tuple(sorted(seen_valid)),
        fabricated=tuple(sorted(seen_bad)),
        abstained=is_abstention(answer),
    )


@dataclass
class CitationFilter:
    """Streaming counterpart of :func:`check_citations`.

    Feed it generated pieces; it yields text that is safe to send on. Only an
    in-progress ``[...]`` is withheld, so output stays close to real time.
    """

    n_sources: int
    _buffer: str = ""
    _cited: set[int] = field(default_factory=set)
    _fabricated: set[int] = field(default_factory=set)
    _raw: list[str] = field(default_factory=list)

    def feed(self, piece: str) -> Iterator[str]:
        self._raw.append(piece)
        self._buffer += piece
        while True:
            start = self._buffer.find("[")
            if start == -1:
                if emit := self._buffer:
                    self._buffer = ""
                    yield emit
                return
            if start:  # text before the bracket is already safe
                yield self._buffer[:start]
                self._buffer = self._buffer[start:]
            if match := _MARKER.match(self._buffer):
                rewritten = _rewrite(
                    match.group(1), range(1, self.n_sources + 1), self._cited, self._fabricated
                )
                self._buffer = self._buffer[match.end() :]
                if rewritten:
                    yield rewritten
                continue
            if _PARTIAL.match(self._buffer):
                return  # might still become a marker; wait for more
            yield self._buffer[0]  # a lone "[" that can't start one
            self._buffer = self._buffer[1:]

    def close(self) -> Iterator[str]:
        """Flush whatever is held back. A trailing partial marker was never
        completed, so it is literal text, not a citation."""
        if rest := self._buffer:
            self._buffer = ""
            yield rest

    def result(self, text: str) -> CitationCheck:
        """The check for the answer as it was streamed (``text`` is what was sent)."""
        return CitationCheck(
            text=_tidy(text).strip(),
            cited=tuple(sorted(self._cited)),
            fabricated=tuple(sorted(self._fabricated)),
            abstained=is_abstention("".join(self._raw)),
        )


def cited_sources[T](sources: Sequence[T], cited: Sequence[int]) -> list[T]:
    """The source objects behind citation numbers (1-based), skipping any out of range."""
    return [sources[n - 1] for n in cited if 1 <= n <= len(sources)]
