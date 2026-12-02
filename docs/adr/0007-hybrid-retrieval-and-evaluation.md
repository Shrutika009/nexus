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
normalising them introduces a free parameter per query. Defaults `k=60` and equal weights are
taken from Cormack et al. (2009) and fixed **a priori**, not tuned to make the numbers look
good. Ties break on chunk id, so results are deterministic.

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

Hybrid did **not** dominate, and the README reports it that way:

- On **semantic** questions hybrid is clearly best (recall@10 0.81 vs 0.70 for keyword alone):
  this is the gain the dense retriever was added for.
- On **lexical** questions fusion *hurts* relative to keyword search, because a strong keyword
  hit at rank 1 is dragged down by a weak dense list.
- Overall, reference BM25 scores highest on MRR and nDCG, which tells us the Postgres FTS
  ranking — not the fusion — is the weaker link.

The decision stands because the corpus is keyword-friendly (standards documents, where questions
reuse the documents' own vocabulary) and real user questions skew more semantic. But the
alternative is not dismissed: the numbers are published, and reranking (Phase 9) is the measured
next step rather than more parameter tuning.

## Alternatives considered

- **Weighted score fusion** after normalising both scores: needs per-query normalisation, which
  is unstable when one retriever returns few results. Rejected.
- **Dense only:** simpler, but loses exact identifiers, which standards and contracts are full of.
- **A dedicated BM25 engine** (Elasticsearch, Tantivy): better ranking, another service to run,
  and tenant isolation would then span two systems ([0002](0002-pgvector-over-chroma.md)).
  Kept as a reference implementation in the eval instead, so the gap is known.

## Consequences

- Retrieval is split into candidate generation and fusion, so the eval can refuse the *same*
  candidates under different settings without re-querying.
- `search_candidates`, `rrf_k` and the weights are configuration; changing them changes a
  published number, so the eval must be rerun.
- The eval needs a real embedding model, so it runs in its own CI job against a pinned Ollama
  image rather than in the fast unit-test job.
