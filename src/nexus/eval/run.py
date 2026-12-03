"""Retrieval evaluation on the golden set: ``nexus-eval``.

    nexus-eval                                   # run, write eval/results/golden.{json,md}
    nexus-eval --baseline eval/baseline.json     # ...and fail if quality regressed (CI)
    nexus-eval --write-baseline                  # accept current numbers as the new baseline

Steps:

1. Download the pinned source PDFs (SHA-256 verified) and ingest them through
   the real pipeline (parse → chunk → embed → store) into a dedicated
   organization. The org name carries a fingerprint of the sources, parser,
   chunker, chunk settings and embedding model, so an unchanged corpus is reused
   and any change forces a fresh ingest.
2. For every question, collect dense, full-text and reference-BM25 candidates
   with the production retrieval functions, then score each mode: dense,
   sparse (Postgres FTS), hybrid (RRF of dense + FTS), plus bm25 and
   hybrid_bm25 as reference points.
3. Report Recall@k, MRR@k, nDCG@k overall and per question style, paired
   bootstrap intervals for hybrid vs each single retriever, an RRF parameter
   sweep, and retrieval latency.
"""

import argparse
import asyncio
import contextlib
import hashlib
import inspect
import json
import statistics
import sys
import time
import uuid
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.core.config import Settings, get_settings
from nexus.db.models import Document, DocumentStatus, Organization
from nexus.db.session import create_engine, create_sessionmaker
from nexus.eval import bm25
from nexus.eval.golden import Question, fetch_sources, load_questions, load_sources
from nexus.eval.metrics import mrr_at_k, ndcg_at_k, paired_bootstrap, recall_at_k
from nexus.ingest import chunker, parser
from nexus.ingest.embedder import Embedder, open_embedder
from nexus.ingest.pipeline import IngestContext, Outcome, ingest_document
from nexus.ingest.queue import RecordingQueue, new_job_id
from nexus.retrieval.search import Candidate, dense_candidates, rrf_fuse, sparse_candidates
from nexus.storage import InMemoryObjectStore

MODES = ("dense", "sparse", "bm25", "hybrid", "hybrid_bm25")
GATED_MODES = ("dense", "sparse", "hybrid")
GATED_METRICS = ("recall@10", "mrr@10", "ndcg@10")
SWEEP_K = (10, 30, 60, 100)
# Only the ratio matters (RRF scores are compared, not added across queries).
SWEEP_WEIGHTS = ((1.0, 1.0), (1.0, 0.5), (0.5, 1.0), (1.0, 0.25), (0.25, 1.0))


def fingerprint(settings: Settings, source_shas: list[str], model_version: str) -> str:
    h = hashlib.sha256()
    for part in (
        *sorted(source_shas),
        inspect.getsource(parser),
        inspect.getsource(chunker),
        str(
            (
                settings.chunk_max_tokens,
                settings.chunk_target_tokens,
                settings.chunk_overlap_tokens,
                settings.chunk_min_section_tokens,
            )
        ),
        model_version,
    ):
        h.update(part.encode())
    return h.hexdigest()[:12]


