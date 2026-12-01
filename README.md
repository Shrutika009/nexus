# NEXUS

[![CI](https://github.com/Shrutika009/nexus/actions/workflows/ci.yml/badge.svg)](https://github.com/Shrutika009/nexus/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12+-blue.svg)](https://www.python.org/downloads/)

A multi-tenant document intelligence platform: upload documents, ask questions, and get answers
grounded in those documents with citations to the exact page. The retrieval pipeline (parsing,
chunking, hybrid search, fusion, citation checking) is implemented directly rather than wrapped
from a framework, and every quality claim is backed by an evaluation you can rerun.

> **Status: Phase 1 (ingestion) complete.** PDFs can be uploaded, parsed, chunked and embedded
> reliably, with dedup, retries, a dead-letter state and a measured 500-document benchmark.
> Search and question answering are next (Phases 2–3). See the [roadmap](#roadmap).

## Design goals

- **Measured, not claimed.** Retrieval is scored on a golden set (Recall@k, MRR, nDCG) and
  answers on faithfulness and citation accuracy. Results live in this README and regressions fail CI.
- **Tenant isolation by construction.** Every query, including every vector and keyword search,
  is filtered by `org_id` and backed by Postgres row-level security. Cross-tenant tests must fail.
- **Grounded answers.** Every citation must point to a chunk that was actually retrieved;
  low-confidence retrieval yields "I don't know" instead of a guess.
- **Open and local-first.** Open-weight models via Ollama, open-source infrastructure, no
  external API required. Models are configuration, not code.

## Architecture

```
                 ┌──────────────────────┐
                 │  React UI / API users │
                 └──────────┬───────────┘
                            │ REST + SSE (streaming)
                 ┌──────────▼───────────┐        ┌──────────────┐
                 │     FastAPI (API)     │──jobs─▶│ Redis queue  │
                 └───┬──────────────┬───┘        └──────┬───────┘
                     │              │                   │
         ┌───────────▼───┐   ┌──────▼──────┐    ┌───────▼────────┐
         │  PostgreSQL 16 │   │   Ollama    │◀───│ Ingest workers │
         │ metadata + RLS │   │ LLM + embed │    │ parse→chunk→   │
         │ pgvector (HNSW)│   └─────────────┘    │ embed          │
         │ full-text (GIN)│◀───────────────────── └───────┬────────┘
         └────────────────┘                              │
                                               ┌─────────▼────────┐
                                               │ Object storage    │
                                               │ (S3 / SeaweedFS)  │
                                               └──────────────────┘
```

One Postgres instance holds relational data, vectors (pgvector) and the keyword index (full-text
search), so a single transaction and a single row-level-security policy cover all three.
Why not Chroma: [ADR 0002](docs/adr/0002-pgvector-over-chroma.md).

## Tech stack

| Concern | Choice | Notes |
|---|---|---|
| API | FastAPI, Python 3.12 | async, Pydantic v2 |
| Config | pydantic-settings | 12-factor; all settings via `NEXUS_*` env vars |
| Database | PostgreSQL 16, SQLAlchemy 2.0 (async), Alembic | |
| Dense search | pgvector (HNSW) | [ADR 0002](docs/adr/0002-pgvector-over-chroma.md) |
| Sparse search | Postgres full-text search | BM25-like; measured against true BM25 in Phase 2 |
| LLM | Ollama, default `llama3.1:8b` | any Ollama tag via `NEXUS_LLM_MODEL` ([ADR 0004](docs/adr/0004-llm-and-embedding-models.md)) |
| Embeddings | Ollama, default `nomic-embed-text` | default chosen for local speed; Phase 2 picks the winner by eval |
| Queue / cache | Redis, arq | at-least-once jobs; Postgres is the source of truth ([ADR 0006](docs/adr/0006-ingestion-pipeline.md)) |
| Object storage | S3 API (SeaweedFS locally) | streamed multipart uploads |
| PDF parsing | PyMuPDF | AGPL-3.0, see [ADR 0006](docs/adr/0006-ingestion-pipeline.md#license-note-pymupdf-is-agpl-30) |
| Dependencies | uv + `uv.lock` | reproducible installs in dev, CI and Docker |
| Quality | ruff, mypy `--strict`, pytest, pre-commit, gitleaks | |
| CI | GitHub Actions | lint, types, unit + integration tests, migrations up/down/up, Docker build |

## Quick start

Requirements: Docker (with Compose v2) and `make`. The first `make up` downloads the Ollama
image (~3.4 GB) and the embedding model (~270 MB). On Windows, run from WSL or Git Bash with
`make` installed, or run the `docker compose` commands from the [Makefile](Makefile) directly.

```bash
git clone https://github.com/Shrutika009/nexus.git
cd nexus
make up            # creates .env, builds, migrates, starts API + worker + dependencies

curl localhost:8000/ready    # {"status":"ready","checks":{"database":"ok","redis":"ok","storage":"ok"}}

ORG=$(make -s org name="Acme")          # organizations are created by an operator for now
curl -X POST "localhost:8000/v1/documents?filename=contract.pdf" \
  -H "X-Org-ID: $ORG" -H "Content-Type: application/pdf" --data-binary @contract.pdf
# 202 {"id": "...", "status": "pending", ...}   (200 + the existing document if it's a duplicate)

curl localhost:8000/v1/documents/<id> -H "X-Org-ID: $ORG"          # status, pages, chunks, error
curl localhost:8000/v1/documents/<id>/chunks -H "X-Org-ID: $ORG"   # text, pages, offsets, headings
```

Interactive API docs: http://localhost:8000/docs. The LLM itself is only needed from Phase 3:
`make pull-models`.

> **Auth is not implemented yet (Phase 4).** Until then the tenant comes from the `X-Org-ID`
> header, accepted only when `NEXUS_ENV` is `local` or `test`; every other environment
> refuses tenant endpoints with 401.

Ports are bound to `127.0.0.1` only. If one is already in use (a local Postgres on 5432 is
common), change the `*_HOST_PORT` values in `.env` and update the matching `NEXUS_*_URL`.

| Endpoint | Purpose |
|---|---|
| `GET /health` | Liveness: the process is up. Never touches dependencies. |
| `GET /ready` | Readiness: Postgres, Redis and object storage respond; otherwise 503. |
| `POST /v1/documents?filename=` | Upload a PDF (raw body, streamed). 202 queued, 200 duplicate, 413 too large, 415 not a PDF, 503 storage down. |
| `GET /v1/documents` | List the org's documents (`?status=`, `limit`, `offset`). |
| `GET /v1/documents/{id}` | Status (`pending → parsing → embedding → ready/failed`), counts, error. |
| `GET /v1/documents/{id}/chunks` | Chunks with page range, character offsets and heading path. |
| `POST /v1/documents/{id}/retry` | Re-queue a failed (dead-lettered) document. |

## Ingestion pipeline

```
upload ─stream+SHA-256─▶ S3 ─▶ documents row (pending) ─▶ arq job
                                                            │
  worker: lock doc ─▶ download ─▶ parse (PyMuPDF) ─▶ chunk ─▶ embed (Ollama, batched)
          ─▶ one transaction: replace pages + chunks, mark ready
```

- **Parsing** keeps page numbers and character offsets, detects headings from font size and
  weight, strips running headers/footers and page numbers, de-hyphenates line breaks, and
  normalizes Unicode. Scanned, encrypted and corrupt PDFs fail with a clear reason.
- **Chunking** packs whole sentences up to ~550–700 tokens, prefers paragraph and section
  boundaries, overlaps neighbours within a section, and records the heading path. Each chunk is
  an exact `[char_start, char_end)` span of the document text, which the tests assert
  ([ADR 0005](docs/adr/0005-chunking-strategy.md)).
- **Embeddings** are batched and stamped with the model *and digest*
  (`nomic-embed-text@0a109f422b47`), so a model change can re-embed only stale chunks.
- **Reliability:** dedup per tenant on SHA-256; a Postgres advisory lock so one worker handles a
  document; idempotent re-runs; exponential backoff with jitter for transient errors; a
  dead-letter state (`failed` + reason) with `nexus-admin dlq list|requeue`; and a reconciler
  that re-enqueues documents whose job was lost ([ADR 0006](docs/adr/0006-ingestion-pipeline.md)).
- **Correlation:** the upload's request ID is carried into the worker, so one `request_id`
  finds every log line for a document.

Every response carries an `X-Request-ID` header (a caller-supplied one is echoed if it's safe),
and every log line is JSON with the same `request_id`.

## Development

Dependencies are locked in [uv.lock](uv.lock); CI and the Docker image install exactly those
versions (`uv sync --locked`). Install [uv](https://docs.astral.sh/uv/), then:

```bash
make install          # uv sync --extra dev → .venv, plus pre-commit hooks
source .venv/bin/activate   # Windows: .venv\Scripts\activate
docker compose up -d postgres redis storage ollama ollama-pull
make migrate
make dev              # API with hot reload on :8000

make lock             # after editing dependencies in pyproject.toml; commit uv.lock
make check            # ruff + mypy --strict + unit tests (what CI runs)
make test-integration # tests against real Postgres, Redis and S3 storage (`make up` first)
make bench            # 500-PDF ingestion benchmark + data-loss check
make help             # all targets
```

Configuration is documented in [.env.example](.env.example). Required settings
(`NEXUS_DATABASE_URL`, `NEXUS_REDIS_URL`) have no defaults, and secrets are held as `SecretStr`
so they never appear in logs.

## Project structure

```
nexus/
├── src/nexus/
│   ├── main.py           # app factory, lifespan (engine, redis, storage, readiness)
│   ├── worker.py         # nexus-worker: arq ingestion job + reconciler cron
│   ├── cli.py            # nexus-admin: org create, dlq list/requeue
│   ├── storage.py        # streaming S3 object store
│   ├── api/              # health, documents, dependencies (tenant resolution)
│   ├── ingest/           # parser, chunker, tokens, embedder, queue, pipeline
│   ├── core/             # config, JSON logging, request-ID middleware
│   ├── db/               # models (orgs, documents, pages, chunks), engine/session
│   └── devtools/         # PDF generator for tests and the benchmark corpus
├── migrations/           # Alembic (async): 0001 extensions, 0002 ingestion tables
├── scripts/              # make_corpus.py, bench_ingest.py
├── tests/                # unit tests; tests/integration needs real services
├── docs/adr/             # architecture decision records
├── docs/benchmarks/      # measured results
├── .github/workflows/    # CI
├── Dockerfile            # multi-stage, non-root, installs from uv.lock
└── docker-compose.yml    # postgres, redis, storage, ollama, migrate, api, worker
```

## Results

Populated as phases land. Nothing here is estimated; every number comes from a script in this repo.

| Metric | Value | Source |
|---|---|---|
| Retrieval: Recall@10 / MRR / nDCG@10 (dense vs BM25 vs hybrid) | *Phase 2* | `eval/` |
| Generation: faithfulness, citation accuracy | *Phase 3* | `eval/` |
| Ingestion: 500 mixed PDFs, data-loss/integrity problems (incl. worker killed mid-document) | **0** | [benchmark](docs/benchmarks/ingestion.md) |
| Ingestion pipeline throughput, excluding the model | **286 docs/min** (3,019 pages/min) | [benchmark](docs/benchmarks/ingestion.md) |
| Ingestion with `nomic-embed-text` on CPU (4 vCPU laptop VM, no GPU) | **~47 chunks/min** (~3.4 docs/min); embedding is ~99% of the time | [benchmark](docs/benchmarks/ingestion.md) |
| Query latency p50 / p95, time to first token | *Phase 3 / 6* | load test |

## Roadmap

Each phase ends with something that can be demoed, tested and measured.

| Phase | Scope | Exit criteria | Status |
|---|---|---|---|
| **0. Foundations** | Repo layout, ruff/mypy/pytest, pre-commit, CI, pydantic-settings config, `/health` + `/ready`, JSON logs + request IDs, async SQLAlchemy + Alembic, docker-compose, ADRs | Clean clone → `make up` works, CI green, health endpoints respond | ✅ Done |
| **1. Ingestion** | Streaming upload to S3 with SHA-256 dedup; background workers with status `pending → parsing → embedding → ready/failed`; PyMuPDF parsing with page + offset; structure-aware chunking ([ADR 0005](docs/adr/0005-chunking-strategy.md)); batched, versioned embeddings; retries, dead-letter queue, idempotent re-runs | 500 mixed PDFs ingest with no data loss; throughput measured | ✅ Done ([results](docs/benchmarks/ingestion.md)) |
| **2. Retrieval + evaluation** | Dense + full-text search, both tenant-filtered; Reciprocal Rank Fusion (configurable k, weights); golden set of 100–200 Q → relevant-chunk pairs; Recall@k, MRR, nDCG; eval in CI | Published table showing hybrid vs dense-only vs sparse-only | Next |
| **3. Generation + citations** | Provider interface; numbered-citation prompt with post-generation citation check; "I don't know" on low confidence; SSE streaming with cancellation/timeouts; faithfulness eval; documents treated as untrusted (prompt-injection defence) | Measured faithfulness; TTFT < 1.5 s locally; zero fabricated citations on eval set | Planned |
| **4. Multi-tenancy + auth** | JWT + refresh (or OIDC/Keycloak); org → user → role (admin/member/viewer) in one dependency layer; Postgres RLS + `org_id` on every search ([ADR 0003](docs/adr/0003-tenant-isolation.md)); append-only audit log | Cross-tenant test suite passes; permission matrix documented | Planned |
| **5. Frontend** | React + TS + Vite + TanStack Query; upload with live status, library, streaming chat; citations open the PDF at the cited page; admin screens | Demo GIF | Planned |
| **6. Observability + performance** | OpenTelemetry traces (API → retrieval → LLM); Prometheus + Grafana (per-stage p50/p95, queue depth, tokens/s); Redis caching; k6/Locust load tests → SLOs | Dashboard screenshot + load-test report in `docs/` | Planned |
| **7. Security hardening** | Per-user/org rate limits; upload type/size checks + malware scan; pip-audit, Trivy, SBOM; read-only FS, strict CORS, security headers; OWASP API Top 10 checklist | Scans clean in CI | Planned |
| **8. Deployment + ops** | Helm/Kustomize; probes, HPA, PDBs; build → scan → push → staging → smoke → promote; tested backup/restore; runbook | Staging deploy + restore drill documented | Planned |
| **9. Advanced** | Cross-encoder reranking, conversation memory + query rewriting, OCR + tables, multi-document chat, agent workflows. Each one measured with the Phase 2/3 evals before merging. | Eval delta per feature | Later |

## Design decisions

See [docs/adr/](docs/adr/README.md):

- [0002](docs/adr/0002-pgvector-over-chroma.md): Postgres + pgvector + full-text instead of Chroma
- [0003](docs/adr/0003-tenant-isolation.md): tenant isolation with `org_id` filters + row-level security
- [0004](docs/adr/0004-llm-and-embedding-models.md): models as configuration
- [0005](docs/adr/0005-chunking-strategy.md): chunking strategy (to be validated by eval)
- [0006](docs/adr/0006-ingestion-pipeline.md): ingestion pipeline, retries, dead letters, reconciler

## License

[MIT](LICENSE)
