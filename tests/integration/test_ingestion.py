"""End-to-end ingestion against real Postgres + Redis + S3 (SeaweedFS)."""

import asyncio
import random
import signal
import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from arq import func
from arq.connections import ArqRedis
from arq.worker import Worker
from sqlalchemy import func as sqlfunc
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.core.config import Environment, Settings
from nexus.db.models import Chunk, Document, DocumentPage, DocumentStatus
from nexus.devtools.pdfgen import PdfWriter, image_only_pdf, report_pdf
from nexus.ingest.embedder import EmbeddingError, FakeEmbedder
from nexus.ingest.pipeline import (
    IngestContext,
    Outcome,
    RetryLaterError,
    ingest_document,
    reconcile,
    run_ingest_job,
)
from nexus.ingest.queue import INGEST_FUNCTION, ArqIngestQueue, RecordingQueue
from nexus.main import create_app
from nexus.storage import S3ObjectStore
from nexus.worker import ingest_document_job
from tests.integration.conftest import NewOrg

pytestmark = pytest.mark.integration
PDF = {"Content-Type": "application/pdf"}


@pytest.fixture
def pdf() -> bytes:
    return report_pdf(random.Random(), sections=6, running_header="Internal")


async def _upload(
    client: httpx.AsyncClient, org: uuid.UUID, data: bytes, name: str = "doc.pdf"
) -> httpx.Response:
    return await client.post(
        "/v1/documents",
        params={"filename": name},
        content=data,
        headers={**PDF, "X-Org-ID": str(org)},
    )


async def _doc(sm: async_sessionmaker[AsyncSession], doc_id: str | uuid.UUID) -> Document:
    async with sm() as s:
        doc = await s.get(Document, uuid.UUID(str(doc_id)))
        assert doc is not None
        return doc


# --- upload ---------------------------------------------------------------


async def test_upload_stores_object_and_queues_job(
    client: httpx.AsyncClient,
    new_org: NewOrg,
    queue: RecordingQueue,
    store: S3ObjectStore,
    sessionmaker: async_sessionmaker[AsyncSession],
    pdf: bytes,
) -> None:
    org = await new_org()
    resp = await _upload(client, org, pdf, "../q3 report.pdf")

    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["status"] == "pending"
    assert body["filename"] == "q3 report.pdf"
    assert resp.headers["Location"] == f"/v1/documents/{body['id']}"
    assert list(queue.jobs.values()) == [uuid.UUID(body["id"])]

    doc = await _doc(sessionmaker, body["id"])
    assert await store.get(doc.storage_key) == pdf
    assert doc.size_bytes == len(pdf)


async def test_duplicate_upload_returns_existing_document(
    client: httpx.AsyncClient,
    new_org: NewOrg,
    queue: RecordingQueue,
    sessionmaker: async_sessionmaker[AsyncSession],
    pdf: bytes,
) -> None:
    org = await new_org()
    first = await _upload(client, org, pdf, "a.pdf")
    second = await _upload(client, org, pdf, "copy of a.pdf")

    assert (first.status_code, second.status_code) == (202, 200)
    assert second.json()["id"] == first.json()["id"]
    assert len(queue.jobs) == 1
    async with sessionmaker() as s:
        n = await s.scalar(
            select(sqlfunc.count()).where(
                Document.org_id == org, Document.sha256 == first.json()["sha256"]
            )
        )
    assert n == 1


async def test_concurrent_duplicate_uploads_create_one_document(
    client: httpx.AsyncClient, new_org: NewOrg, pdf: bytes
) -> None:
    org = await new_org()
    responses = await asyncio.gather(*(_upload(client, org, pdf) for _ in range(5)))
    assert {r.status_code for r in responses} <= {200, 202}
    assert len({r.json()["id"] for r in responses}) == 1


@pytest.mark.parametrize(
    ("headers", "data", "code"),
    [
        ({"Content-Type": "text/plain"}, b"%PDF-1.7 hi", 415),
        (PDF, b"<html>not a pdf</html>" * 100, 415),
        ({**PDF, "Content-Length": str(50 * 1024 * 1024)}, b"%PDF-", 413),
    ],
)
async def test_upload_rejections(
    client: httpx.AsyncClient, new_org: NewOrg, headers: dict[str, str], data: bytes, code: int
) -> None:
    org = await new_org()
    resp = await client.post(
        "/v1/documents",
        params={"filename": "x.pdf"},
        content=data,
        headers={**headers, "X-Org-ID": str(org)},
    )
    assert resp.status_code == code, resp.text


