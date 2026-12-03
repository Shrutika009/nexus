# Embedding model comparison (golden set)

Generated 2026-12-01 by `scripts/compare_embedders.py`. 382 chunks, 44 dev / 78 test questions;
nDCG@10. Each model embeds the same chunk inputs (title + section path + text) with its documented
retrieval prompts and is ranked by cosine similarity in memory, so models of any dimension
compare without a schema change. Hybrid = RRF of the model's dense ranking with the same Postgres
full-text candidates production uses, parameters chosen on dev per model. Embedding time is for
all chunks on CPU (Ollama 0.40.19 in Docker, 4 vCPUs, no GPU).

Keyword-only (Postgres FTS) for reference: test 0.723.

| Model | Dim | Dense dev | Dense test | Hybrid dev | Hybrid test | RRF k, dense:sparse | Embed time |
|---|---|---|---|---|---|---|---|
| `nomic-embed-text@0a109f422b47` | 768 | 0.577 | 0.546 | 0.771 | 0.745 | 10, 0.25:1 | 11.4 min |
| `mxbai-embed-large@468836162de7` | 1024 | 0.612 | 0.648 | 0.793 | 0.776 | 10, 0.5:1 | 19.4 min |

`bge-m3` was part of the planned comparison but the run was interrupted before it finished, so
it is not reported. Rerun with
`python scripts/compare_embedders.py --models nomic-embed-text mxbai-embed-large bge-m3`.

Decision and trade-offs: [ADR 0004](../adr/0004-llm-and-embedding-models.md).
