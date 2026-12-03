# 0004. Models are configuration; Ollama serves both

- **Status:** Accepted (embedding default measured in Phase 2; LLM default provisional)
- **Date:** 2026-11-30

## Context

Open models improve every few months; the original README hard-coded Llama 2, which is now
well behind. Changing the embedding model also invalidates every stored vector.

## Decision

- The LLM and the embedding model are **settings** (`NEXUS_LLM_MODEL`, `NEXUS_EMBEDDING_MODEL`,
  `NEXUS_EMBEDDING_DIM`), never constants in code.
- Both are served by **Ollama** by default, behind a provider interface (Phase 3) so a hosted API
  or vLLM can be swapped in.
- Running embeddings through Ollama keeps PyTorch out of the API image.
- Every stored chunk records the **embedding model name and version** it was embedded with, so
  the corpus can be re-embedded incrementally after a model change.

Current defaults:

| Role | Default | Why |
|------|---------|-----|
| LLM | `llama3.1:8b` | Runs on a laptop GPU / 16 GB RAM; good instruction following and 128k context. `qwen2.5:7b-instruct` and `mistral-nemo` are drop-in alternatives. |
| Embeddings | `nomic-embed-text` (768-d) | Small, fast, long context (8k). |

## Embedding model: measured in Phase 2

`scripts/compare_embedders.py` embeds the same 382 golden-set chunks with each model, ranks by
cosine similarity, fuses with the same keyword candidates, and tunes RRF on the dev split per
model ([full table](../benchmarks/embedding-models.md)). nDCG@10 on the held-out test split:

| Model | Dim | Dense | Hybrid | CPU time to embed the corpus |
|---|---|---|---|---|
| `nomic-embed-text` | 768 | 0.546 | 0.745 | 11.4 min |
| `mxbai-embed-large` | 1024 | **0.648** | **0.776** | 19.4 min |
| `bge-m3` | 1024 | not measured (run interrupted) | | |

**Decision: keep `nomic-embed-text` as the default for now.** `mxbai-embed-large` is clearly the
better dense retriever (+0.10), but the system serves *hybrid*, where the gain shrinks to +0.031
on 78 questions. That gain comes with 1.7x slower ingestion on CPU (already the bottleneck: ~47
chunks/min, [benchmark](../benchmarks/ingestion.md)), 33% more vector storage, and a slower CI
gate. Revisit when ingestion runs on a GPU, or when a larger question set shows the hybrid gain
is real; switching is configuration (`NEXUS_EMBEDDING_MODEL`, `NEXUS_EMBEDDING_DIM`, empty
prefixes and the query prompt in the table's source), a migration for the vector dimension, a
re-embed, and a re-run of `nexus-eval` to re-tune RRF and `nexus-eval-gen` to recalibrate the
abstention threshold.

Multi-language support is not claimed: nothing multilingual has been measured.