async def prepare_corpus(
    sm: async_sessionmaker[AsyncSession],
    ctx_factory: Any,
    pdfs: dict[str, bytes],
    org_name: str,
    *,
    fresh: bool,
) -> uuid.UUID:
    """Return the eval org, ingesting the PDFs into it unless an identical corpus exists."""
    async with sm() as s:
        # Remove eval orgs for other fingerprints (stale corpora).
        await s.execute(
            delete(Organization).where(
                Organization.name.like("eval-golden-%"), Organization.name != org_name
            )
        )
        org = await s.scalar(select(Organization).where(Organization.name == org_name))
        if org is not None and fresh:
            await s.delete(org)
            org = None
        if org is not None:
            ready = await s.scalar(
                select(text("count(*)"))
                .select_from(Document)
                .where(Document.org_id == org.id, Document.status == DocumentStatus.READY)
            )
            if ready == len(pdfs):
                await s.commit()
                print(f"reusing corpus {org_name}")
                return org.id
            await s.delete(org)
        org = Organization(name=org_name)
        s.add(org)
        await s.commit()
        org_id = org.id

    ctx: IngestContext = ctx_factory()
    store = ctx.store
    if not isinstance(store, InMemoryObjectStore):
        raise TypeError("eval ingestion expects an in-memory object store")
    for name, data in sorted(pdfs.items()):
        doc_id = uuid.uuid4()
        key = f"eval/{doc_id}.pdf"
        store.objects[key] = data
        async with sm() as s:
            s.add(
                Document(
                    id=doc_id,
                    org_id=org_id,
                    filename=name,
                    content_type="application/pdf",
                    size_bytes=len(data),
                    sha256=hashlib.sha256(data).hexdigest(),
                    storage_key=key,
                    status=DocumentStatus.PENDING,
                    attempts=0,
                    job_id=new_job_id(doc_id),
                )
            )
            await s.commit()
        t = time.perf_counter()
        outcome = await ingest_document(ctx, doc_id)
        if outcome is not Outcome.READY:
            raise RuntimeError(f"{name}: ingestion ended with {outcome}")
        print(f"  ingested {name} in {time.perf_counter() - t:.0f}s")
    return org_id


def score(ranked_ids: list[uuid.UUID], relevant: set[uuid.UUID], k: int) -> dict[str, float]:
    rel = [cid in relevant for cid in ranked_ids[:k]]
    n = len(relevant)
    return {
        "recall@5": recall_at_k(rel, n, 5),
        f"recall@{k}": recall_at_k(rel, n, k),
        f"mrr@{k}": mrr_at_k(rel, k),
        f"ndcg@{k}": ndcg_at_k(rel, n, k),
    }


def split_of(question_id: str) -> str:
    """Deterministic ~40/60 dev/test split by question id (stable as questions are added)."""
    return "dev" if hashlib.sha256(question_id.encode()).digest()[0] % 10 < 4 else "test"  # noqa: PLR2004


def mean_metrics(rows: list[dict[str, float]]) -> dict[str, float]:
    return {m: round(statistics.fmean(r[m] for r in rows), 4) for m in rows[0]}