async def test_streamed_upload_over_limit_is_rejected_midway(
    client: httpx.AsyncClient, new_org: NewOrg, settings: Settings
) -> None:
    org = await new_org()

    async def body() -> AsyncIterator[bytes]:  # no Content-Length: enforced while streaming
        yield b"%PDF-1.7\n"
        for _ in range(settings.max_upload_bytes // 65536 + 2):
            yield b"0" * 65536

    resp = await client.post(
        "/v1/documents",
        params={"filename": "big.pdf"},
        content=body(),
        headers={**PDF, "X-Org-ID": str(org)},
    )
    assert resp.status_code == 413


@pytest.mark.parametrize("org_header", [None, str(uuid.uuid4()), "not-a-uuid"])
async def test_requires_known_org(
    client: httpx.AsyncClient, org_header: str | None, pdf: bytes
) -> None:
    headers = dict(PDF) | ({"X-Org-ID": org_header} if org_header else {})
    resp = await client.post(
        "/v1/documents", params={"filename": "a.pdf"}, content=pdf, headers=headers
    )
    assert resp.status_code in (401, 422)
    assert (await client.get("/v1/documents", headers=headers)).status_code in (401, 422)


async def test_org_header_is_refused_outside_local_and_test(
    settings: Settings, store: S3ObjectStore, new_org: NewOrg
) -> None:
    app = create_app(settings.model_copy(update={"env": Environment.PRODUCTION}))
    app.state.store = store
    app.state.queue = RecordingQueue()
    org = await new_org()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c,
    ):
        resp = await c.get("/v1/documents", headers={"X-Org-ID": str(org)})
    assert resp.status_code == 401


# --- tenant isolation -----------------------------------------------------------


async def test_orgs_cannot_see_each_others_documents(
    client: httpx.AsyncClient, new_org: NewOrg, ingest_ctx: IngestContext, pdf: bytes
) -> None:
    a, b = await new_org(), await new_org()
    doc_id = (await _upload(client, a, pdf)).json()["id"]
    await ingest_document(ingest_ctx, uuid.UUID(doc_id))
    hb = {"X-Org-ID": str(b)}

    assert (await client.get(f"/v1/documents/{doc_id}", headers=hb)).status_code == 404
    assert (await client.get(f"/v1/documents/{doc_id}/chunks", headers=hb)).status_code == 404
    assert (await client.post(f"/v1/documents/{doc_id}/retry", headers=hb)).status_code == 404
    listing = (await client.get("/v1/documents", headers=hb)).json()
    assert listing == {"items": [], "total": 0}

    # Same bytes in another org are a new document, not a duplicate.
    other = await _upload(client, b, pdf)
    assert other.status_code == 202
    assert other.json()["id"] != doc_id


# --- pipeline -------------------------------------------------------------------


