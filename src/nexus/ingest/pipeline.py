"""The ingestion pipeline: download → parse → chunk → embed → store.

Guarantees:

* **Idempotent.** A document that is already ``ready`` is skipped; otherwise its
  pages and chunks are replaced in one transaction, so a re-run never leaves
  duplicates or a half-written document.
* **One worker per document.** A Postgres advisory lock (released automatically
  if the worker dies) stops two workers processing the same document.
* **Bounded retries.** Transient failures retry with exponential backoff and
  jitter. Permanent failures (corrupt, encrypted or text-less PDFs) and
  documents that exhaust their retries go to the dead-letter state: ``failed``
  with the reason recorded (see docs/adr/0006-ingestion-pipeline.md).
* **No lost work.** :func:`reconcile` re-enqueues documents whose job vanished.
"""

import asyncio
import contextlib
import logging
import random
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import PurePath
from typing import Any

from sqlalchemy import delete, insert, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nexus.cache import RetrievalCache
from nexus.core.config import Settings
from nexus.db.models import Chunk, Document, DocumentPage, DocumentStatus
from nexus.ingest.chunker import ChunkingConfig, chunk_document
from nexus.ingest.embedder import Embedder
from nexus.ingest.parser import NoTextError, ParseError, parse_pdf
from nexus.ingest.queue import IngestQueue, new_job_id
from nexus.observability.metrics import CHUNKS_EMBEDDED, observe_stage
from nexus.storage import ObjectNotFoundError, ObjectStore

log = logging.getLogger(__name__)

# Retrying these can never succeed.
PERMANENT_ERRORS: tuple[type[Exception], ...] = (ParseError, ObjectNotFoundError)


class Outcome(StrEnum):
    READY = "ready"
    FAILED = "failed"
    SKIPPED_DONE = "skipped_done"
    SKIPPED_LOCKED = "skipped_locked"
    SKIPPED_MISSING = "skipped_missing"


class RetryLaterError(Exception):
    def __init__(self, delay_s: float, reason: str) -> None:
        super().__init__(reason)
        self.delay_s = delay_s


@dataclass(slots=True)
class IngestContext:
    engine: AsyncEngine
    sessionmaker: async_sessionmaker[AsyncSession]
    store: ObjectStore
    embedder: Embedder
    queue: IngestQueue
    settings: Settings
    # Bumped when a document becomes searchable, so cached results don't miss it.
    retrieval_cache: RetrievalCache | None = None

    @property
    def chunking(self) -> ChunkingConfig:
        s = self.settings
        return ChunkingConfig(
            max_tokens=s.chunk_max_tokens,
            target_tokens=s.chunk_target_tokens,
            overlap_tokens=s.chunk_overlap_tokens,
            min_section_tokens=s.chunk_min_section_tokens,
        )


def backoff_delay(
    job_try: int, *, base: float, cap: float, rand: Callable[[], float] = random.random
) -> float:
    """Exponential backoff with ±20% jitter so retries from a burst don't stampede."""
    return float(min(cap, base * 2 ** max(0, job_try - 1)) * (0.8 + 0.4 * rand()))


def _now() -> datetime:
    return datetime.now(UTC)


def _lock_key(document_id: uuid.UUID) -> int:
    return int.from_bytes(document_id.bytes[:8], "big", signed=True)


