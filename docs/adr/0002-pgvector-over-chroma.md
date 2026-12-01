# 0002. Postgres + pgvector + full-text search instead of Chroma

- **Status:** Accepted
- **Date:** 2026-11-30

## Context

NEXUS needs three kinds of storage: relational metadata (orgs, users, documents, audit log),
dense vectors for semantic search, and a keyword index for BM25-style search. Every search must
be filtered by `org_id` (see [0003](0003-tenant-isolation.md)).

The original design used Chroma for vectors and Postgres for everything else.

## Decision

Use a single PostgreSQL 16 instance with:

- **pgvector** (`vector` column + HNSW index) for dense retrieval;
- **built-in full-text search** (`tsvector` + GIN index, ranked with `ts_rank_cd`) for sparse retrieval.

The extension is enabled by migration `0001`.

## Alternatives considered

| Option | Why not (for now) |
|--------|-------------------|
| Chroma + Postgres | Two stores to keep consistent on every insert/delete. Tenant filtering is a metadata filter in Chroma but row-level security in Postgres, so isolation is enforced in two different ways. One more service to back up, monitor and secure. |
| Qdrant / Weaviate | Strong at very large scale, same two-store consistency cost. Worth revisiting if the corpus outgrows one Postgres instance. |
| Elasticsearch / OpenSearch for BM25 | True BM25 and better analyzers, but a heavy service to run for a project at this size. |

## Consequences

- **+** One transaction covers a chunk's text, vector and metadata: no orphaned vectors.
- **+** Row-level security applies to vector and keyword search alike.
- **+** One backup/restore procedure.
- **−** Postgres full-text ranking is not exact BM25. Phase 2 measures whether this matters; if it
  does, add a BM25 implementation (e.g. `pg_search`/ParadeDB) behind the same retriever interface.
- **−** Vector search shares CPU and memory with the transactional workload. Revisit if p95
  retrieval latency or index size becomes a problem; the retriever interface keeps the swap local.