async def evaluate(
    sm: async_sessionmaker[AsyncSession],
    embedder: Embedder,
    org_id: uuid.UUID,
    *,
    questions: list[Question],
    settings: Settings,
    k: int,
) -> dict[str, Any]:
    async with sm() as s:
        chunks = (
            await s.execute(text("SELECT id, text FROM chunks WHERE org_id = :o"), {"o": org_id})
        ).all()
        index = await bm25.build_index(s, org_id)
    relevant = {q.id: {cid for cid, t in chunks if q.is_relevant(t)} for q in questions}
    missing = [qid for qid, r in relevant.items() if not r]
    if missing:
        raise RuntimeError(f"questions with no relevant chunk in the corpus: {missing}")

    version = await embedder.ensure_version()
    n = settings.search_candidates
    cands: dict[str, dict[str, list[Candidate]]] = {}
    latency: dict[str, list[float]] = {"embed": [], "dense": [], "sparse": []}
    for q in questions:
        t0 = time.perf_counter()
        vec = await embedder.embed_query(q.question)
        t1 = time.perf_counter()
        async with sm() as s:
            dense = await dense_candidates(
                s, org_id, vec, model_version=version, limit=n, ef_search=settings.hnsw_ef_search
            )
        t2 = time.perf_counter()
        async with sm() as s:
            sparse = await sparse_candidates(s, org_id, q.question, limit=n)
            terms = await bm25.query_terms(s, q.question)
        t3 = time.perf_counter()
        latency["embed"].append((t1 - t0) * 1000)
        latency["dense"].append((t2 - t1) * 1000)
        latency["sparse"].append((t3 - t2) * 1000)
        cands[q.id] = {"dense": dense, "sparse": sparse, "bm25": index.score(terms, n)}

    def ranking(qid: str, mode: str, rrf_k: int, wd: float, ws: float) -> list[uuid.UUID]:
        c = cands[qid]
        if mode in ("dense", "sparse", "bm25"):
            return [x.chunk_id for x in c[mode]]
        other = c["sparse"] if mode == "hybrid" else c["bm25"]
        fused = rrf_fuse(c["dense"], other, k=rrf_k, dense_weight=wd, sparse_weight=ws)
        return [f.chunk_id for f in fused]

    ndcg = f"ndcg@{k}"
    dev = [q for q in questions if split_of(q.id) == "dev"]
    test = [q for q in questions if split_of(q.id) == "test"]

    def mean_ndcg(qs: list[Question], rk: int, wd: float, ws: float) -> float:
        return statistics.fmean(
            score(ranking(q.id, "hybrid", rk, wd, ws), relevant[q.id], k)[ndcg] for q in qs
        )

    # Fusion parameters are chosen on the dev split only; test numbers for the
    # tuned configuration are therefore an honest held-out estimate.
    grid = [(rk, wd, ws) for rk in SWEEP_K for wd, ws in SWEEP_WEIGHTS]
    sweep = [
        {
            "rrf_k": rk,
            "dense_weight": wd,
            "sparse_weight": ws,
            "dev": round(mean_ndcg(dev, rk, wd, ws), 4),
            "test": round(mean_ndcg(test, rk, wd, ws), 4),
        }
        for rk, wd, ws in grid
    ]
    best = max(sweep, key=lambda s: s["dev"])  # first maximum in grid order: deterministic
    tuned = (int(best["rrf_k"]), float(best["dense_weight"]), float(best["sparse_weight"]))
    default = (settings.rrf_k, settings.rrf_dense_weight, settings.rrf_sparse_weight)

    per_q: dict[str, dict[str, dict[str, float]]] = {
        mode: {q.id: score(ranking(q.id, mode, *default), relevant[q.id], k) for q in questions}
        for mode in MODES
    }
    per_q["hybrid_tuned"] = {
        q.id: score(ranking(q.id, "hybrid", *tuned), relevant[q.id], k) for q in questions
    }
    styles = sorted({q.style for q in questions})
    modes_out = {
        mode: {
            "overall": mean_metrics(list(rows.values())),
            "dev": mean_metrics([rows[q.id] for q in dev]),
            "test": mean_metrics([rows[q.id] for q in test]),
            "by_style": {
                st: mean_metrics([rows[q.id] for q in questions if q.style == st]) for st in styles
            },
        }
        for mode, rows in per_q.items()
    }

    def compare(a: str, b: str, qs: list[Question]) -> dict[str, Any]:
        cmp = paired_bootstrap(
            [per_q[a][q.id][ndcg] for q in qs], [per_q[b][q.id][ndcg] for q in qs]
        )
        return asdict(cmp) | {"metric": ndcg, "questions": len(qs)}

    # On test only: the configured parameters may themselves have been tuned on dev.
    comparisons = {
        "test: hybrid vs dense": compare("hybrid", "dense", test),
        "test: hybrid vs sparse": compare("hybrid", "sparse", test),
        "test: hybrid vs bm25 (reference)": compare("hybrid", "bm25", test),
    }
    if tuned != default:
        comparisons["test: hybrid (re-tuned on dev) vs configured"] = compare(
            "hybrid_tuned", "hybrid", test
        )
    return {
        "modes": modes_out,
        "comparisons": comparisons,
        "sweep": sweep,
        "tuned": {"rrf_k": tuned[0], "dense_weight": tuned[1], "sparse_weight": tuned[2]},
        "split": {"dev": len(dev), "test": len(test)},
        "latency_ms": {
            name: {
                "p50": round(statistics.median(v), 1),
                "p95": round(sorted(v)[int(0.95 * (len(v) - 1))], 1),
            }
            for name, v in latency.items()
        },
        "questions_by_style": {st: sum(q.style == st for q in questions) for st in styles},
        "relevant_chunks_per_question": round(
            statistics.fmean(len(r) for r in relevant.values()), 2
        ),
        "corpus_chunks": len(chunks),
        "per_question": {
            mode: {qid: round(m[ndcg], 4) for qid, m in rows.items()}
            for mode, rows in per_q.items()
        },
    }


