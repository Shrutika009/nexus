"""The golden retrieval set: questions with evidence quotes over pinned source PDFs.

Relevance is defined by evidence, not by chunk id: a chunk is relevant to a
question if it contains one of the question's evidence quotes (after
normalisation). That keeps the labels valid when chunking parameters change,
which is exactly what the eval is used to tune.
"""

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import httpx

Style = Literal["lexical", "semantic", "mixed"]

_TRANSLATE = str.maketrans(
    {
        "\N{LEFT SINGLE QUOTATION MARK}": "'",
        "\N{RIGHT SINGLE QUOTATION MARK}": "'",
        "\N{LEFT DOUBLE QUOTATION MARK}": '"',
        "\N{RIGHT DOUBLE QUOTATION MARK}": '"',
        "\N{EN DASH}": "-",
        "\N{EM DASH}": "-",
        "\N{BULLET}": " ",
    }
)
_WS = re.compile(r"\s+")


def normalize_for_match(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).translate(_TRANSLATE).lower()
    return _WS.sub(" ", text).strip()


@dataclass(frozen=True, slots=True)
class Question:
    id: str
    doc: str
    style: Style
    question: str
    evidence: tuple[str, ...]

    def is_relevant(self, chunk_text: str) -> bool:
        haystack = normalize_for_match(chunk_text)
        return any(normalize_for_match(e) in haystack for e in self.evidence)


@dataclass(frozen=True, slots=True)
class Source:
    file: str
    title: str
    url: str
    sha256: str
    bytes: int


def load_questions(path: Path) -> list[Question]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            d = json.loads(line)
            out.append(Question(d["id"], d["doc"], d["style"], d["question"], tuple(d["evidence"])))
    ids = [q.id for q in out]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate question ids")
    return out


def load_sources(path: Path) -> list[Source]:
    return [Source(**d) for d in json.loads(path.read_text(encoding="utf-8"))["documents"]]


def fetch_sources(sources: list[Source], cache_dir: Path) -> dict[str, bytes]:
    """Return each source's bytes, downloading into ``cache_dir`` on first use.

    Every file is verified against its pinned SHA-256, so the eval never runs
    on a silently changed document.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    out: dict[str, bytes] = {}
    for s in sources:
        path = cache_dir / s.file
        if not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != s.sha256:
            if not s.url.startswith("https://"):
                raise ValueError(f"refusing non-HTTPS source URL: {s.url}")
            resp = httpx.get(
                s.url,
                timeout=120,
                follow_redirects=True,
                headers={"User-Agent": "nexus-eval/1.0"},
            )
            resp.raise_for_status()
            path.write_bytes(resp.content)
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest != s.sha256:
            raise ValueError(f"{s.file}: sha256 {digest} != pinned {s.sha256}")
        out[s.file] = data
    return out
