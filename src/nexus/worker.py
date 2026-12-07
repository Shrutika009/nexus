"""Background worker: ``nexus-worker`` (arq on Redis).

Runs the ingestion job and, once a minute, the reconciler that re-enqueues
documents whose jobs were lost. Serves Prometheus metrics on
``NEXUS_WORKER_METRICS_PORT`` (queue depth, documents by status, stage timings).
"""

import asyncio
import contextlib
import logging
import uuid
from typing import Any

from arq import Retry, cron, func
from arq.connections import RedisSettings
from arq.worker import run_worker
from prometheus_client import start_http_server
from sqlalchemy import func as sql_func
from sqlalchemy import select

from nexus.cache import RetrievalCache
from nexus.core.config import Settings, get_settings
from nexus.core.logging import configure_logging, request_id_ctx
from nexus.db.models import EMBEDDING_DIM, Document, DocumentStatus
from nexus.db.session import create_engine, create_sessionmaker
from nexus.ingest.embedder import open_embedder
from nexus.ingest.pipeline import IngestContext, RetryLaterError, reconcile, run_ingest_job
from nexus.ingest.queue import INGEST_FUNCTION, ArqIngestQueue
from nexus.observability.metrics import DOCUMENTS_BY_STATUS, DOCUMENTS_INGESTED, QUEUE_DEPTH
from nexus.observability.tracing import instrument_engine, link_to, setup_tracing, tracer
from nexus.storage import S3ObjectStore

log = logging.getLogger("nexus.worker")


async def startup(ctx: dict[str, Any]) -> None:
    settings: Settings = ctx["settings"]
    if settings.embedding_dim != EMBEDDING_DIM:
        raise RuntimeError(
            f"NEXUS_EMBEDDING_DIM={settings.embedding_dim} but chunks.embedding is "
            f"vector({EMBEDDING_DIM}); changing it needs a migration (ADR 0004)"
        )
    stack = contextlib.AsyncExitStack()
    store = await stack.enter_async_context(S3ObjectStore.connect(settings))
    if settings.s3_create_bucket:
        await store.ensure_bucket()
    engine = create_engine(settings)
    instrument_engine(engine)
    ctx["stack"] = stack
    ctx["ingest"] = IngestContext(
        engine=engine,
        sessionmaker=create_sessionmaker(engine),
        store=store,
        embedder=await open_embedder(settings, stack, wait_s=60),
        queue=ArqIngestQueue(ctx["redis"], settings.ingest_queue_name),
        settings=settings,
        retrieval_cache=RetrievalCache(ctx["redis"], ttl_s=settings.retrieval_cache_ttl_s),
    )
    if settings.worker_metrics_port:
        start_http_server(settings.worker_metrics_port)
        ctx["gauges"] = asyncio.create_task(_update_gauges(ctx))
    log.info("worker started", extra={"concurrency": settings.worker_concurrency})


async def _update_gauges(ctx: dict[str, Any], every_s: float = 15) -> None:
    """Queue depth and documents by status, for the dashboard. Aggregates only:
    counts across all organizations, never per tenant."""
    ingest: IngestContext = ctx["ingest"]
    while True:
        try:
            QUEUE_DEPTH.set(await ctx["redis"].zcard(ingest.settings.ingest_queue_name))
            async with ingest.sessionmaker() as s:
                rows = await s.execute(
                    select(Document.status, sql_func.count()).group_by(Document.status)
                )
                counts = {str(status): n for status, n in rows.tuples()}
            for status in DocumentStatus:
                DOCUMENTS_BY_STATUS.labels(status.value).set(counts.get(status.value, 0))
        except Exception:
            log.warning("could not update gauges", exc_info=True)
        await asyncio.sleep(every_s)


async def shutdown(ctx: dict[str, Any]) -> None:
    if gauges := ctx.get("gauges"):
        gauges.cancel()
    if ingest := ctx.get("ingest"):
        await ingest.engine.dispose()
    if stack := ctx.get("stack"):
        await stack.aclose()


async def ingest_document_job(
    ctx: dict[str, Any],
    document_id: str,
    request_id: str | None = None,
    traceparent: str | None = None,
) -> str:
    # Carry the upload's request ID so API and worker logs for one document correlate.
    token = request_id_ctx.set(request_id or ctx.get("job_id"))
    with tracer.start_as_current_span("ingest.document", links=link_to(traceparent)) as span:
        span.set_attribute("ingest.document_id", document_id)
        span.set_attribute("ingest.try", ctx["job_try"])
        try:
            outcome = await run_ingest_job(
                ctx["ingest"], uuid.UUID(document_id), job_try=ctx["job_try"]
            )
            span.set_attribute("ingest.outcome", outcome.value)
            DOCUMENTS_INGESTED.labels(outcome.value).inc()
            return outcome.value
        except RetryLaterError as exc:
            DOCUMENTS_INGESTED.labels("retry").inc()
            raise Retry(defer=exc.delay_s) from exc
        finally:
            request_id_ctx.reset(token)


async def reconcile_job(ctx: dict[str, Any]) -> dict[str, int]:
    report = await reconcile(ctx["ingest"])
    return {"requeued": report.requeued, "failed": report.failed, "active": report.active}


def worker_settings(settings: Settings) -> dict[str, Any]:
    return {
        "functions": [
            func(
                ingest_document_job,
                name=INGEST_FUNCTION,
                max_tries=settings.ingest_max_tries,
                timeout=settings.ingest_job_timeout_s,
            )
        ],
        "cron_jobs": [cron(reconcile_job, second=0, run_at_startup=True, unique=True)],
        "on_startup": startup,
        "on_shutdown": shutdown,
        "redis_settings": RedisSettings.from_dsn(settings.redis_url.get_secret_value()),
        "queue_name": settings.ingest_queue_name,
        "max_jobs": settings.worker_concurrency,
        "keep_result": 3600,
        "ctx": {"settings": settings},
        "handle_signals": True,
    }


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, json_output=settings.log_json)
    setup_tracing(settings, "nexus-worker")
    run_worker(worker_settings(settings))


if __name__ == "__main__":
    main()