async def test_ingests_to_ready_with_exact_chunk_offsets(
    client: httpx.AsyncClient,
    new_org: NewOrg,
    ingest_ctx: IngestContext,
    sessionmaker: async_sessionmaker[AsyncSession],
    pdf: bytes,
) -> None:
    org = await new_org()
    doc_id = uuid.UUID((await _upload(client, org, pdf)).json()["id"])

    assert await ingest_document(ingest_ctx, doc_id) == Outcome.READY

    resp = (await client.get(f"/v1/documents/{doc_id}", headers={"X-Org-ID": str(org)})).json()
    assert resp["status"] == "ready"
    assert resp["embedding_model"] == "fake@1"
    assert resp["page_count"] >= 2
    assert resp["chunk_count"] >= 2
    assert resp["error"] is None

    async with sessionmaker() as s:
        pages = (
            await s.scalars(
                select(DocumentPage)
                .where(DocumentPage.document_id == doc_id)
                .order_by(DocumentPage.page_number)
            )
        ).all()
        chunks = (
            await s.scalars(
                select(Chunk).where(Chunk.document_id == doc_id).order_by(Chunk.ordinal)
            )
        ).all()
        doc = await s.get(Document, doc_id)
    assert doc is not None and doc.timings_ms is not None
    assert set(doc.timings_ms) == {"download", "parse", "chunk", "embed", "store"}

    # Rebuild the document text from stored pages (gaps between pages are block separators).
    text = ["\n"] * pages[-1].char_end
    for p in pages:
        text[p.char_start : p.char_end] = p.text
    full = "".join(text)
    for c in chunks:
        assert full[c.char_start : c.char_end] == c.text
        assert c.org_id == org
        assert len(c.embedding) == 768
        assert pages[c.page_start - 1].char_start <= c.char_start
        assert c.char_end <= pages[c.page_end - 1].char_end
    assert "Internal" not in full  # running header stripped

    api_chunks = (
        await client.get(f"/v1/documents/{doc_id}/chunks", headers={"X-Org-ID": str(org)})
    ).json()
    assert [c["ordinal"] for c in api_chunks] == list(range(len(chunks)))


async def test_reruns_are_idempotent(
    client: httpx.AsyncClient,
    new_org: NewOrg,
    ingest_ctx: IngestContext,
    sessionmaker: async_sessionmaker[AsyncSession],
    pdf: bytes,
) -> None:
    org = await new_org()
    doc_id = uuid.UUID((await _upload(client, org, pdf)).json()["id"])
    assert await ingest_document(ingest_ctx, doc_id) == Outcome.READY
    assert await ingest_document(ingest_ctx, doc_id) == Outcome.SKIPPED_DONE

    async def snapshot() -> list[tuple[int, str]]:
        async with sessionmaker() as s:
            rows = await s.execute(
                select(Chunk.ordinal, Chunk.text)
                .where(Chunk.document_id == doc_id)
                .order_by(Chunk.ordinal)
            )
            return [(o, t) for o, t in rows]

    before = await snapshot()
    async with sessionmaker() as s, s.begin():  # force a full re-run
        await s.execute(update(Document).where(Document.id == doc_id).values(status="pending"))
    assert await ingest_document(ingest_ctx, doc_id) == Outcome.READY
    assert await snapshot() == before


async def test_concurrent_workers_process_a_document_once(
    client: httpx.AsyncClient,
    new_org: NewOrg,
    ingest_ctx: IngestContext,
    sessionmaker: async_sessionmaker[AsyncSession],
    pdf: bytes,
) -> None:
    org = await new_org()
    doc_id = uuid.UUID((await _upload(client, org, pdf)).json()["id"])

    outcomes = await asyncio.gather(*(ingest_document(ingest_ctx, doc_id) for _ in range(4)))

    assert outcomes.count(Outcome.READY) == 1
    assert set(outcomes) <= {Outcome.READY, Outcome.SKIPPED_LOCKED, Outcome.SKIPPED_DONE}
    doc = await _doc(sessionmaker, doc_id)
    assert doc.attempts == 1
    async with sessionmaker() as s:
        n = await s.scalar(select(sqlfunc.count()).where(Chunk.document_id == doc_id))
    assert n == doc.chunk_count


def _encrypted() -> bytes:
    w = PdfWriter()
    w.paragraph("Confidential. Do not read.")
    return w.to_bytes(password="secret")


@pytest.mark.parametrize(
    ("make_pdf", "reason"),
    [
        (lambda: image_only_pdf(random.Random(1)), "NoTextError"),
        (_encrypted, "EncryptedPdfError"),
        (lambda: b"%PDF-1.7\n" + b"\x00garbage" * 500, "InvalidPdfError"),
    ],
)
async def test_permanent_failures_dead_letter_immediately(
    client: httpx.AsyncClient,
    new_org: NewOrg,
    ingest_ctx: IngestContext,
    sessionmaker: async_sessionmaker[AsyncSession],
    make_pdf: object,
    reason: str,
) -> None:
    org = await new_org()
    data = make_pdf()  # type: ignore[operator]
    doc_id = uuid.UUID((await _upload(client, org, data)).json()["id"])

    assert await run_ingest_job(ingest_ctx, doc_id, job_try=1) == Outcome.FAILED

    doc = await _doc(sessionmaker, doc_id)
    assert doc.status == DocumentStatus.FAILED
    assert doc.error is not None and doc.error.startswith(reason)
    assert doc.attempts == 1


