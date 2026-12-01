# NEXUS

[![CI](https://github.com/Shrutika009/nexus/actions/workflows/ci.yml/badge.svg)](https://github.com/Shrutika009/nexus/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12+-blue.svg)](https://www.python.org/downloads/)

A multi-tenant document intelligence platform: upload documents, ask questions, and get answers
grounded in those documents with citations to the exact page. The retrieval pipeline (parsing,
chunking, hybrid search, fusion, citation checking) is implemented directly rather than wrapped
from a framework, and every quality claim is backed by an evaluation you can rerun.

> **Status: Phase 0 (foundations) complete.** The API skeleton, database, migrations, CI and
> local stack are in place. Ingestion and retrieval are next. See the [roadmap](#roadmap).
> Features below marked *planned* do not exist yet.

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
                                               │ (MinIO / S3)      │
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
| Queue / cache | Redis | |
| Dependencies | uv + `uv.lock` | reproducible installs in dev, CI and Docker |
| Quality | ruff, mypy `--strict`, pytest, pre-commit, gitleaks | |
| CI | GitHub Actions | lint, types, unit + integration tests, migrations up/down/up, Docker build |

## Quick start

Requirements: Docker (with Compose v2) and `make`. `make up` starts Postgres, Redis, migrations
and the API; Ollama is opt-in (`make up-llm`) because its image is large and nothing uses it yet.
On Windows, run from WSL or Git Bash with `make` installed, or run the `docker compose` commands
from the [Makefile](Makefile) directly.

```bash
git clone https://github.com/Shrutika009/nexus.git
cd nexus
make up            # creates .env from .env.example, builds, migrates, starts the stack

curl localhost:8000/health   # {"status":"ok","version":"0.1.0"}
curl localhost:8000/ready    # {"status":"ready","checks":{"database":"ok","redis":"ok"}}
open http://localhost:8000/docs

make up-llm        # optional until Phase 3: also starts Ollama (several GB)
make pull-models   # downloads the configured LLM and embedding model into Ollama
```

Ports are bound to `127.0.0.1` only. If one is already in use (a local Postgres on 5432 is
common), change `POSTGRES_HOST_PORT` / `REDIS_HOST_PORT` / `OLLAMA_HOST_PORT` / `API_HOST_PORT`
in `.env` and update the matching `NEXUS_*_URL`.

| Endpoint | Purpose |
|---|---|
| `GET /health` | Liveness: the process is up. Never touches dependencies. |
| `GET /ready` | Readiness: Postgres and Redis respond within `NEXUS_READINESS_TIMEOUT_S`; otherwise 503. |

Every response carries an `X-Request-ID` header (a caller-supplied one is echoed if it's safe),
and every log line is JSON with the same `request_id`.

## Development

Dependencies are locked in [uv.lock](uv.lock); CI and the Docker image install exactly those
versions (`uv sync --locked`). Install [uv](https://docs.astral.sh/uv/), then:

```bash
make install          # uv sync --extra dev → .venv, plus pre-commit hooks
source .venv/bin/activate   # Windows: .venv\Scripts\activate
docker compose up -d postgres redis
make migrate
make dev              # API with hot reload on :8000

make lock             # after editing dependencies in pyproject.toml; commit uv.lock
make check            # ruff + mypy --strict + unit tests (what CI runs)
make test-integration # tests against real Postgres/Redis
make help             # all targets
```

Configuration is documented in [.env.example](.env.example). Required settings
(`NEXUS_DATABASE_URL`, `NEXUS_REDIS_URL`) have no defaults, and secrets are held as `SecretStr`
so they never appear in logs.

## Project structure

```
nexus/
├── src/nexus/
│   ├── main.py           # app factory, lifespan (engine, redis, readiness checks)
│   ├── api/              # routers (health today; documents, chat later)
│   ├── core/             # config, JSON logging, request-ID middleware
│   └── db/               # declarative base, async engine/session
├── migrations/           # Alembic (async); 0001 enables pgvector + pgcrypto
├── tests/                # unit tests; tests/integration needs real services
├── docs/adr/             # architecture decision records
├── .github/workflows/    # CI
├── Dockerfile            # multi-stage, non-root, installs from uv.lock
└── docker-compose.yml    # postgres (pgvector), redis, migrate, api; ollama via `llm` profile
```

## Results

Populated as phases land. Nothing here is estimated; every number comes from a script in this repo.

| Metric | Value | Source |
|---|---|---|
| Retrieval: Recall@10 / MRR / nDCG@10 (dense vs BM25 vs hybrid) | *Phase 2* | `eval/` |
| Generation: faithfulness, citation accuracy | *Phase 3* | `eval/` |
| Ingestion throughput (docs/min) | *Phase 1* | ingest benchmark |
| Query latency p50 / p95, time to first token | *Phase 3 / 6* | load test |

## Roadmap

Each phase ends with something that can be demoed, tested and measured.

| Phase | Scope | Exit criteria | Status |
|---|---|---|---|
| **0. Foundations** | Repo layout, ruff/mypy/pytest, pre-commit, CI, pydantic-settings config, `/health` + `/ready`, JSON logs + request IDs, async SQLAlchemy + Alembic, docker-compose, ADRs | Clean clone → `make up` works, CI green, health endpoints respond | ✅ Done |
| **1. Ingestion** | Streaming upload to MinIO/S3 with SHA-256 dedup; background workers with status `pending → parsing → embedding → ready/failed`; PyMuPDF parsing with page + offset; structure-aware chunking ([ADR 0005](docs/adr/0005-chunking-strategy.md)); batched, versioned embeddings; retries, dead-letter queue, idempotent re-runs | 500 mixed PDFs ingest with no data loss; throughput measured | Next |
| **2. Retrieval + evaluation** | Dense + full-text search, both tenant-filtered; Reciprocal Rank Fusion (configurable k, weights); golden set of 100–200 Q → relevant-chunk pairs; Recall@k, MRR, nDCG; eval in CI | Published table showing hybrid vs dense-only vs sparse-only | Planned |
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

## License

[MIT](LICENSE)
