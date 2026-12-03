# 0007. Hybrid retrieval (RRF) and how it is evaluated

- **Status:** Accepted
- **Date:** 2026-12-02

## Context

Dense and keyword search fail in different ways. Embeddings match paraphrase but miss exact
identifiers ("SP 800-63B", "GOVERN 1.2"); keyword search does the opposite. "Hybrid is better"
is the standard claim, and it is usually asserted rather than measured, so it needed measuring
here before anything was built on top of it.

Two things had to be decided: how to combine the retrievers, and how to know whether the
combination actually helps.

## Decision

**Fusion: Reciprocal Rank Fusion.** Score = Σ *w* / (*k* + rank), summed over the lists a chunk
appears in. Ranks, not scores: cosine similarity and `ts_rank` are on incomparable scales, and
normalising them introduces a free parameter per query. Ties break on chunk id, so results are
deterministic.

**Fusion parameters: tuned on dev, reported on test.** The textbook setting (`k=60`, equal
weights; Cormack et al., 2009) was the starting point. The eval sweeps `k` ∈ {10, 30, 60, 100}
against five dense:sparse weight ratios on the dev split only, and the configured defaults are
the dev optimum: **`k=10`, dense:sparse 0.25:1**. A low `k` lets a confident rank-1 hit dominate;
the low dense weight lets dense search add chunks keyword search missed without displacing
keyword search's strong hits. The same parameters also come out best on test (0.745 vs 0.681
nDCG@10 for the textbook setting), but that is a check, not how they were chosen.

**Sparse retriever: Postgres full-text search**, not a separate BM25 service. A natural-language
question is turned into an OR of its stemmed lexemes (an AND matches almost nothing) and ranked
by length-normalised `ts_rank`. A true BM25 implementation is kept in the eval as a *reference
point* so the cost of this choice is visible rather than assumed.

**Evaluation.** 122 questions over six pinned NIST publications, each labelled by *evidence
quote* rather than chunk id, so the labels survive a change to chunking parameters — which is
exactly what the eval is used to tune. Metrics: Recall@5/@10, MRR@10, nDCG@10, reported overall
and per question style (lexical / semantic / mixed).

Three guards against fooling ourselves:

- **Dev/test split** by hash of the question id (~40/60). Fusion parameters are swept on dev
  only; test is the held-out number.
- **Paired bootstrap** (10,000 resamples) on nDCG@10 for hybrid against each single retriever,
  so a difference is reported with a confidence interval rather than as a bare delta.
- **A corpus fingerprint** over the source hashes, parser, chunker, chunk settings and embedding
  model. Any change forces a re-ingest, so a number can never be stale.

CI runs the eval against a pinned Ollama image and fails the build if a gated metric drops more
than 0.03 below `eval/baseline.json`.

## What the measurement actually showed

Full report: [docs/benchmarks/retrieval.md](../benchmarks/retrieval.md). Held-out test split,
78 questions:

| Mode | Recall@10 | MRR@10 | nDCG@10 |
|---|---|---|---|
| dense (pgvector, `nomic-embed-text`) | 0.716 | 0.515 | 0.546 |
| sparse (Postgres FTS) | 0.861 | 0.712 | 0.723 |
| bm25 (reference, not served) | 0.869 | 0.733 | 0.745 |
| **hybrid (configured)** | **0.886** | **0.733** | **0.745** |

- Hybrid beats **dense** by +0.199 nDCG@10, 95% CI [+0.100, +0.297]: a real difference.
- Hybrid beats **keyword** by +0.022, CI [−0.005, +0.051], winning 17 questions and losing 9
  (52 ties). Better on every metric, but 78 questions cannot rule out that the gain is noise.
  The exit criterion "hybrid beats either method alone" is met on the point estimates and
  only proven against dense.
- The gain is where it was expected: on **semantic** questions hybrid scores 0.585 nDCG@10 vs
  0.554 for keyword, while on **lexical** questions it now matches keyword (0.857 vs 0.851)
  instead of losing to it as the textbook parameters did (0.659).
- **Postgres FTS vs BM25** (ADR 0002's open question): BM25 is +0.022 nDCG@10 better as a
  keyword retriever, and hybrid over BM25 would score 0.763 vs 0.745. That is the size of the
  prize for a BM25 index inside Postgres; it does not justify a second search service.
- **Embedding model** ([comparison](../benchmarks/embedding-models.md)): `mxbai-embed-large`
  is a better dense retriever than `nomic-embed-text` (0.648 vs 0.546 test nDCG@10) and lifts
  hybrid to 0.776, at 1.7x the CPU embedding time and 1024 dimensions. The default stays
  `nomic-embed-text` for now ([0004](0004-llm-and-embedding-models.md)); switching is a
  configuration change plus a re-embed and a re-tune.

Limits on these numbers: one annotator wrote the questions while reading the passages, which
favours keyword search; 122 questions detect large differences, not small ones; one domain
(standards documents full of identifiers like `GV.RM-02`).

## Alternatives considered

- **Weighted score fusion** after normalising both scores: needs per-query normalisation, which
  is unstable when one retriever returns few results. Rejected.
- **Dense only:** simpler, but loses exact identifiers, which standards and contracts are full of.
- **A dedicated BM25 engine** (Elasticsearch, Tantivy): better ranking, another service to run,
  and tenant isolation would then span two systems ([0002](0002-pgvector-over-chroma.md)).
  Kept as a reference implementation in the eval instead, so the gap is known.

## Consequences

- Retrieval is split into candidate generation and fusion, so the eval can reuse the *same*
  candidates under different settings without re-querying.
- `search_candidates`, `rrf_k` and the weights are configuration; changing them changes a
  published number, so the eval must be rerun. The report flags when the dev optimum no
  longer matches the configured values (for example after a model or chunking change).
- The eval needs a real embedding model, so it runs in its own CI job against a pinned Ollama
  image rather than in the fast unit-test job.