@contextlib.asynccontextmanager
async def _document_lock(engine: AsyncEngine, document_id: uuid.UUID) -> AsyncIterator[bool]:
    key = _lock_key(document_id)
    async with engine.connect() as conn:
        acquired = bool(await conn.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": key}))
        await conn.commit()
        try:
            yield acquired
        finally:
            if acquired:
                await conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
                await conn.commit()


async def _update(ctx: IngestContext, document_id: uuid.UUID, **values: Any) -> None:
    async with ctx.sessionmaker() as s, s.begin():
        await s.execute(update(Document).where(Document.id == document_id).values(**values))


async def ingest_document(ctx: IngestContext, document_id: uuid.UUID) -> Outcome:
    async with _document_lock(ctx.engine, document_id) as acquired:
        if not acquired:
            return Outcome.SKIPPED_LOCKED
        return await _ingest_locked(ctx, document_id)


async def _ingest_locked(ctx: IngestContext, document_id: uuid.UUID) -> Outcome:
    async with ctx.sessionmaker() as s, s.begin():
        doc = await s.get(Document, document_id, with_for_update=True)
        if doc is None:
            return Outcome.SKIPPED_MISSING
        if DocumentStatus(doc.status).is_terminal:
            return Outcome.SKIPPED_DONE
        doc.status = DocumentStatus.PARSING
        doc.attempts += 1
        doc.ingest_started_at = _now()
        org_id, key, filename = doc.org_id, doc.storage_key, doc.filename

    timings: dict[str, int] = {}
    t = time.perf_counter()

    def lap(name: str) -> None:
        nonlocal t
        now = time.perf_counter()
        timings[name] = round((now - t) * 1000)
        t = now

    data = await ctx.store.get(key)
    lap("download")
    parsed = await asyncio.to_thread(parse_pdf, data, max_pages=ctx.settings.max_pdf_pages)
    lap("parse")
    drafts = await asyncio.to_thread(chunk_document, parsed, ctx.chunking)
    lap("chunk")
    if not drafts:
        raise NoTextError("document produced no chunks")

    await _update(ctx, document_id, status=DocumentStatus.EMBEDDING)
    title = parsed.title or PurePath(filename).stem
    vectors = await ctx.embedder.embed_documents([d.embedding_input(title) for d in drafts])
    lap("embed")

    async with ctx.sessionmaker() as s, s.begin():
        # Replace, never append: this is what makes re-runs safe.
        await s.execute(delete(Chunk).where(Chunk.document_id == document_id))
        await s.execute(delete(DocumentPage).where(DocumentPage.document_id == document_id))
        await s.execute(
            insert(DocumentPage),
            [
                {
                    "document_id": document_id,
                    "org_id": org_id,
                    "page_number": p.number,
                    "char_start": p.char_start,
                    "char_end": p.char_end,
                    "text": parsed.page_text(p),
                }
                for p in parsed.pages
            ],
        )
        await s.execute(
            insert(Chunk),
            [
                {
                    "document_id": document_id,
                    "org_id": org_id,
                    "ordinal": d.ordinal,
                    "text": d.text,
                    "token_count": d.token_count,
                    "page_start": d.page_start,
                    "page_end": d.page_end,
                    "char_start": d.char_start,
                    "char_end": d.char_end,
                    "heading_path": list(d.heading_path),
                    "context": d.context(title),
                    "embedding": v,
                    "embedding_model": ctx.embedder.model_version,
                }
                for d, v in zip(drafts, vectors, strict=True)
            ],
        )
        lap("store")
        await s.execute(
            update(Document)
            .where(Document.id == document_id)
            .values(
                status=DocumentStatus.READY,
                error=None,
                title=title,
                page_count=parsed.page_count,
                chunk_count=len(drafts),
                embedding_model=ctx.embedder.model_version,
                timings_ms=timings,
                ingested_at=_now(),
            )
        )

    for stage, ms in timings.items():
        observe_stage(f"ingest_{stage}", ms / 1000)
    observe_stage("ingest_total", sum(timings.values()) / 1000)
    CHUNKS_EMBEDDED.inc(len(drafts))
    if ctx.retrieval_cache is not None:
        await ctx.retrieval_cache.invalidate(org_id)
    log.info(
        "document ingested",
        extra={
            "document_id": str(document_id),
            "pages": parsed.page_count,
            "chunks": len(drafts),
            "timings_ms": timings,
        },
    )
    return Outcome.READY


async def mark_failed(ctx: IngestContext, document_id: uuid.UUID, reason: str) -> None:
    await _update(ctx, document_id, status=DocumentStatus.FAILED, error=reason[:2000])
    log.warning("document failed", extra={"document_id": str(document_id), "reason": reason})


async def run_ingest_job(ctx: IngestContext, document_id: uuid.UUID, *, job_try: int) -> Outcome:
    """Entry point for the worker. Raises :class:`RetryLaterError` to request a retry."""
    try:
        return await ingest_document(ctx, document_id)
    except PERMANENT_ERRORS as exc:
        await mark_failed(ctx, document_id, f"{type(exc).__name__}: {exc}")
        return Outcome.FAILED
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
        if job_try >= ctx.settings.ingest_max_tries:
            await mark_failed(ctx, document_id, f"gave up after {job_try} attempts; last: {reason}")
            return Outcome.FAILED
        delay = backoff_delay(
            job_try, base=ctx.settings.ingest_retry_base_s, cap=ctx.settings.ingest_retry_max_s
        )
        log.warning(
            "ingest attempt failed; will retry",
            extra={"document_id": str(document_id), "try": job_try, "delay_s": round(delay, 1)},
            exc_info=True,
        )
        await _update(
            ctx,
            document_id,
            status=DocumentStatus.PENDING,
            error=f"attempt {job_try} failed, retrying: {reason}"[:2000],
        )
        raise RetryLaterError(delay, reason) from exc


async def requeue(
    session: AsyncSession, queue: IngestQueue, doc: Document, *, request_id: str | None = None
) -> None:
    """Move a document (usually from the dead-letter state) back to pending and enqueue it."""
    doc.status = DocumentStatus.PENDING
    doc.error = None
    doc.attempts = 0
    doc.job_id = new_job_id(doc.id)
    await session.commit()
    await enqueue_safely(queue, doc.id, doc.job_id, request_id=request_id)


async def enqueue_safely(
    queue: IngestQueue, document_id: uuid.UUID, job_id: str, *, request_id: str | None = None
) -> None:
    """Enqueue, but never fail the caller: the reconciler picks up anything missed."""
    try:
        await queue.enqueue(document_id, job_id, request_id=request_id)
    except Exception:
        log.warning(
            "enqueue failed; reconciler will retry",
            extra={"document_id": str(document_id)},
            exc_info=True,
        )


@dataclass(slots=True)
class ReconcileReport:
    requeued: int = 0
    failed: int = 0
    active: int = 0


async def reconcile(ctx: IngestContext, *, limit: int = 500) -> ReconcileReport:
    """Find in-flight documents with no live job and re-enqueue (or give up on) them."""
    s_ = ctx.settings
    now = _now()
    pending_cutoff = now - timedelta(seconds=s_.reconcile_pending_after_s)
    running_cutoff = now - timedelta(seconds=s_.ingest_job_timeout_s + 60)
    report = ReconcileReport()

    async with ctx.sessionmaker() as s:
        stale = (
            await s.scalars(
                select(Document)
                .where(
                    or_(
                        (Document.status == DocumentStatus.PENDING)
                        & (Document.updated_at < pending_cutoff),
                        Document.status.in_([DocumentStatus.PARSING, DocumentStatus.EMBEDDING])
                        & (Document.updated_at < running_cutoff),
                    )
                )
                .order_by(Document.updated_at)
                .limit(limit)
            )
        ).all()

        for doc in stale:
            if doc.job_id and await ctx.queue.is_active(doc.job_id):
                report.active += 1
                continue
            if doc.attempts >= s_.ingest_max_tries:
                doc.status = DocumentStatus.FAILED
                doc.error = f"gave up after {doc.attempts} attempts (job lost or timed out)"
                await s.commit()
                report.failed += 1
                continue
            doc.status = DocumentStatus.PENDING
            doc.job_id = new_job_id(doc.id)
            await s.commit()
            await enqueue_safely(ctx.queue, doc.id, doc.job_id)
            report.requeued += 1

    if report.requeued or report.failed:
        log.info(
            "reconciled",
            extra={"requeued": report.requeued, "failed": report.failed, "active": report.active},
        )
    return report