def render_markdown(res: dict[str, Any]) -> str:
    meta, k = res["meta"], res["meta"]["k"]
    metrics = ["recall@5", f"recall@{k}", f"mrr@{k}", f"ndcg@{k}"]
    names = {
        "sparse": "sparse (Postgres FTS)",
        "bm25": "bm25 (reference)",
        "hybrid": "**hybrid (configured RRF)**",
        "hybrid_bm25": "hybrid over bm25 (reference)",
        "hybrid_tuned": "hybrid (RRF re-tuned on dev)",
    }
    t = res["tuned"]
    lines = [
        "# Retrieval evaluation: golden set",
        "",
        f"- {meta['questions']} questions over {meta['documents']} NIST publications "
        f"({res['corpus_chunks']} chunks, {res['relevant_chunks_per_question']} relevant "
        "chunks per question on average); questions by style: "
        + ", ".join(f"{s} {n}" for s, n in res["questions_by_style"].items()),
        f"- Split by question id: {res['split']['dev']} dev / {res['split']['test']} test. "
        "Fusion parameters are tuned on dev only; **test is the held-out estimate**.",
        f"- Embedding model `{meta['embedding_model']}`; {meta['candidates']} candidates per "
        f"retriever. Configured RRF k={meta['rrf_k']}, dense:sparse "
        f"{meta['rrf_dense_weight']:g}:{meta['rrf_sparse_weight']:g}; best on dev this run: "
        f"k={t['rrf_k']}, {t['dense_weight']:g}:{t['sparse_weight']:g}"
        + (
            " (the same)."
            if (t["rrf_k"], t["dense_weight"], t["sparse_weight"])
            == (meta["rrf_k"], meta["rrf_dense_weight"], meta["rrf_sparse_weight"])
            else " (differs: consider re-tuning)."
        ),
        f"- Corpus fingerprint `{meta['fingerprint']}`; generated {meta['generated_at']}",
    ]
    for split, title in (("test", "Test split (held out)"), ("overall", "All questions")):
        lines += ["", f"## {title}", "", "| Mode | " + " | ".join(metrics) + " |"]
        lines.append("|---|" + "---|" * len(metrics))
        for mode, data in res["modes"].items():
            cells = " | ".join(f"{data[split][m]:.3f}" for m in metrics)
            lines.append(f"| {names.get(mode, mode)} | {cells} |")

    styles = list(res["questions_by_style"])
    lines += ["", f"## nDCG@{k} by question style (all questions)", ""]
    lines += ["| Mode | " + " | ".join(styles) + " |", "|---|" + "---|" * len(styles)]
    for mode, data in res["modes"].items():
        cells = " | ".join(f"{data['by_style'][st][f'ndcg@{k}']:.3f}" for st in styles)
        lines.append(f"| {names.get(mode, mode)} | {cells} |")

    lines += ["", f"## Is hybrid better? (paired bootstrap on nDCG@{k}, 10,000 resamples)", ""]
    lines += ["| Comparison | Δ | 95% CI | wins / ties / losses |", "|---|---|---|---|"]
    for name, c in res["comparisons"].items():
        verdict = " (significant)" if c["ci_low"] > 0 or c["ci_high"] < 0 else ""
        lines.append(
            f"| {name} | {c['mean_diff']:+.3f}{verdict} | "
            f"[{c['ci_low']:+.3f}, {c['ci_high']:+.3f}] | "
            f"{c['wins']} / {c['ties']} / {c['losses']} |"
        )

    lines += ["", f"## RRF sensitivity (nDCG@{k}, dev / test)", ""]
    weights = [f"{wd:g}:{ws:g}" for wd, ws in SWEEP_WEIGHTS]
    lines += ["| rrf_k | " + " | ".join(f"dense:sparse {w}" for w in weights) + " |"]
    lines.append("|---|" + "---|" * len(weights))
    for rk in SWEEP_K:
        row = [s for s in res["sweep"] if s["rrf_k"] == rk]
        lines.append(
            f"| {rk} | " + " | ".join(f"{s['dev']:.3f} / {s['test']:.3f}" for s in row) + " |"
        )
    lat = res["latency_ms"]
    lines += [
        "",
        "## Latency per query (ms, p50 / p95)",
        "",
        f"query embedding {lat['embed']['p50']} / {lat['embed']['p95']}; "
        f"dense search {lat['dense']['p50']} / {lat['dense']['p95']}; "
        f"full-text search {lat['sparse']['p50']} / {lat['sparse']['p95']}",
        "",
    ]
    return "\n".join(lines)


