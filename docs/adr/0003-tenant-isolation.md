# 0003. Tenant isolation by `org_id` filter + row-level security

- **Status:** Accepted
- **Date:** 2026-11-30

## Context

NEXUS is multi-tenant: several organisations share one deployment. A single unfiltered query
would expose one company's documents to another. This is the most serious failure the system
can have, so it must not depend on every developer remembering a `WHERE` clause.

## Decision

Defence in depth, two independent layers:

1. **Application layer.** Every tenant-owned table (documents, chunks, conversations, audit log)
   has a non-null `org_id`. Repository and retriever functions take `org_id` as a required
   argument; there is no code path that searches without it.
2. **Database layer.** Postgres row-level security on those tables, keyed on a per-transaction
   setting (`nexus.org_id`, set with `SET LOCAL`) that the request's DB session sets after auth.
   Each request switches into a role that is subject to RLS (not the table owner, not superuser).
   Implemented in Phase 4; details in [ADR 0009](0009-auth-and-rbac.md).

Isolation is verified by an automated test suite that tries to read, search and modify across
tenants and must fail (Phase 4 exit criterion).

## Alternatives considered

- **Schema or database per tenant:** strongest isolation, but migrations and connection pools
  multiply with tenant count. Overkill at this stage.
- **Application filter only:** one missed filter leaks data. Rejected.

## Consequences

- Vector search and keyword search inherit RLS for free because both live in Postgres
  ([0002](0002-pgvector-over-chroma.md)).
- HNSW queries with a tenant filter can return fewer than *k* results when one tenant is small
  relative to the index; Phase 2 measures recall per tenant and tunes `hnsw.ef_search` or
  iterative scans accordingly.
