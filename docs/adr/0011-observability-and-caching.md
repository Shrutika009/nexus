# 0011. Observability and caching

- **Status:** Accepted
- **Date:** 2026-12-06

## Context

Phase 6: see where time goes (API → retrieval → LLM, and ingestion), alert on what users feel,
make repeated work cheap, and turn load-test results into objectives. The constraint that shaped
most choices: everything also has to run on one laptop next to Postgres and a CPU-only LLM.

## Decisions

**Metrics: Prometheus, defined in one module** (`src/nexus/observability/metrics.py`). The API
serves `GET /metrics`; the worker serves its own port (`NEXUS_WORKER_METRICS_PORT`, 9101).
What is measured:

- per route: request rate, status class, latency histogram;
- per stage: retrieval (`embed`, `dense`, `sparse`, `load`, `cache`, `total`), answering
  (`ttft`, `generation`, `total`) and ingestion (`download`, `parse`, `chunk`, `embed`, `store`,
  `total`), all in one `nexus_stage_duration_seconds` histogram labelled by stage;
- the LLM: prompt and completion tokens, and tokens per second as reported by the model server;
- caches: hits, misses and errors per cache;
- answers by outcome (answered, abstained, error) and open answer streams;
- the worker: queue depth and documents by status.

**Label values come from fixed sets only.** Routes are labelled by *template*
(`/v1/documents/{document_id}`), never the raw path; there is no label for org, user, document
or query. Per-tenant labels would multiply the series count by the number of customers and turn
the metrics system into a record of who uses the product. The integration suite checks that no
document or org id ever appears in `/metrics`.

`/metrics` is not authenticated, so it is never exposed: nginx only proxies `/v1`, and the
worker's port is not published. Prometheus scrapes both from inside the compose network.

**Traces: OpenTelemetry → OTLP → Jaeger.** Off unless `NEXUS_OTEL_ENDPOINT` is set; with no
provider, the OpenTelemetry API returns no-op spans, so the instrumentation costs nothing in
tests or when tracing is off. FastAPI, SQLAlchemy and outgoing httpx (Ollama) are instrumented
automatically, with manual spans for each retrieval stage and for generation. Spans hold stage
names, sizes and model names, never question text, chunk text or answers, because traces live in
a separate system with its own access rules. An ingestion job's trace *links* to the upload
request that queued it (a W3C `traceparent` travels with the job) instead of being its child,
because ingestion can start long after the upload's trace has ended. JSON logs carry `trace_id`
and `span_id`, so a log line leads to its trace and back.

**Dashboards: Grafana, provisioned from the repository** (`deploy/grafana`), with read-only
anonymous access on localhost. A unit test fails if the dashboard queries a metric the code
doesn't export.

**Caching (Redis), two caches:**

- *Query embeddings*, keyed by model version and exact text, 24 h. Holds nothing tenant-specific.
- *Retrieval results*, keyed by organization, the organization's **generation**, and everything
  that changes a result (query, mode, k, fusion settings, document filter, model version), 5
  minutes. The worker bumps an org's generation when one of its documents becomes searchable,
  which makes all older entries for that org unreachable at once, with no scan and no delete. The
  TTL bounds staleness if a bump is ever lost. Only chunk ids and ranks are cached; chunks are
  always re-read from Postgres under the tenant filter and row-level security, so a cache entry
  can't reveal anything the caller couldn't read anyway. Degraded (keyword-only) results are never
  cached.

Both caches are best-effort: a Redis failure is counted as a cache error and the request
continues without the cache.

**Not cached: answers.** Answers are where most of the time goes, but caching them would replay
an answer after its sources changed, and it would hide the abstention and citation checks
behind a cache. Revisit with an explicit "same sources" key if answer volume justifies it.

**Load tests: k6, closed loop, through nginx** (`scripts/loadtest.py`). The thresholds in the
k6 scripts are the objectives in [docs/slo.md](../slo.md), so a run that misses one fails.

## Consequences

- Three optional services (`make up-obs`): Prometheus, Grafana and Jaeger, about 400 MB of
  memory together. The default `make up` doesn't start them.
- Jaeger keeps traces in memory: fine for debugging, not an audit trail (the audit log is
  in Postgres, [ADR 0009](0009-auth-and-rbac.md)).
- A newly ready document shows up in repeated queries straight away: the worker bumps the
  generation right after committing the document as ready. Only if that bump fails (Redis down
  at that moment) can a repeated query miss it, and then for at most the 5-minute TTL.
- Histograms are per process. With several API replicas, quantiles must be computed from
  summed buckets (`sum by (le)`), which is how every dashboard query is written.
