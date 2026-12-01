# 0001. Record architecture decisions

- **Status:** Accepted
- **Date:** 2026-11-30

## Context

Several early choices in NEXUS (vector store, tenancy model, chunking) shape everything built on
top of them. Without a written record, the reasoning is lost and the choices get relitigated.

## Decision

Keep lightweight ADRs in `docs/adr/`, one per decision, numbered sequentially, using the
Context / Decision / Alternatives / Consequences format.

## Consequences

- A reviewer can audit trade-offs without reading the code.
- Superseded decisions stay in history; a new ADR links back to the one it replaces.
