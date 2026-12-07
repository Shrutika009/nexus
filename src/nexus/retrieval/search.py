"""Hybrid retrieval: dense (pgvector HNSW) + sparse (Postgres full-text), fused with RRF.

Every query is scoped to one organization; there is no code path that searches
without ``org_id`` (docs/adr/0003-tenant-isolation.md).

Retrieval is split into candidate generation (:func:`dense_candidates`,
:func:`sparse_candidates`) and fusion (:func:`rrf_fuse`), so the evaluation
can fuse the *same* candidates under different settings without re-querying.
"""

import logging
import time
import uuid
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from enum import StrEnum

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from nexus.cache import CachedRanking, RetrievalCache, retrieval_fingerprint
from nexus.ingest.embedder import Embedder, EmbeddingConfigError, EmbeddingError
from nexus.observability.metrics import SEARCHES, observe_stage
from nexus.observability.tracing import tracer

log = logging.getLogger(__name__)


class Mode(StrEnum):
    HYBRID = "hybrid"
    DENSE = "dense"
    SPARSE = "sparse"


@dataclass(frozen=True, slots=True)
class SearchConfig:
    # Mirrors the Settings defaults (docs/adr/0007-hybrid-retrieval-and-evaluation.md).
    candidates: int = 50
    rrf_k: int = 10
    dense_weight: float = 0.25
    sparse_weight: float = 1.0
    ef_search: int = 100


@dataclass(frozen=True, slots=True)
class Candidate:
    chunk_id: uuid.UUID
    score: float  # cosine similarity (dense) or ts_rank (sparse); only comparable within a list


@dataclass(frozen=True, slots=True)
class Fused:
    chunk_id: uuid.UUID
    score: float
    dense_rank: int | None
    sparse_rank: int | None


@dataclass(frozen=True, slots=True)
class Hit:
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    document_title: str | None
    filename: str
    ordinal: int
    text: str
    page_start: int
    page_end: int
    heading_path: list[str]
    score: float
    dense_rank: int | None
    sparse_rank: int | None


@dataclass(slots=True)
class SearchResult:
    hits: list[Hit]
    mode: Mode
    degraded: str | None = None
    timings_ms: dict[str, float] = field(default_factory=dict)
    top_similarity: float | None = None
    """Cosine similarity of the nearest chunk, or ``None`` if dense search did not run.

    Unlike the fused RRF score this is comparable across queries, which is what
    makes it usable as a confidence signal (:mod:`nexus.generation.answer`).
    """


def _doc_filter(document_ids: Sequence[uuid.UUID] | None) -> str:
    return "AND document_id = ANY(:document_ids)" if document_ids else ""


async def dense_candidates(
    session: AsyncSession,
    org_id: uuid.UUID,
    query_vector: Sequence[float],
    *,
    model_version: str,
    limit: int,
    ef_search: int = 100,
    document_ids: Sequence[uuid.UUID] | None = None,
) -> list[Candidate]:
    """Nearest chunks by cosine distance, restricted to the org and to vectors from
    the same embedding model (vectors from different models are not comparable)."""
    # Iterative scan keeps returning neighbours until `limit` rows pass the org
    # filter, instead of filtering a fixed-size candidate set down to too few.
    await session.execute(text(f"SET LOCAL hnsw.ef_search = {int(ef_search)}"))
    await session.execute(text("SET LOCAL hnsw.iterative_scan = relaxed_order"))
    stmt = text(
        f"""
        WITH nearest AS MATERIALIZED (
            SELECT id, embedding <=> CAST(:vec AS vector) AS distance
            FROM chunks
            WHERE org_id = :org_id AND embedding_model = :model {_doc_filter(document_ids)}
            ORDER BY embedding <=> CAST(:vec AS vector)
            LIMIT :limit
        )
        SELECT id, 1 - distance AS similarity FROM nearest ORDER BY distance
        """  # noqa: S608 (only a fixed fragment is interpolated)
    )
    params: dict[str, object] = {
        "vec": "[" + ",".join(f"{x:.7g}" for x in query_vector) + "]",
        "org_id": org_id,
        "model": model_version,
        "limit": limit,
    }
    if document_ids:
        params["document_ids"] = list(document_ids)
    rows = await session.execute(stmt, params)
    return [Candidate(r.id, float(r.similarity)) for r in rows]


