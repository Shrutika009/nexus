# Architecture Decision Records

Short notes on decisions that are expensive to reverse. Each one states the context, the
decision, the alternatives and the consequences, so a reviewer can see *why* and not just *what*.

| # | Decision | Status |
|---|----------|--------|
| [0001](0001-record-architecture-decisions.md) | Record architecture decisions | Accepted |
| [0002](0002-pgvector-over-chroma.md) | Postgres + pgvector + full-text search instead of Chroma | Accepted |
| [0003](0003-tenant-isolation.md) | Tenant isolation by `org_id` filter + row-level security | Accepted |
| [0004](0004-llm-and-embedding-models.md) | Models are configuration; Ollama serves both | Accepted (defaults provisional) |
| [0005](0005-chunking-strategy.md) | Structure-aware chunking, ~500–800 tokens | Implemented; parameters validated in Phase 2 |
| [0006](0006-ingestion-pipeline.md) | Ingestion: at-least-once jobs over a Postgres source of truth | Accepted |
| [0007](0007-hybrid-retrieval-and-evaluation.md) | Hybrid retrieval (RRF) and how it is evaluated | Accepted |
| [0008](0008-generation-citations-streaming.md) | Grounded generation: citation checking, abstention, SSE | Accepted |
| [0009](0009-auth-and-rbac.md) | JWT auth, three roles, and making row-level security apply | Accepted |
| [0010](0010-web-frontend.md) | Web frontend: one origin, tokens in memory, citations that open the page | Accepted |

New ADR: copy the newest file, bump the number, keep it under a page.
An accepted ADR is never edited to change its decision; write a new one that supersedes it.
