# NEXUS

[![CI](https://github.com/Shrutika009/nexus/actions/workflows/ci.yml/badge.svg)](https://github.com/Shrutika009/nexus/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12+-blue.svg)](https://www.python.org/downloads/)

A multi-tenant document intelligence platform: upload documents, ask questions, and get answers
grounded in those documents with citations to the exact page. The retrieval pipeline (parsing,
chunking, hybrid search, fusion, citation checking) is implemented directly rather than wrapped
from a framework, and every quality claim is backed by an evaluation you can rerun.

> **Status: Phases 0–5 complete**, with one exit criterion open: Phase 3's answer-quality
> numbers are [not yet measured](#not-yet-measured). Documents can be uploaded, parsed, chunked and embedded;
> searched with tenant-scoped hybrid retrieval scored on a golden set; and answered with
> verified citations over SSE, in a web UI where each citation opens the PDF at the cited page.
> Auth is JWT with refresh-token rotation, three roles, Postgres row-level security and an
> append-only audit log. Observability is next (Phase 6). See the [roadmap](#roadmap).

![Demo: sign in, upload a PDF, watch it ingest, ask a question, open the cited page with the passage highlighted, check the audit log](docs/demo.gif)

<sub>Recorded by the end-to-end test against the real stack on a CPU-only laptop with
`llama3.2:1b` (the configured default is `llama3.1:8b`), which is why the first token takes
~27 s. These are screenshots of one run, not a performance measurement.</sub>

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
                            │ REST + SSE, bearer token (JWT)
                 ┌──────────▼───────────┐
                 │ nginx: web app + /v1  │  one origin, security headers
                 └──────────┬───────────┘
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
| Sparse search | Postgres full-text search | measured against a true BM25 reference ([ADR 0007](docs/adr/0007-hybrid-retrieval-and-evaluation.md)) |
| LLM | Ollama, default `llama3.1:8b` | any Ollama tag via `NEXUS_LLM_MODEL` ([ADR 0004](docs/adr/0004-llm-and-embedding-models.md)) |
| Streaming | Server-Sent Events | one-way stream; no protocol upgrade ([ADR 0008](docs/adr/0008-generation-citations-streaming.md)) |
| Auth | PyJWT (HS256) + Argon2id | short access tokens, rotating refresh tokens ([ADR 0009](docs/adr/0009-auth-and-rbac.md)) |
| Web UI | React 19, TypeScript, Vite, TanStack Query, pdf.js | served by nginx on the same origin as the API ([ADR 0010](docs/adr/0010-web-frontend.md)) |
| Isolation | `org_id` filters + Postgres RLS | `SET LOCAL ROLE` so policies apply to the owner too ([ADR 0003](docs/adr/0003-tenant-isolation.md)) |
| Embeddings | Ollama, default `nomic-embed-text` | chosen for local speed; versioned by digest so a change re-embeds only stale chunks |
| Queue / cache | Redis, arq | at-least-once jobs; Postgres is the source of truth ([ADR 0006](docs/adr/0006-ingestion-pipeline.md)) |
| Object storage | S3 API (SeaweedFS locally) | streamed multipart uploads |
| PDF parsing | PyMuPDF | AGPL-3.0, see [ADR 0006](docs/adr/0006-ingestion-pipeline.md#license-note-pymupdf-is-agpl-30) |
| Dependencies | uv + `uv.lock` | reproducible installs in dev, CI and Docker |
| Quality | ruff, mypy `--strict`, pytest, pre-commit, gitleaks | |
| CI | GitHub Actions | lint, types, unit + integration tests, migrations up/down/up, retrieval eval gate, web UI checks, Docker builds |

## Quick start

Requirements: Docker (with Compose v2) and `make`. The first `make up` downloads the Ollama
image (~3.4 GB) and the embedding model (~270 MB). On Windows, run from WSL or Git Bash with
`make` installed, or run the `docker compose` commands from the [Makefile](Makefile) directly.

```bash
git clone https://github.com/Shrutika009/nexus.git
cd nexus
make up            # creates .env, builds, migrates, starts web UI + API + worker + dependencies

curl localhost:8000/ready    # {"status":"ready","checks":{"database":"ok","redis":"ok","storage":"ok"}}

# An organization and its first admin: an operator action, never an HTTP one.
make org name="Acme" admin=ada@acme.example   # prints the org id; password goes to stderr

# Then open http://localhost:8080 and sign in. Everything below is the same, over the API.

TOKEN=$(curl -s localhost:8000/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"ada@acme.example","password":"<the generated password>"}' | jq -r .access_token)
AUTH="Authorization: Bearer $TOKEN"

curl -X POST "localhost:8000/v1/documents?filename=contract.pdf" \
  -H "$AUTH" -H "Content-Type: application/pdf" --data-binary @contract.pdf
# 202 {"id": "...", "status": "pending", ...}   (200 + the existing document if it's a duplicate)

curl localhost:8000/v1/documents/<id> -H "$AUTH"          # status, pages, chunks, error
curl -X POST localhost:8000/v1/search -H "$AUTH" \
  -H 'Content-Type: application/json' -d '{"query":"notice period for termination"}'

# Ask a question. Needs the LLM: `make pull-models` first.
curl -X POST localhost:8000/v1/answers -H "$AUTH" \
  -H 'Content-Type: application/json' -d '{"question":"What is the notice period?"}'

# The same answer, streamed as Server-Sent Events.
curl -N -X POST localhost:8000/v1/answers/stream -H "$AUTH" \
  -H 'Content-Type: application/json' -d '{"question":"What is the notice period?"}'
```

Web UI: http://localhost:8080 (see [frontend/README.md](frontend/README.md)). Interactive API
docs: http://localhost:8000/docs.

> **The `X-Org-ID` header still exists** as a local-development shortcut — it names a tenant with
> no user and no role. It is off by default (`NEXUS_DEV_ORG_HEADER=true` to enable) and impossible
> outside `local`/`test`.

Ports are bound to `127.0.0.1` only. If one is already in use (a local Postgres on 5432 is
common), change the `*_HOST_PORT` values in `.env` and update the matching `NEXUS_*_URL`.

Roles per endpoint are in [docs/permissions.md](docs/permissions.md).

| Endpoint | Role | Purpose |
|---|---|---|
| `GET /health` | — | Liveness: the process is up. Never touches dependencies. |
| `GET /ready` | — | Readiness: Postgres, Redis and object storage respond; otherwise 503. |
| `POST /v1/auth/login` | — | Email + password → access token (15 min) + refresh token. |
| `POST /v1/auth/refresh` | — | Rotate the refresh token. Reusing one ends the session. |
| `POST /v1/auth/logout` | — | Revoke the session's refresh tokens. Always 204. |
| `GET /v1/auth/me` | any | The caller's user, org and role as the API sees them. |
| `POST /v1/documents?filename=` | member | Upload a PDF (raw body, streamed). 202 queued, 200 duplicate, 413 too large, 415 not a PDF, 503 storage down. |
| `GET /v1/documents` | viewer | List the org's documents (`?status=`, `limit`, `offset`). |
| `GET /v1/documents/{id}` | viewer | Status (`pending → parsing → embedding → ready/failed`), counts, error. |
| `GET /v1/documents/{id}/chunks` | viewer | Chunks with page range, character offsets and heading path. |
| `GET /v1/documents/{id}/file` | viewer | The original PDF, streamed inline (for the citation viewer). Audited. |
| `POST /v1/documents/{id}/retry` | member | Re-queue a failed (dead-lettered) document. |
| `POST /v1/search` | viewer | Hybrid, dense or keyword search within the org. |
| `POST /v1/answers` | viewer | A cited answer, or an abstention. |
| `POST /v1/answers/stream` | viewer | The same, as SSE: `meta` → `delta`… → `done`. |
| `GET /v1/admin/users` | admin | List the org's users. |
| `POST /v1/admin/users` | admin | Add a user to the caller's org. |
| `PATCH /v1/admin/users/{id}` | admin | Change role, activity or password. Revokes their sessions. |
| `POST /v1/admin/users/{id}/revoke-sessions` | admin | End a user's sessions. |
| `GET /v1/admin/audit` | admin | Read the org's append-only audit log. |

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

## Answering

```
question ─▶ hybrid retrieval (tenant-scoped) ─▶ confidence gate ─▶ LLM ─▶ verification ─▶ answer
                                                      │                        │
                                             too far? abstain          fabricated [n]? strip
                                             without calling           no citations? abstain
                                             the model
```

- **Abstention before generation.** If nothing is retrieved, or the nearest chunk's cosine
  similarity is below `NEXUS_ANSWER_MIN_SIMILARITY`, the model is never called. Irrelevant
  sources are where fabrication comes from, and skipping the call is also the cheapest path.
- **Citations are verified, not trusted.** Sources are numbered `[1]`…`[n]`; any marker the model
  writes that is not in that set is removed from the answer and counted. The rate served to
  callers is therefore zero *by construction*, and the rate the model attempted is still
  measurable. An answer that cites nothing at all is downgraded to "I don't know"
  (`NEXUS_ANSWER_REQUIRE_CITATION`).
- **Streaming is the primitive**, and the citation check runs incrementally: only an unfinished
  `[...]` is held back, so a fabricated `[9]` never reaches the client even mid-stream. Events are
  `meta` (sources, before any text) → `delta`… → `done`. Clients render `done.answer`, because an
  answer that turns out to cite nothing becomes an abstention after the fact.
- **Document text is untrusted.** Four layers, weakest last: answering has no tools or write
  access, so an injection can at worst produce a wrong answer; each source sits in a delimiter
  carrying a random per-request nonce; source text is sanitised so it cannot imitate a delimiter;
  and the system prompt says source text is data. See
  [ADR 0008](docs/adr/0008-generation-citations-streaming.md).

## Auth and tenant isolation

Two independent layers, either of which would be sufficient
([ADR 0003](docs/adr/0003-tenant-isolation.md), [ADR 0009](docs/adr/0009-auth-and-rbac.md)):

1. **Application.** Every tenant-owned table carries `org_id`, and retrieval functions take it as
   a required argument. There is no code path that searches without it.
2. **Database.** Row-level security on the tables holding tenant content and on the audit log. A
   policy is inert for the table owner and ignored for a superuser — which is what most
   deployments connect as — so each request runs `SET LOCAL ROLE nexus_app` (a role with
   `NOBYPASSRLS`) and `set_config('nexus.org_id', …)` before any tenant query. Unset, the setting
   is NULL and **every policy denies**: forgetting to bind yields no rows, never another tenant's
   rows.

   `users` and `refresh_tokens` sit outside this, because logging in means finding an account
   before any tenant is known; they are scoped in the application, where the org always comes
   from the token. That is written down in [ADR 0009](docs/adr/0009-auth-and-rbac.md) with the
   reason it is safe, and a test pins the auth lookups to a `NOBYPASSRLS` role so nobody
   "fixes" it into something that works only as a superuser.

Tokens: 15-minute HS256 access tokens carrying user, org and role, plus opaque refresh tokens
stored only as SHA-256 hashes and rotated on every use. Presenting a used refresh token means two
parties hold it, so the whole token family is revoked. **The token is a claim, not an authority** —
every request reloads the user and compares, so a token that outlived a deactivation, a role
change or a move between orgs is rejected.

The audit log is append-only in the database: no `UPDATE`/`DELETE` privilege for the application
role, plus a trigger that refuses both for *every* role including the table owner. (Retention
therefore needs an operator to disable that trigger on purpose.)

**How this is tested.** `tests/integration/test_auth.py` is 38 tests that each try to cross a
boundary and must fail, run with RLS active and real tokens: reading, searching and answering
across tenants, naming another org's document id, admin endpoints across orgs, forged and
org-swapped tokens, refresh reuse, and two tests that bypass the application entirely —

```python
await bind_tenant(session, my_org, settings)
docs = await session.execute(text("SELECT filename FROM documents"))  # no WHERE clause
assert set(docs.scalars()) == {"travel.pdf"}  # the other tenant is invisible
```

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
make eval             # retrieval eval on the golden set; fails on regression
make eval-gen         # generation eval: faithfulness, citations, abstention (needs an LLM)
make bench            # 500-PDF ingestion benchmark + data-loss check
make help             # all targets
```

`make test-integration` applies the migrations first, because the row-level-security policies and
the `nexus_app` role come from migration 0004; without them every request fails closed with 503.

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
│   ├── api/              # health, auth, admin, documents, search, answers + deps (authz layer)
│   ├── auth/             # passwords (Argon2id), tokens (JWT + rotation), audit log
│   ├── ingest/           # parser, chunker, tokens, embedder, queue, pipeline
│   ├── retrieval/        # dense + sparse candidates, RRF fusion
│   ├── generation/       # provider, prompt, citation checking, answer orchestration
│   ├── eval/             # golden set, metrics, retrieval eval, generation eval, judge
│   ├── core/             # config, JSON logging, request-ID middleware
│   ├── db/               # models, engine/session, tenant binding (RLS)
│   └── devtools/         # PDF generator for tests and the benchmark corpus
├── frontend/             # React + TS web UI, nginx config, Playwright e2e (see its README)
├── migrations/           # Alembic (async): extensions, ingestion, search, auth + RLS
├── scripts/              # make_corpus.py, bench_ingest.py, compare_embedders.py, demo-gif.sh
├── eval/golden/          # pinned sources, 122 questions, 20 unanswerable questions
├── tests/                # unit tests; tests/integration needs real services
├── docs/adr/             # architecture decision records
├── docs/benchmarks/      # measured results
├── docs/permissions.md   # the role matrix
├── .github/workflows/    # CI
├── Dockerfile            # multi-stage, non-root, installs from uv.lock
└── docker-compose.yml    # postgres, redis, storage, ollama, migrate, api, worker, web
```

## Results

Nothing here is estimated; every number comes from a script in this repo. Where a result is
unflattering, it is reported anyway — that is the point of measuring.

### Retrieval

122 questions over six pinned NIST publications, labelled by evidence quote. Fusion parameters
are chosen on a dev split (44 questions) and reported on the held-out test split (78); `nexus-eval`
reproduces this and CI fails the build if a gated metric drops more than 0.03
([full report](docs/benchmarks/retrieval.md), [ADR 0007](docs/adr/0007-hybrid-retrieval-and-evaluation.md)).

| Mode (held-out test split) | Recall@10 | MRR@10 | nDCG@10 |
|---|---|---|---|
| dense (pgvector, `nomic-embed-text`) | 0.716 | 0.515 | 0.546 |
| sparse (Postgres full-text) | 0.861 | 0.712 | 0.723 |
| bm25 (reference implementation, not served) | 0.869 | 0.733 | 0.745 |
| **hybrid (RRF k=10, dense:sparse 0.25:1)** | **0.886** | **0.733** | **0.745** |

Paired bootstrap on nDCG@10 (10,000 resamples):

| Comparison | Δ nDCG@10 | 95% CI | Verdict |
|---|---|---|---|
| hybrid vs dense | +0.199 | [+0.100, +0.297] | real improvement |
| hybrid vs keyword | +0.022 | [−0.005, +0.051] | better on every metric (17 wins, 9 losses), **not statistically significant** at this size |

What that means, without spin:

- Hybrid is the best served mode on every metric, and the only one that is good at both kinds
  of question: on **semantic** questions it scores 0.585 nDCG@10 vs 0.554 for keyword search,
  and on **lexical** questions it matches keyword search (0.857 vs 0.851).
- The textbook RRF setting (k=60, equal weights) *lost* to keyword search (0.681 on test).
  Tuning on dev fixed that; the sensitivity table in the report shows how much it matters.
- A true BM25 would add about +0.02 over Postgres full-text ranking; `mxbai-embed-large` would
  add about +0.03 to hybrid at 1.7x the CPU embedding cost
  ([model comparison](docs/benchmarks/embedding-models.md), [ADR 0004](docs/adr/0004-llm-and-embedding-models.md)).
- The questions were written by one person reading the passages, which favours keyword search;
  real user questions are likely more semantic. A larger, independently written question set is
  what would make the hybrid-vs-keyword difference conclusive.

### Ingestion

| Metric | Value | Source |
|---|---|---|
| 500 mixed PDFs, data-loss/integrity problems (incl. worker killed mid-document) | **0** | [benchmark](docs/benchmarks/ingestion.md) |
| Pipeline throughput, excluding the model | **286 docs/min** (3,019 pages/min) | [benchmark](docs/benchmarks/ingestion.md) |
| With `nomic-embed-text` on CPU (4 vCPU laptop VM, no GPU) | **~47 chunks/min** (~3.4 docs/min); embedding is ~99% of the time | [benchmark](docs/benchmarks/ingestion.md) |

### Not yet measured

| Metric | Status |
|---|---|
| Generation: faithfulness, citation accuracy, abstention rates | Harness built (`make eval-gen`); **no numbers published yet.** Scoring 142 questions with an 8B model takes hours on CPU, so this needs a GPU or a long local run. The CI job runs weekly on a 24-question subset with a 1B model; it measures until a baseline from its own runner is committed (`eval/generation-baseline.json`), then gates. Neither replaces the published figure. Locally the 8B model needs more than Docker Desktop's default ~4 GB of memory. |
| Query latency p50 / p95, time to first token | Measured per-run by the evals; no load test yet (Phase 6) |

Retrieval latency per query on the eval corpus is reported by `nexus-eval`
([report](docs/benchmarks/retrieval.md)) as p50/p95 for query embedding, dense search and full-text search.

## Roadmap

Each phase ends with something that can be demoed, tested and measured.

| Phase | Scope | Exit criteria | Status |
|---|---|---|---|
| **0. Foundations** | Repo layout, ruff/mypy/pytest, pre-commit, CI, pydantic-settings config, `/health` + `/ready`, JSON logs + request IDs, async SQLAlchemy + Alembic, docker-compose, ADRs | Clean clone → `make up` works, CI green, health endpoints respond | ✅ Done |
| **1. Ingestion** | Streaming upload to S3 with SHA-256 dedup; background workers with status `pending → parsing → embedding → ready/failed`; PyMuPDF parsing with page + offset; structure-aware chunking ([ADR 0005](docs/adr/0005-chunking-strategy.md)); batched, versioned embeddings; retries, dead-letter queue, idempotent re-runs | 500 mixed PDFs ingest with no data loss; throughput measured | ✅ Done ([results](docs/benchmarks/ingestion.md)) |
| **2. Retrieval + evaluation** | Dense + full-text search, both tenant-filtered; Reciprocal Rank Fusion (configurable k, weights); 122-question golden set labelled by evidence quote; Recall@k, MRR, nDCG, paired bootstrap, dev/test split; eval gates CI ([ADR 0007](docs/adr/0007-hybrid-retrieval-and-evaluation.md)) | Published table comparing hybrid, dense, sparse and a BM25 reference | ✅ Done ([results](docs/benchmarks/retrieval.md)): hybrid best on every metric; significant vs dense, not yet vs keyword |
| **3. Generation + citations** | Provider interface (Ollama, swappable); numbered-citation prompt with post-generation verification; abstention on low confidence and on uncited answers; SSE streaming with cancellation and timeouts; faithfulness + citation eval harness; documents treated as untrusted ([ADR 0008](docs/adr/0008-generation-citations-streaming.md)) | Zero fabricated citations served (by construction, tested); faithfulness harness built but **numbers not yet published** | ⚠️ Code done, [eval not yet run](#not-yet-measured) |
| **4. Multi-tenancy + auth** | HS256 access tokens + rotating refresh tokens with reuse detection; Argon2id passwords; admin/member/viewer in one dependency layer; Postgres RLS made effective via `SET LOCAL ROLE` + `org_id` on every query; append-only audit log ([ADR 0009](docs/adr/0009-auth-and-rbac.md)) | Cross-tenant suite passes (38 tests); [permission matrix](docs/permissions.md) documented | ✅ Done |
| **5. Frontend** | React + TS + Vite + TanStack Query; upload with live status, library, streaming chat; citations open the PDF at the cited page with the passage highlighted; admin screens for users and the audit log; nginx with CSP on one origin ([ADR 0010](docs/adr/0010-web-frontend.md)) | Demo GIF | ✅ Done ([demo](docs/demo.gif), recorded by the Playwright e2e test that drives the real stack: sign in → upload → live status → streamed answer → cited page highlighted → audit log) |
| **6. Observability + performance** | OpenTelemetry traces (API → retrieval → LLM); Prometheus + Grafana (per-stage p50/p95, queue depth, tokens/s); Redis caching; k6/Locust load tests → SLOs | Dashboard screenshot + load-test report in `docs/` | Next |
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
- [0007](docs/adr/0007-hybrid-retrieval-and-evaluation.md): hybrid retrieval (RRF) and how it is evaluated — including what the eval showed that we did not want it to
- [0008](docs/adr/0008-generation-citations-streaming.md): grounded generation, citation verification, abstention, SSE
- [0009](docs/adr/0009-auth-and-rbac.md): JWT auth, three roles, and making row-level security actually apply
- [0010](docs/adr/0010-web-frontend.md): web frontend: one origin, tokens in memory, citations that open the page

Also: the [permission matrix](docs/permissions.md), including what no role can do.

## License

[MIT](LICENSE)
