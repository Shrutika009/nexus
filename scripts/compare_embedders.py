"""Compare embedding models on the golden set (ADR 0004's Phase 2 promise).

    python scripts/compare_embedders.py [--models nomic-embed-text mxbai-embed-large bge-m3]

Runs after ``nexus-eval`` has ingested the golden corpus. For each model it
embeds the *same* chunks (same embedding input: title + section path + text)
and the questions, ranks by cosine similarity in memory (so models of any
dimension can be compared without a schema change), and fuses with the same
Postgres full-text candidates the production hybrid uses. RRF parameters are
chosen on the dev split per model; dev and test are both reported.

Writes docs/benchmarks/embedding-models.md.
"""

import argparse
import asyncio
import math
import statistics
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx
from sqlalchemy import text

from nexus.core.config import get_settings
from nexus.db.session import create_engine, create_sessionmaker
from nexus.eval.golden import Question, load_questions
from nexus.eval.run import SWEEP_K, SWEEP_WEIGHTS, score, split_of
from nexus.ingest.embedder import OllamaEmbedder
from nexus.retrieval.search import Candidate, rrf_fuse, sparse_candidates

# Each model's documented retrieval prompts.
MODELS: dict[str, tuple[int, str, str]] = {
    "nomic-embed-text": (768, "search_query: ", "search_document: "),
    "mxbai-embed-large": (1024, "Represent this sentence for searching relevant passages: ", ""),
    "bge-m3": (1024, "", ""),
}


@dataclass(frozen=True, slots=True)
class Result:
    model: str
    dim: int
    embed_s: float
    dense_dev: float
    dense_test: float
    hybrid_dev: float
    hybrid_test: float
    tuned: tuple[int, float, float]


def fuse_all(
    questions: list[Question],
    dense: dict[str, list[Candidate]],
    sparse: dict[str, list[Candidate]],
    params: tuple[int, float, float],
) -> dict[str, list[uuid.UUID]]:
    rk, wd, ws = params
    return {
        q.id: [
            f.chunk_id
            for f in rrf_fuse(dense[q.id], sparse[q.id], k=rk, dense_weight=wd, sparse_weight=ws)
        ]
        for q in questions
    }


def cosine_rank(query: list[float], docs: dict[uuid.UUID, list[float]], n: int) -> list[Candidate]:
    qn = math.sqrt(sum(x * x for x in query))
    sims = []
    for cid, v in docs.items():
        dot = sum(a * b for a, b in zip(query, v, strict=True))
        sims.append((dot / (qn * math.sqrt(sum(x * x for x in v))), cid))
    sims.sort(key=lambda s: (-s[0], str(s[1])))
    return [Candidate(cid, s) for s, cid in sims[:n]]


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", nargs="+", default=list(MODELS))
    ap.add_argument("--out", type=Path, default=Path("docs/benchmarks/embedding-models.md"))
    args = ap.parse_args()

    settings = get_settings()
    questions: list[Question] = load_questions(Path("eval/golden/questions.jsonl"))
    engine = create_engine(settings)
    sm = create_sessionmaker(engine)
    async with sm() as s:
        org = (
            await s.execute(text("SELECT id FROM organizations WHERE name LIKE 'eval-golden-%'"))
        ).scalar_one()
        rows = (
            await s.execute(
                text("SELECT id, context, text FROM chunks WHERE org_id = :o"), {"o": org}
            )
        ).all()
        sparse = {
            q.id: await sparse_candidates(s, org, q.question, limit=settings.search_candidates)
            for q in questions
        }
    await engine.dispose()
    inputs = {r.id: (f"{r.context}\n\n{r.text}" if r.context else r.text) for r in rows}
    relevant = {q.id: {r.id for r in rows if q.is_relevant(r.text)} for q in questions}
    dev = [q for q in questions if split_of(q.id) == "dev"]
    test = [q for q in questions if split_of(q.id) == "test"]

    def mean_ndcg(qs: list[Question], ranked: dict[str, list[uuid.UUID]]) -> float:
        return statistics.fmean(score(ranked[q.id], relevant[q.id], 10)["ndcg@10"] for q in qs)

    results: list[Result] = []
    async with httpx.AsyncClient(base_url=settings.ollama_base_url, timeout=600) as client:
        for model in args.models:
            dim, qp, dp = MODELS[model]
            emb = OllamaEmbedder(
                client, model=model, dim=dim, batch_size=16, document_prefix=dp, query_prefix=qp
            )
            version = await emb.resolve_version()
            t = time.perf_counter()
            ids = list(inputs)
            vecs = await emb.embed_documents([inputs[i] for i in ids])
            doc_vecs = dict(zip(ids, vecs, strict=True))
            embed_s = time.perf_counter() - t
            dense = {
                q.id: cosine_rank(await emb.embed_query(q.question), doc_vecs, 50)
                for q in questions
            }
            dense_ids = {qid: [c.chunk_id for c in cs] for qid, cs in dense.items()}

            grid = [(rk, wd, ws) for rk in SWEEP_K for wd, ws in SWEEP_WEIGHTS]
            best = max(grid, key=lambda p: mean_ndcg(dev, fuse_all(dev, dense, sparse, p)))
            tuned = fuse_all(questions, dense, sparse, best)
            results.append(
                Result(
                    model=version,
                    dim=dim,
                    embed_s=embed_s,
                    dense_dev=mean_ndcg(dev, dense_ids),
                    dense_test=mean_ndcg(test, dense_ids),
                    hybrid_dev=mean_ndcg(dev, tuned),
                    hybrid_test=mean_ndcg(test, tuned),
                    tuned=best,
                )
            )
            print(results[-1], flush=True)

    sparse_ids = {qid: [c.chunk_id for c in cs] for qid, cs in sparse.items()}
    lines = [
        "# Embedding model comparison (golden set)",
        "",
        f"Generated {datetime.now(UTC):%Y-%m-%d %H:%M} UTC by `scripts/compare_embedders.py`. "
        f"{len(rows)} chunks, {len(dev)} dev / {len(test)} test questions; nDCG@10. "
        "Hybrid = RRF of the model's dense ranking with Postgres full-text candidates, "
        "parameters chosen on dev per model. Embedding time is for all chunks on CPU "
        "(Ollama in Docker, 4 vCPUs, no GPU).",
        "",
        f"Keyword-only (Postgres FTS) for reference: dev {mean_ndcg(dev, sparse_ids):.3f}, "
        f"test {mean_ndcg(test, sparse_ids):.3f}.",
        "",
        "| Model | Dim | Dense dev | Dense test | Hybrid dev | Hybrid test | RRF k, weights | "
        "Embed time |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in results:
        rk, wd, ws = r.tuned
        lines.append(
            f"| `{r.model}` | {r.dim} | {r.dense_dev:.3f} | {r.dense_test:.3f} | "
            f"{r.hybrid_dev:.3f} | {r.hybrid_test:.3f} | {rk}, {wd:g}:{ws:g} | "
            f"{r.embed_s / 60:.1f} min |"
        )
    args.out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    asyncio.run(main())