class FlakyEmbedder(FakeEmbedder):
    def __init__(self, failures: int) -> None:
        super().__init__(768)
        self.failures = failures

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        if self.failures > 0:
            self.failures -= 1
            raise EmbeddingError("Ollama unreachable")
        return await super().embed_documents(texts)


async def test_transient_failure_retries_then_succeeds(
    client: httpx.AsyncClient,
    new_org: NewOrg,
    ingest_ctx: IngestContext,
    sessionmaker: async_sessionmaker[AsyncSession],
    pdf: bytes,
) -> None:
    org = await new_org()
    doc_id = uuid.UUID((await _upload(client, org, pdf)).json()["id"])
    ingest_ctx.embedder = FlakyEmbedder(failures=1)

    with pytest.raises(RetryLaterError) as retry:
        await run_ingest_job(ingest_ctx, doc_id, job_try=1)
    assert 4 <= retry.value.delay_s <= 6
    doc = await _doc(sessionmaker, doc_id)
    assert doc.status == DocumentStatus.PENDING
    assert doc.error is not None and "attempt 1 failed" in doc.error

    assert await run_ingest_job(ingest_ctx, doc_id, job_try=2) == Outcome.READY
    doc = await _doc(sessionmaker, doc_id)
    assert (doc.status, doc.error, doc.attempts) == (DocumentStatus.READY, None, 2)


async def test_retries_are_bounded_then_dead_lettered(
    client: httpx.AsyncClient,
    new_org: NewOrg,
    ingest_ctx: IngestContext,
    sessionmaker: async_sessionmaker[AsyncSession],
    settings: Settings,
    pdf: bytes,
) -> None:
    org = await new_org()
    doc_id = uuid.UUID((await _upload(client, org, pdf)).json()["id"])
    ingest_ctx.embedder = FlakyEmbedder(failures=99)

    for attempt in range(1, settings.ingest_max_tries):
        with pytest.raises(RetryLaterError):
            await run_ingest_job(ingest_ctx, doc_id, job_try=attempt)
    assert (
        await run_ingest_job(ingest_ctx, doc_id, job_try=settings.ingest_max_tries)
        == Outcome.FAILED
    )

    doc = await _doc(sessionmaker, doc_id)
    assert doc.status == DocumentStatus.FAILED
    assert doc.error is not None and doc.error.startswith(
        f"gave up after {settings.ingest_max_tries} attempts"
    )


async def test_retry_endpoint_requeues_dead_letters_only(
    client: httpx.AsyncClient,
    new_org: NewOrg,
    ingest_ctx: IngestContext,
    queue: RecordingQueue,
) -> None:
    org = await new_org()
    h = {"X-Org-ID": str(org)}
    doc_id = (await _upload(client, org, image_only_pdf(random.Random(2)))).json()["id"]

    assert (await client.post(f"/v1/documents/{doc_id}/retry", headers=h)).status_code == 409

    await run_ingest_job(ingest_ctx, uuid.UUID(doc_id), job_try=1)
    resp = await client.post(f"/v1/documents/{doc_id}/retry", headers=h)
    assert resp.status_code == 202
    assert (resp.json()["status"], resp.json()["attempts"], resp.json()["error"]) == (
        "pending",
        0,
        None,
    )
    assert list(queue.jobs.values()).count(uuid.UUID(doc_id)) == 2


# --- reconciler -----------------------------------------------------------------


