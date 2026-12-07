"""Prometheus metrics: every metric NEXUS exports, defined in one place.

Label values are always from a small fixed set (route templates, stage names,
outcomes), never user input, document ids or org ids: a label per tenant or per
query would explode the series count and could leak who is using the system.

The API serves these on ``GET /metrics``; the worker on its own port
(``NEXUS_WORKER_METRICS_PORT``). Dashboards: ``deploy/grafana``.
"""

from prometheus_client import Counter, Gauge, Histogram

# Latency buckets (seconds) wide enough for both a 5 ms cache hit and a
# multi-minute CPU-only generation.
_LATENCY = (
    0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0,
)  # fmt: skip

# --- HTTP -------------------------------------------------------------------------

HTTP_REQUESTS = Counter(
    "nexus_http_requests_total",
    "HTTP requests handled, by route template and status class.",
    ["method", "route", "status"],
)
HTTP_DURATION = Histogram(
    "nexus_http_request_duration_seconds",
    "Time to the end of the response (for SSE: the whole stream).",
    ["method", "route"],
    buckets=_LATENCY,
)

# --- retrieval and answering -----------------------------------------------------

STAGE_DURATION = Histogram(
    "nexus_stage_duration_seconds",
    "Duration of one pipeline stage: retrieval (embed, dense, sparse, load, total), "
    "answering (ttft, generation) and ingestion (parse, chunk, embed, store, total).",
    ["stage"],
    buckets=_LATENCY,
)
CACHE_REQUESTS = Counter(
    "nexus_cache_requests_total",
    "Cache lookups by cache and result (hit, miss, error).",
    ["cache", "result"],
)
SEARCHES = Counter(
    "nexus_searches_total",
    "Retrievals by mode and whether hybrid degraded to keyword-only.",
    ["mode", "degraded"],
)
ANSWERS = Counter(
    "nexus_answers_total",
    "Answers by outcome: answered, abstained or error.",
    ["outcome"],
)
ANSWER_STREAMS = Gauge(
    "nexus_answer_streams_in_progress",
    "Answer streams currently open.",
)
LLM_TOKENS = Counter(
    "nexus_llm_tokens_total",
    "Tokens processed by the LLM, by kind (prompt, completion).",
    ["kind"],
)
LLM_TOKENS_PER_SECOND = Histogram(
    "nexus_llm_completion_tokens_per_second",
    "Generation speed of one answer, as reported by the model server.",
    buckets=(1, 2, 5, 10, 20, 40, 80, 160),
)

# --- ingestion (worker) ------------------------------------------------------------

DOCUMENTS_INGESTED = Counter(
    "nexus_documents_ingested_total",
    "Ingestion attempts by outcome (ready, retry, failed, skipped).",
    ["outcome"],
)
CHUNKS_EMBEDDED = Counter(
    "nexus_chunks_embedded_total",
    "Chunks embedded and stored by the ingestion worker.",
)
QUEUE_DEPTH = Gauge(
    "nexus_ingest_queue_depth",
    "Jobs waiting in the ingestion queue.",
)
DOCUMENTS_BY_STATUS = Gauge(
    "nexus_documents",
    "Documents across all organizations, by status.",
    ["status"],
)


def observe_stage(stage: str, seconds: float) -> None:
    STAGE_DURATION.labels(stage).observe(seconds)
