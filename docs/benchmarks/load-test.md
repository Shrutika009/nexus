# Load test

Generated 2026-12-06 06:28 UTC by `scripts/loadtest.py` (k6 inside the compose network, through nginx). Objectives and how they were chosen: [docs/slo.md](../slo.md).

**Setup.** Everything on one machine: the whole stack in Docker Desktop (8 vCPU laptop, Docker Desktop VM with 3.7 GiB), k6 on the same machine. API: one uvicorn process. Embeddings: `nomic-embed-text` on CPU via Ollama. Corpus: the golden set, 6 NIST publications, 382 chunks, searched by one organization. Each virtual user sends requests back to back with no think time, so *N users* means N requests always in flight.

**Unique** queries never repeat, so both caches miss and every request embeds its query. **Repeated** queries cycle through the 122 golden questions after a warm-up, so most are answered from the retrieval cache.

## Search (`POST /v1/search`, hybrid, k=10)

Objectives: unique queries p95 < 1000 ms up to 4 users; repeated queries p95 < 750 ms up to 16 users; errors < 0.1% at every level. Levels beyond an objective's range are measured to find the limit, not judged.

| Queries | Users | Requests/s | p50 ms | p95 ms | p99 ms | Errors | From cache | Server time p50 ms | Objective |
|---|---|---|---|---|---|---|---|---|---|
| unique | 1 | 3.8 | 214 | 610 | 821 | 0.00% | 0% | 177 | met |
| unique | 2 | 6.4 | 258 | 640 | 916 | 0.00% | 0% | 213 | met |
| unique | 4 | 9.1 | 404 | 715 | 902 | 0.00% | 0% | 371 | met |
| unique | 8 | 8.9 | 796 | 1,402 | 2,003 | 0.00% | 0% | 759 | beyond range |
| unique | 16 | 5.1 | 1,786 | 13,075 | 18,207 | 0.00% | 0% | 1,744 | beyond range |
| repeated | 1 | 24.0 | 28 | 98 | 191 | 0.00% | 100% | 8 | met |
| repeated | 2 | 43.7 | 34 | 89 | 195 | 0.00% | 100% | 10 | met |
| repeated | 4 | 46.4 | 67 | 172 | 391 | 0.00% | 100% | 22 | met |
| repeated | 8 | 58.5 | 124 | 211 | 286 | 0.00% | 100% | 51 | met |
| repeated | 16 | 53.2 | 266 | 505 | 681 | 0.00% | 100% | 185 | met |

### Where the server spends a search (median ms per stage)

| Queries | Users | cache | embed | dense | sparse | load | total |
|---|---|---|---|---|---|---|---|
| unique | 1 | - | 124 | 15 | 27 | 4 | 177 |
| unique | 2 | - | 145 | 19 | 31 | 5 | 213 |
| unique | 4 | - | 310 | 18 | 28 | 5 | 371 |
| unique | 8 | - | 701 | 20 | 27 | 5 | 759 |
| unique | 16 | - | 1,672 | 20 | 29 | 5 | 1,744 |
| repeated | 1 | 2 | - | - | - | 6 | 8 |
| repeated | 2 | 2 | - | - | - | 7 | 10 |
| repeated | 4 | 7 | - | - | - | 14 | 22 |
| repeated | 8 | 28 | - | - | - | 22 | 51 |
| repeated | 16 | 161 | - | - | - | 24 | 185 |

## Answers (`POST /v1/answers/stream`), one user, 1 question(s) in a row

Model `llama3.2:1b` on CPU, golden-set questions, six source chunks per prompt (about 12 KB of text). Evaluating that prompt dominates on a CPU, so these numbers describe this machine, not the product: no answer objective is set from them ([SLOs](../slo.md)). Server-side timings, from the `done` event.

| | median ms | p95 ms | max ms |
|---|---|---|---|
| Time to first token | 208,513 | 208,513 | 208,513 |
| Whole answer | 421,383 | 421,383 | 421,383 |
