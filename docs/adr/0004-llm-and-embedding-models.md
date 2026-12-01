# 0004. Models are configuration; Ollama serves both

- **Status:** Accepted (default model choices are provisional)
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

## Open question for Phase 2

The defaults are chosen for "runs locally", not measured quality. The Phase 2 eval harness will
compare at least `nomic-embed-text`, `bge-m3` (multilingual) and `mxbai-embed-large` on the golden
set. Whichever wins becomes the default, and this ADR is updated with the numbers.
Multi-language support is not claimed until it has been measured.
