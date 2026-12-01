# 0006. Ingestion pipeline: at-least-once jobs over a Postgres source of truth

- **Status:** Accepted
- **Date:** 2026-12-01

## Context

Uploads must become searchable chunks reliably: no lost documents, no duplicates,
no half-written state, and clear reasons when a file can't be processed. Parsing
and embedding are slow and can fail transiently (embedding service restarting)
or permanently (encrypted or scanned PDFs).

## Decision

**Postgres is the source of truth; the queue is only a trigger.**

1. **Upload** streams the request body to object storage while hashing it
   (SHA-256), then inserts a `pending` document row, then enqueues a job. Dedup is
   per tenant on `(org_id, sha256)`; a concurrent duplicate loses on the unique
   constraint and gets the existing document back.
2. **Worker** (arq on Redis) moves the row `pending → parsing → embedding → ready`.
   The final write replaces all of the document's pages and chunks and marks it
   `ready` in one transaction, so a re-run never duplicates or half-writes.
3. **One worker per document:** a Postgres session advisory lock. It is released
   automatically if the worker dies, unlike a lock key in Redis that needs a TTL.
4. **Retries:** transient errors (storage, embedding service, unknown) retry with
   exponential backoff and ±20% jitter, up to `NEXUS_INGEST_MAX_TRIES`.
   Permanent errors (`InvalidPdf`, `EncryptedPdf`, `NoText`, `TooManyPages`,
   missing object) fail immediately.
5. **Dead-letter queue = documents in `failed` state**, with the reason in
   `error`. It is durable (unlike a Redis list) and queryable per tenant. Operators
   use `nexus-admin dlq list|requeue`; tenants use `POST /v1/documents/{id}/retry`.
6. **Reconciler** (cron, every minute) finds documents that are in flight but have
   no live job (queue outage during upload, Redis data loss, a worker killed past
   the job timeout) and re-enqueues them, or dead-letters them once attempts are
   exhausted. This is what makes "no data loss" hold even when Redis doesn't.

Supporting choices:

| Choice | Why | Alternatives |
|---|---|---|
| **arq** | async-native (same stack as the API), small, built-in retries/deferral, job-id dedup | Celery (sync-first, heavier); Postgres queue such as procrastinate (one less moving part, but Redis is already here for caching) |
| **Raw-body upload** (`Content-Type: application/pdf`) | truly streams: multipart form parsing buffers the whole file before the handler runs | multipart/form-data (browser-friendly; the frontend can still send a raw body with `fetch`) |
| **SeaweedFS** locally | S3 API, Apache-2.0, single container; MinIO stopped publishing community images | MinIO (no longer distributed), LocalStack, RustFS |
| **PyMuPDF** for parsing | C library (MuPDF) rather than pure Python; exposes the font sizes and bold flags heading detection needs; repairs mildly broken files. Measured parse time is in the benchmark report. | pypdfium2 (Apache/BSD, C-based, but no layout blocks), pdfplumber (MIT, pure-Python pdfminer underneath) |

### License note: PyMuPDF is AGPL-3.0

Distributing NEXUS (e.g. a Docker image) with PyMuPDF makes the combined work
subject to AGPL terms. That's compatible with this repository being open source,
but a closed-source or commercial deployment would need a PyMuPDF commercial
license or a parser swap. The parser sits behind one function
(`nexus.ingest.parser.parse_pdf`) so pypdfium2 can replace it; doing so means
re-implementing heading detection from character-level font data.

## Consequences

- Jobs are at-least-once; correctness relies on idempotency and the lock, which
  integration tests cover (concurrent workers, re-runs, lost jobs, queue outage).
- Every in-flight document costs one Postgres connection for its advisory lock;
  pool size must exceed worker concurrency.
- Image-only PDFs fail with a clear reason until OCR lands (Phase 9).
- Throughput and data-loss results: `docs/benchmarks/ingestion.md`.
