# 0005. Structure-aware chunking, ~500–800 tokens

- **Status:** Proposed (to be validated by the Phase 2 eval)
- **Date:** 2026-11-30

## Context

Chunk size trades recall against precision: small chunks match narrowly but lose context; large
chunks dilute the embedding and waste LLM context. Naive fixed-size splitting cuts through
headings, tables and sentences.

## Decision (proposed)

1. Parse into structural blocks (headings, paragraphs, list items, tables) with PyMuPDF /
   `unstructured`, keeping page number and character offsets.
2. Greedily pack consecutive blocks under the same heading into chunks of **~500–800 tokens**,
   never splitting a sentence; overflow blocks are split on sentence boundaries.
3. **~10–15 % overlap** between adjacent chunks in the same section.
4. Prefix each chunk's *embedding input* (not its stored text) with the document title and
   heading path, so short chunks keep their context.
5. Every chunk stores `org_id`, `doc_id`, `page_start`, `page_end`, `char_start`, `char_end`,
   `heading_path`, `embedding_model`.

## Validation plan

Phase 2 sweeps chunk size (300 / 500 / 800 / 1200 tokens) and overlap (0 / 10 / 20 %) on the
golden set and reports Recall@10 and nDCG@10. The winning setting replaces the proposal above,
and this ADR moves to *Accepted* with the table attached.