async def sparse_candidates(
    session: AsyncSession,
    org_id: uuid.UUID,
    query: str,
    *,
    limit: int,
    document_ids: Sequence[uuid.UUID] | None = None,
) -> list[Candidate]:
    """Full-text candidates. Natural-language questions are turned into an OR of
    their stemmed terms (an AND would match almost nothing), ranked by ``ts_rank``
    normalised by document length."""
    stmt = text(
        f"""
        WITH q AS (
            SELECT to_tsquery('simple', string_agg(quote_literal(lexeme), ' | ')) AS query
            FROM unnest(tsvector_to_array(to_tsvector('english', :query))) AS lexeme
        )
        SELECT c.id, ts_rank(c.tsv, q.query, 1) AS rank
        FROM chunks c, q
        WHERE q.query IS NOT NULL
          AND c.org_id = :org_id {_doc_filter(document_ids)}
          AND c.tsv @@ q.query
        ORDER BY rank DESC, c.id
        LIMIT :limit
        """  # noqa: S608 (only a fixed fragment is interpolated)
    )
    params: dict[str, object] = {"query": query, "org_id": org_id, "limit": limit}
    if document_ids:
        params["document_ids"] = list(document_ids)
    rows = await session.execute(stmt, params)
    return [Candidate(r.id, float(r.rank)) for r in rows]


def rrf_fuse(
    dense: Sequence[Candidate],
    sparse: Sequence[Candidate],
    *,
    k: int = 60,
    dense_weight: float = 1.0,
    sparse_weight: float = 1.0,
) -> list[Fused]:
    """Reciprocal Rank Fusion: score = sum over lists of weight / (k + rank).

    Uses ranks, not raw scores, because cosine similarity and ts_rank are on
    incomparable scales. Ties break deterministically by chunk id.
    """
    d_rank = {c.chunk_id: i for i, c in enumerate(dense, start=1)}
    s_rank = {c.chunk_id: i for i, c in enumerate(sparse, start=1)}
    fused = []
    for cid in d_rank.keys() | s_rank.keys():
        dr, sr = d_rank.get(cid), s_rank.get(cid)
        score = (dense_weight / (k + dr) if dr else 0.0) + (sparse_weight / (k + sr) if sr else 0.0)
        fused.append(Fused(cid, score, dr, sr))
    fused.sort(key=lambda f: (-f.score, str(f.chunk_id)))
    return fused


async def load_hits(session: AsyncSession, org_id: uuid.UUID, ranked: Sequence[Fused]) -> list[Hit]:
    if not ranked:
        return []
    rows = await session.execute(
        text(
            """
            SELECT c.id, c.document_id, d.title, d.filename, c.ordinal, c.text,
                   c.page_start, c.page_end, c.heading_path
            FROM chunks c JOIN documents d ON d.id = c.document_id
            WHERE c.org_id = :org_id AND c.id = ANY(:ids)
            """
        ),
        {"org_id": org_id, "ids": [f.chunk_id for f in ranked]},
    )
    by_id = {r.id: r for r in rows}
    return [
        Hit(
            chunk_id=f.chunk_id,
            document_id=r.document_id,
            document_title=r.title,
            filename=r.filename,
            ordinal=r.ordinal,
            text=r.text,
            page_start=r.page_start,
            page_end=r.page_end,
            heading_path=list(r.heading_path),
            score=f.score,
            dense_rank=f.dense_rank,
            sparse_rank=f.sparse_rank,
        )
        for f in ranked
        if (r := by_id.get(f.chunk_id)) is not None
    ]


def _single(cands: Sequence[Candidate], *, dense: bool) -> list[Fused]:
    return [
        Fused(c.chunk_id, c.score, i if dense else None, None if dense else i)
        for i, c in enumerate(cands, start=1)
    ]


async def search(
    session: AsyncSession,
    embedder: Embedder,
    org_id: uuid.UUID,
    query: str,
    *,
    k: int = 10,
    mode: Mode = Mode.HYBRID,
    config: SearchConfig | None = None,
    document_ids: Sequence[uuid.UUID] | None = None,
    cache: RetrievalCache | None = None,
) -> SearchResult:
    """Top-``k`` chunks for ``query`` within one organization.

    If the embedding service is unavailable, hybrid search degrades to keyword
    search (and says so in ``degraded``) rather than failing. With ``cache``,
    a repeated query in the same organization reuses the previous ranking
    (chunk ids only; the chunks are always re-read under the tenant filter).
    """
    with tracer.start_as_current_span("retrieval.search") as span:
        span.set_attribute("retrieval.mode", mode.value)
        span.set_attribute("retrieval.k", k)
        result = await _search(
            session, embedder, org_id, query, k=k, mode=mode, cfg=config or SearchConfig(),
            document_ids=document_ids, cache=cache,
        )  # fmt: skip
        span.set_attribute("retrieval.hits", len(result.hits))
        span.set_attribute("retrieval.cached", "cache" in result.timings_ms)
        if result.degraded:
            span.set_attribute("retrieval.degraded", True)
    SEARCHES.labels(mode.value, str(result.degraded is not None).lower()).inc()
    for stage, ms in result.timings_ms.items():
        observe_stage(f"retrieval_{stage}", ms / 1000)
    return result