def check_baseline(res: dict[str, Any], baseline: dict[str, Any], max_drop: float) -> list[str]:
    failures = []
    for mode in GATED_MODES:
        for metric in GATED_METRICS:
            now = res["modes"][mode]["overall"][metric]
            then = baseline["modes"][mode]["overall"][metric]
            if now < then - max_drop:
                failures.append(f"{mode} {metric}: {now:.3f} < baseline {then:.3f} - {max_drop}")
    return failures


async def amain(args: argparse.Namespace) -> int:
    settings = get_settings()
    questions = load_questions(args.golden / "questions.jsonl")
    sources = load_sources(args.golden / "sources.json")
    pdfs = fetch_sources(sources, args.cache)

    engine = create_engine(settings)
    sm = create_sessionmaker(engine)
    try:
        async with contextlib.AsyncExitStack() as stack:
            embedder = await open_embedder(settings, stack, wait_s=60)
            version = await embedder.ensure_version()
            fp = fingerprint(settings, [s.sha256 for s in sources], version)

            def ctx_factory() -> IngestContext:
                return IngestContext(
                    engine=engine,
                    sessionmaker=sm,
                    store=InMemoryObjectStore(),
                    embedder=embedder,
                    queue=RecordingQueue(),
                    settings=settings,
                )

            org_id = await prepare_corpus(
                sm, ctx_factory, pdfs, f"eval-golden-{fp}", fresh=args.fresh
            )
            res = await evaluate(
                sm, embedder, org_id, questions=questions, settings=settings, k=args.k
            )
    finally:
        await engine.dispose()

    res["meta"] = {
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
        "questions": len(questions),
        "documents": len(sources),
        "embedding_model": version,
        "fingerprint": fp,
        "k": args.k,
        "candidates": settings.search_candidates,
        "rrf_k": settings.rrf_k,
        "rrf_dense_weight": settings.rrf_dense_weight,
        "rrf_sparse_weight": settings.rrf_sparse_weight,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(res, indent=1) + "\n", encoding="utf-8")
    report = render_markdown(res)
    args.out.with_suffix(".md").write_text(report, encoding="utf-8")
    print(report)

    if args.write_baseline:
        baseline = {"meta": res["meta"], "modes": res["modes"]}
        args.baseline.write_text(json.dumps(baseline, indent=1) + "\n", encoding="utf-8")
        print(f"wrote baseline {args.baseline}")
    elif args.check:
        failures = check_baseline(res, json.loads(args.baseline.read_text()), args.max_drop)
        if failures:
            print("RETRIEVAL REGRESSION:\n  " + "\n  ".join(failures))
            return 1
        print(f"no regression vs {args.baseline} (max drop {args.max_drop})")
    return 0


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="nexus-eval", description=__doc__.split("\n\n")[0])
    ap.add_argument("--golden", type=Path, default=Path("eval/golden"))
    ap.add_argument("--cache", type=Path, default=Path(".cache/golden"))
    ap.add_argument("--out", type=Path, default=Path("eval/results/golden.json"))
    ap.add_argument("--baseline", type=Path, default=Path("eval/baseline.json"))
    ap.add_argument("--check", action="store_true", help="fail if worse than the baseline")
    ap.add_argument("--max-drop", type=float, default=0.03)
    ap.add_argument("--write-baseline", action="store_true")
    ap.add_argument("--fresh", action="store_true", help="re-ingest even if the corpus exists")
    ap.add_argument("--k", type=int, default=10)
    sys.exit(asyncio.run(amain(ap.parse_args(argv))))


if __name__ == "__main__":
    main()
