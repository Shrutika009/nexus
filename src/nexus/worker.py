"""Background worker: ``nexus-worker`` (arq on Redis).

Runs the ingestion job and, once a minute, the reconciler that re-enqueues
documents whose jobs were lost.
"""

import asyncio
import contextlib
import logging
import uuid
from typing import Any

import httpx
from arq import Retry, cron, func
from arq.connections import RedisSettings
from arq.worker import run_worker

from nexus.core.config import Settings, get_settings
from nexus.core.logging import configure_logging, request_id_ctx
from nexus.db.models import EMBEDDING_DIM
from nexus.db.session import create_engine, create_sessionmaker
from nexus.ingest.embedder import Embedder, EmbeddingError, FakeEmbedder, OllamaEmbedder
from nexus.ingest.pipeline import IngestContext, RetryLaterError, reconcile, run_ingest_job
from nexus.ingest.queue import INGEST_FUNCTION, ArqIngestQueue
from nexus.storage import S3ObjectStore

log = logging.getLogger("nexus.worker")


async def _build_embedder(settings: Settings, stack: contextlib.AsyncExitStack) -> Embedder:
    if settings.embedding_provider == "fake":
        log.warning("using FAKE embeddings: vectors are meaningless (tests/benchmarks only)")
        return FakeEmbedder(settings.embedding_dim, delay_s=settings.fake_embedding_delay_s)
    client = await stack.enter_async_context(
        httpx.AsyncClient(base_url=settings.ollama_base_url, timeout=settings.embedding_timeout_s)
    )
    embedder = OllamaEmbedder(
        client,
        model=settings.embedding_model,
        dim=settings.embedding_dim,
        batch_size=settings.embedding_batch_size,
        document_prefix=settings.embedding_document_prefix,
        query_prefix=settings.embedding_query_prefix,
    )
    for attempt in range(1, 31):  # Ollama may still be starting
        try:
            version = await embedder.resolve_version()
            log.info("embedding model resolved", extra={"model_version": version})
            return embedder
        except EmbeddingError as exc:
            log.info("waiting for Ollama", extra={"attempt": attempt, "error": str(exc)})
            await asyncio.sleep(2)
    raise RuntimeError("Ollama did not become reachable")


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
    ctx["stack"] = stack
    ctx["ingest"] = IngestContext(
        engine=engine,
        sessionmaker=create_sessionmaker(engine),
        store=store,
        embedder=await _build_embedder(settings, stack),
        queue=ArqIngestQueue(ctx["redis"], settings.ingest_queue_name),
        settings=settings,
    )
    log.info("worker started", extra={"concurrency": settings.worker_concurrency})


async def shutdown(ctx: dict[str, Any]) -> None:
    if ingest := ctx.get("ingest"):
        await ingest.engine.dispose()
    if stack := ctx.get("stack"):
        await stack.aclose()


async def ingest_document_job(
    ctx: dict[str, Any], document_id: str, request_id: str | None = None
) -> str:
    # Carry the upload's request ID so API and worker logs for one document correlate.
    token = request_id_ctx.set(request_id or ctx.get("job_id"))
    try:
        outcome = await run_ingest_job(
            ctx["ingest"], uuid.UUID(document_id), job_try=ctx["job_try"]
        )
        return outcome.value
    except RetryLaterError as exc:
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
    run_worker(worker_settings(settings))


if __name__ == "__main__":
    main()