async def _fingerprint(  # noqa: PLR0917 (private helper; mirrors search()'s arguments)
    embedder: Embedder,
    query: str,
    k: int,
    mode: Mode,
    cfg: SearchConfig,
    document_ids: Sequence[uuid.UUID] | None,
    cache: RetrievalCache | None,
) -> str | None:
    """The cache key for this retrieval, or ``None`` if it must not be cached."""
    if cache is None:
        return None
    try:
        # Dense results depend on the embedding model, so its version is in the key.
        version = "" if mode is Mode.SPARSE else await embedder.ensure_version()
    except (EmbeddingError, EmbeddingConfigError):
        return None  # degraded results are never cached
    return retrieval_fingerprint(
        query=query,
        k=k,
        mode=mode.value,
        config=asdict(cfg),
        documents=sorted(str(d) for d in document_ids or ()),
        model=version,
    )


async def _search(
    session: AsyncSession,
    embedder: Embedder,
    org_id: uuid.UUID,
    query: str,
    *,
    k: int,
    mode: Mode,
    cfg: SearchConfig,
    document_ids: Sequence[uuid.UUID] | None,
    cache: RetrievalCache | None,
) -> SearchResult:
    n = max(k, cfg.candidates)
    timings: dict[str, float] = {}
    degraded: str | None = None
    t0 = time.perf_counter()

    def ms(since: float) -> float:
        return round((time.perf_counter() - since) * 1000, 1)

    fingerprint = await _fingerprint(embedder, query, k, mode, cfg, document_ids, cache)
    if (
        cache is not None
        and fingerprint is not None
        and (cached := await cache.get(org_id, fingerprint))
    ):
        timings["cache"] = ms(t0)
        t1 = time.perf_counter()
        hits = await load_hits(session, org_id, [Fused(*r) for r in cached.ranked])
        timings["load"] = ms(t1)
        timings["total"] = ms(t0)
        return SearchResult(
            hits=hits, mode=mode, timings_ms=timings, top_similarity=cached.top_similarity
        )

    dense: list[Candidate] = []
    if mode in (Mode.DENSE, Mode.HYBRID):
        try:
            with tracer.start_as_current_span("retrieval.embed_query"):
                version = await embedder.ensure_version()
                vector = await embedder.embed_query(query)
            timings["embed"] = ms(t0)
            t1 = time.perf_counter()
            with tracer.start_as_current_span("retrieval.dense"):
                dense = await dense_candidates(
                    session,
                    org_id,
                    vector,
                    model_version=version,
                    limit=n,
                    ef_search=cfg.ef_search,
                    document_ids=document_ids,
                )
            timings["dense"] = ms(t1)
        except (EmbeddingError, EmbeddingConfigError) as exc:
            if mode is Mode.DENSE:
                raise
            log.warning("dense retrieval unavailable; using keyword search", exc_info=True)
            degraded = f"dense retrieval unavailable ({type(exc).__name__}); keyword results only"

    sparse: list[Candidate] = []
    if mode in (Mode.SPARSE, Mode.HYBRID):
        t2 = time.perf_counter()
        with tracer.start_as_current_span("retrieval.sparse"):
            sparse = await sparse_candidates(
                session, org_id, query, limit=n, document_ids=document_ids
            )
        timings["sparse"] = ms(t2)

    if mode is Mode.DENSE:
        ranked = _single(dense, dense=True)
    elif mode is Mode.SPARSE or degraded:
        ranked = _single(sparse, dense=False)
    else:
        ranked = rrf_fuse(
            dense,
            sparse,
            k=cfg.rrf_k,
            dense_weight=cfg.dense_weight,
            sparse_weight=cfg.sparse_weight,
        )
    top_similarity = dense[0].score if dense else None
    if cache is not None and fingerprint is not None and degraded is None:
        await cache.put(
            org_id,
            fingerprint,
            CachedRanking(
                ranked=[(f.chunk_id, f.score, f.dense_rank, f.sparse_rank) for f in ranked[:k]],
                top_similarity=top_similarity,
            ),
        )
    t3 = time.perf_counter()
    with tracer.start_as_current_span("retrieval.load"):
        hits = await load_hits(session, org_id, ranked[:k])
    timings["load"] = ms(t3)
    timings["total"] = ms(t0)
    return SearchResult(
        hits=hits,
        mode=mode,
        degraded=degraded,
        timings_ms=timings,
        top_similarity=top_similarity,
    )
