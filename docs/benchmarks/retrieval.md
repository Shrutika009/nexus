# Retrieval evaluation: golden set

Copied from `eval/results/golden.md` as produced by `nexus-eval` (reproduce with `make eval`).
Method and interpretation: [ADR 0007](../adr/0007-hybrid-retrieval-and-evaluation.md). Latency
was measured on a 4-vCPU laptop VM while another model was downloading, so treat it as an upper
bound; there is no load test yet (Phase 6).

- 122 questions over 6 NIST publications (382 chunks, 1.38 relevant chunks per question on average); questions by style: lexical 39, mixed 28, semantic 55
- Split by question id: 44 dev / 78 test. Fusion parameters are tuned on dev only; **test is the held-out estimate**.
- Embedding model `nomic-embed-text@0a109f422b47`; 50 candidates per retriever. Configured RRF k=10, dense:sparse 0.25:1; best on dev this run: k=10, 0.25:1 (the same).
- Corpus fingerprint `75623ee500cc`; generated 2026-12-02 17:41 UTC

## Test split (held out)

| Mode | recall@5 | recall@10 | mrr@10 | ndcg@10 |
|---|---|---|---|---|
| dense | 0.554 | 0.716 | 0.515 | 0.546 |
| sparse (Postgres FTS) | 0.776 | 0.861 | 0.712 | 0.723 |
| bm25 (reference) | 0.816 | 0.869 | 0.733 | 0.745 |
| **hybrid (configured RRF)** | 0.802 | 0.886 | 0.733 | 0.745 |
| hybrid over bm25 (reference) | 0.832 | 0.875 | 0.759 | 0.763 |
| hybrid (RRF re-tuned on dev) | 0.802 | 0.886 | 0.733 | 0.745 |

## All questions

| Mode | recall@5 | recall@10 | mrr@10 | ndcg@10 |
|---|---|---|---|---|
| dense | 0.585 | 0.709 | 0.532 | 0.557 |
| sparse (Postgres FTS) | 0.768 | 0.843 | 0.718 | 0.730 |
| bm25 (reference) | 0.813 | 0.867 | 0.734 | 0.751 |
| **hybrid (configured RRF)** | 0.785 | 0.891 | 0.735 | 0.755 |
| hybrid over bm25 (reference) | 0.831 | 0.871 | 0.755 | 0.765 |
| hybrid (RRF re-tuned on dev) | 0.785 | 0.891 | 0.735 | 0.755 |

## nDCG@10 by question style (all questions)

| Mode | lexical | mixed | semantic |
|---|---|---|---|
| dense | 0.497 | 0.745 | 0.505 |
| sparse (Postgres FTS) | 0.851 | 0.905 | 0.554 |
| bm25 (reference) | 0.875 | 0.961 | 0.556 |
| **hybrid (configured RRF)** | 0.857 | 0.947 | 0.585 |
| hybrid over bm25 (reference) | 0.871 | 0.984 | 0.579 |
| hybrid (RRF re-tuned on dev) | 0.857 | 0.947 | 0.585 |

## Is hybrid better? (paired bootstrap on nDCG@10, 10,000 resamples)

| Comparison | Δ | 95% CI | wins / ties / losses |
|---|---|---|---|
| test: hybrid vs dense | +0.199 (significant) | [+0.100, +0.297] | 41 / 19 / 18 |
| test: hybrid vs sparse | +0.022 | [-0.005, +0.051] | 17 / 52 / 9 |
| test: hybrid vs bm25 (reference) | +0.001 | [-0.038, +0.041] | 15 / 49 / 14 |

## RRF sensitivity (nDCG@10, dev / test)

| rrf_k | dense:sparse 1:1 | dense:sparse 1:0.5 | dense:sparse 0.5:1 | dense:sparse 1:0.25 | dense:sparse 0.25:1 |
|---|---|---|---|---|---|
| 10 | 0.730 / 0.714 | 0.642 / 0.648 | 0.754 / 0.746 | 0.598 / 0.586 | 0.771 / 0.745 |
| 30 | 0.677 / 0.686 | 0.637 / 0.656 | 0.715 / 0.711 | 0.608 / 0.602 | 0.752 / 0.741 |
| 60 | 0.664 / 0.681 | 0.633 / 0.662 | 0.693 / 0.692 | 0.610 / 0.606 | 0.731 / 0.742 |
| 100 | 0.664 / 0.679 | 0.632 / 0.658 | 0.688 / 0.691 | 0.607 / 0.611 | 0.722 / 0.725 |

## Latency per query (ms, p50 / p95)

query embedding 188.1 / 1303.6; dense search 38.8 / 116.2; full-text search 63.3 / 148.3
