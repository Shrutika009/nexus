"""Reference Okapi BM25 over the same Postgres lexemes the full-text index uses.

Eval-only. It answers one question from ADR 0002: how much do we lose by ranking
keyword matches with Postgres ``ts_rank`` instead of true BM25? Using Postgres's
own tokenisation and stemming means the comparison isolates the scoring function.
"""

import math
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from nexus.retrieval.search import Candidate


@dataclass(slots=True)
class Bm25Index:
    tf: dict[uuid.UUID, Counter[str]]
    doc_len: dict[uuid.UUID, int]
    df: Counter[str]
    k1: float = 1.2
    b: float = 0.75

    @property
    def avgdl(self) -> float:
        return sum(self.doc_len.values()) / max(len(self.doc_len), 1)

    def idf(self, term: str) -> float:
        n, df = len(self.doc_len), self.df.get(term, 0)
        return math.log(1 + (n - df + 0.5) / (df + 0.5))

    def score(self, terms: list[str], limit: int) -> list[Candidate]:
        avgdl = self.avgdl
        scores: defaultdict[uuid.UUID, float] = defaultdict(float)
        for t in set(terms):
            idf = self.idf(t)
            for doc, tfs in self.tf.items():
                f = tfs.get(t)
                if f:
                    norm = 1 - self.b + self.b * self.doc_len[doc] / avgdl
                    scores[doc] += idf * f * (self.k1 + 1) / (f + self.k1 * norm)
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], str(kv[0])))[:limit]
        return [Candidate(doc, s) for doc, s in ranked]


async def build_index(session: AsyncSession, org_id: uuid.UUID) -> Bm25Index:
    rows = await session.execute(
        text(
            """
            SELECT c.id, u.lexeme, coalesce(cardinality(u.positions), 1) AS tf
            FROM chunks c, unnest(c.tsv) AS u
            WHERE c.org_id = :org_id
            """
        ),
        {"org_id": org_id},
    )
    tf: dict[uuid.UUID, Counter[str]] = {}
    df: Counter[str] = Counter()
    for chunk_id, lexeme, count in rows:
        tf.setdefault(chunk_id, Counter())[lexeme] = count
        df[lexeme] += 1
    return Bm25Index(tf=tf, doc_len={d: sum(c.values()) for d, c in tf.items()}, df=df)


async def query_terms(session: AsyncSession, query: str) -> list[str]:
    rows = await session.execute(
        text("SELECT unnest(tsvector_to_array(to_tsvector('english', :q)))"), {"q": query}
    )
    return [r[0] for r in rows]