async def test_reconciler_recovers_lost_jobs_and_gives_up_eventually(
    client: httpx.AsyncClient,
    new_org: NewOrg,
    ingest_ctx: IngestContext,
    queue: RecordingQueue,
    sessionmaker: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    org = await new_org()
    rng = random.Random(9)
    lost, alive, exhausted, fresh = [
        uuid.UUID((await _upload(client, org, report_pdf(rng, sections=1))).json()["id"])
        for _ in range(4)
    ]
    old = datetime.now(UTC) - timedelta(hours=1)
    async with sessionmaker() as s, s.begin():
        for d in (lost, alive, exhausted):
            await s.execute(update(Document).where(Document.id == d).values(updated_at=old))
        await s.execute(
            update(Document)
            .where(Document.id == exhausted)
            # One statement: any UPDATE bumps updated_at unless it sets it explicitly.
            .values(attempts=settings.ingest_max_tries, updated_at=old)
        )
    alive_job = (await _doc(sessionmaker, alive)).job_id
    queue.active = {alive_job} if alive_job else set()
    jobs_before = dict(queue.jobs)

    await reconcile(ingest_ctx, limit=10_000)

    new_jobs = {j: d for j, d in queue.jobs.items() if j not in jobs_before}
    assert lost in new_jobs.values()
    assert alive not in new_jobs.values()
    assert fresh not in new_jobs.values()  # pending, but not stale yet
    assert (await _doc(sessionmaker, exhausted)).status == DocumentStatus.FAILED
    assert (await _doc(sessionmaker, lost)).job_id in new_jobs


async def test_upload_survives_queue_outage_and_reconciler_recovers(
    client: httpx.AsyncClient,
    new_org: NewOrg,
    ingest_ctx: IngestContext,
    queue: RecordingQueue,
    sessionmaker: async_sessionmaker[AsyncSession],
    pdf: bytes,
) -> None:
    org = await new_org()
    queue.fail = True
    resp = await _upload(client, org, pdf)
    assert resp.status_code == 202  # accepted: the document is safely in Postgres + S3
    doc_id = uuid.UUID(resp.json()["id"])
    assert doc_id not in queue.jobs.values()

    queue.fail = False
    async with sessionmaker() as s, s.begin():
        await s.execute(
            update(Document)
            .where(Document.id == doc_id)
            .values(updated_at=datetime.now(UTC) - timedelta(hours=1))
        )
    await reconcile(ingest_ctx, limit=10_000)
    assert doc_id in queue.jobs.values()


# --- real arq worker -------------------------------------------------------------


async def test_arq_worker_end_to_end(
    settings: Settings,
    store: S3ObjectStore,
    new_org: NewOrg,
    ingest_ctx: IngestContext,
    sessionmaker: async_sessionmaker[AsyncSession],
    pdf: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not hasattr(signal, "SIGUSR1"):  # Windows: arq's Worker.close() signals itself with it
        monkeypatch.setattr(signal, "SIGUSR1", signal.SIGTERM, raising=False)
    redis = ArqRedis.from_url(settings.redis_url.get_secret_value())
    queue_name = f"{settings.ingest_queue_name}:e2e"
    app = create_app(settings)
    app.state.store = store
    app.state.queue = ArqIngestQueue(redis, queue_name)
    org = await new_org()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c,
    ):
        doc_id = (await _upload(c, org, pdf)).json()["id"]

    worker = Worker(
        functions=[func(ingest_document_job, name=INGEST_FUNCTION)],
        redis_pool=redis,
        queue_name=queue_name,
        burst=True,
        poll_delay=0.1,
        ctx={"ingest": ingest_ctx},
        handle_signals=False,
    )
    try:
        await asyncio.wait_for(worker.async_run(), timeout=60)
    finally:
        await worker.close()
        await redis.aclose()

    assert worker.jobs_complete == 1
    assert (await _doc(sessionmaker, doc_id)).status == DocumentStatus.READY


# --- storage ----------------------------------------------------------------------


async def test_s3_multipart_streaming_round_trip(settings: Settings) -> None:
    async with S3ObjectStore.connect(settings) as raw:
        store = S3ObjectStore(raw._s3, settings.s3_bucket, part_size=5 * 1024 * 1024)
        data = random.Random(0).randbytes(11 * 1024 * 1024 + 123)

        async def chunks() -> AsyncIterator[bytes]:
            for i in range(0, len(data), 1 << 20):
                yield data[i : i + (1 << 20)]

        key = f"tests/{uuid.uuid4()}.bin"
        res = await store.put_stream(
            key, chunks(), max_bytes=len(data), content_type="application/octet-stream"
        )
        assert res.size == len(data)
        assert await store.get(key) == data
        await store.delete(key)
