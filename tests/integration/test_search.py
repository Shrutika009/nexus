"""Search against real Postgres (pgvector + full-text), including tenant isolation."""

import uuid
from collections.abc import Sequence

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.db.models import Chunk
from nexus.devtools.pdfgen import PdfWriter
from nexus.ingest.embedder import EmbeddingError, FakeEmbedder
from nexus.ingest.pipeline import IngestContext, Outcome, ingest_document
from nexus.retrieval.search import Mode, search
from tests.integration.conftest import NewOrg

pytestmark = pytest.mark.integration


def _pdf(topic: str, secret: str) -> bytes:
    w = PdfWriter()
    w.heading(f"{topic} Handbook", 1)
    w.heading("Overview", 2)
    w.paragraph(f"This handbook explains the {topic} process. The codeword is {secret}.")
    w.heading("Escalation", 2)
    w.paragraph(f"Escalate {topic} problems to the duty manager within four hours.")
    return w.to_bytes()


async def _ingest(
    client: httpx.AsyncClient, ctx: IngestContext, org: uuid.UUID, data: bytes, name: str
) -> uuid.UUID:
    resp = await client.post(
        "/v1/documents",
        params={"filename": name},
        content=data,
        headers={"Content-Type": "application/pdf", "X-Org-ID": str(org)},
    )
    doc_id = uuid.UUID(resp.json()["id"])
    assert await ingest_document(ctx, doc_id) == Outcome.READY
    return doc_id


async def _search(
    client: httpx.AsyncClient, org: uuid.UUID, query: str, **kw: object
) -> httpx.Response:
    return await client.post(
        "/v1/search", json={"query": query, **kw}, headers={"X-Org-ID": str(org)}
    )


def _docs(hits: Sequence[dict[str, object]]) -> set[str]:
    return {str(h["document_id"]) for h in hits}


@pytest.mark.parametrize("mode", ["hybrid", "dense", "sparse"])
async def test_search_never_returns_another_orgs_chunks(
    client: httpx.AsyncClient, ingest_ctx: IngestContext, new_org: NewOrg, mode: str
) -> None:
    a, b = await new_org(), await new_org()
    doc_a = await _ingest(client, ingest_ctx, a, _pdf("payroll", "BLUEFALCON"), "a.pdf")
    doc_b = await _ingest(client, ingest_ctx, b, _pdf("payroll", "REDWOLF"), "b.pdf")

    # Org A searches for org B's codeword: nothing from B may come back.
    resp = await _search(client, a, "What is the REDWOLF codeword?", mode=mode, k=50)
    assert resp.status_code == 200, resp.text
    hits = resp.json()["hits"]
    assert str(doc_b) not in _docs(hits)
    assert _docs(hits) <= {str(doc_a)}
    assert all("REDWOLF" not in h["text"] for h in hits)


async def test_keyword_search_finds_exact_terms_with_citation_fields(
    client: httpx.AsyncClient, ingest_ctx: IngestContext, new_org: NewOrg
) -> None:
    org = await new_org()
    doc = await _ingest(client, ingest_ctx, org, _pdf("expenses", "GREENOWL"), "exp.pdf")

    resp = await _search(client, org, "GREENOWL", mode="sparse", k=3)
    body = resp.json()
    top = body["hits"][0]
    assert body["mode"] == "sparse"
    assert top["document_id"] == str(doc)
    assert "GREENOWL" in top["text"]
    assert top["filename"] == "exp.pdf"
    assert top["page_start"] == 1
    assert top["sparse_rank"] == 1
    assert top["dense_rank"] is None
    assert "Overview" in top["heading_path"]


async def test_hybrid_reports_both_ranks(
    client: httpx.AsyncClient, ingest_ctx: IngestContext, new_org: NewOrg
) -> None:
    org = await new_org()
    await _ingest(client, ingest_ctx, org, _pdf("travel", "SILVERFOX"), "t.pdf")
    body = (await _search(client, org, "SILVERFOX travel", k=5)).json()
    assert body["mode"] == "hybrid"
    assert body["degraded"] is None
    assert any(h["dense_rank"] and h["sparse_rank"] for h in body["hits"])
    assert {"embed", "dense", "sparse", "total"} <= body["timings_ms"].keys()


async def test_document_filter_restricts_results(
    client: httpx.AsyncClient, ingest_ctx: IngestContext, new_org: NewOrg
) -> None:
    org = await new_org()
    d1 = await _ingest(client, ingest_ctx, org, _pdf("security", "ONE"), "1.pdf")
    await _ingest(client, ingest_ctx, org, _pdf("security", "TWO"), "2.pdf")
    for mode in ("hybrid", "dense", "sparse"):
        body = (
            await _search(client, org, "security handbook", mode=mode, document_ids=[str(d1)])
        ).json()
        assert _docs(body["hits"]) == {str(d1)}, mode


async def test_dense_search_ignores_vectors_from_other_embedding_models(
    client: httpx.AsyncClient,
    ingest_ctx: IngestContext,
    new_org: NewOrg,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    org = await new_org()
    doc = await _ingest(client, ingest_ctx, org, _pdf("legal", "X"), "l.pdf")
    async with sessionmaker() as s, s.begin():
        await s.execute(
            update(Chunk).where(Chunk.document_id == doc).values(embedding_model="old-model@1")
        )
    body = (await _search(client, org, "legal handbook", mode="dense")).json()
    assert body["hits"] == []  # incomparable vectors are never mixed


class BrokenEmbedder(FakeEmbedder):
    async def embed_query(self, text: str) -> list[float]:
        raise EmbeddingError("Ollama unreachable")


async def test_hybrid_degrades_to_keyword_when_embeddings_are_down(
    app: FastAPI, client: httpx.AsyncClient, ingest_ctx: IngestContext, new_org: NewOrg
) -> None:
    org = await new_org()
    await _ingest(client, ingest_ctx, org, _pdf("audit", "BLACKCAT"), "a.pdf")
    app.state.embedder = BrokenEmbedder()

    hybrid = (await _search(client, org, "BLACKCAT")).json()
    assert hybrid["degraded"] is not None
    assert hybrid["hits"]
    assert all(h["dense_rank"] is None for h in hybrid["hits"])

    dense = await _search(client, org, "BLACKCAT", mode="dense")
    assert dense.status_code == 503


async def test_search_direct_call_with_stopword_only_query(
    ingest_ctx: IngestContext,
    new_org: NewOrg,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    org = await new_org()
    async with sessionmaker() as s:
        res = await search(s, ingest_ctx.embedder, org, "the and of", mode=Mode.SPARSE)
    assert res.hits == []


@pytest.mark.parametrize(
    "body",
    [
        {"query": ""},
        {"query": "x", "k": 0},
        {"query": "x", "k": 51},
        {"query": "x", "mode": "bm25"},
    ],
)
async def test_search_validates_input(
    client: httpx.AsyncClient, new_org: NewOrg, body: dict[str, object]
) -> None:
    org = await new_org()
    resp = await client.post("/v1/search", json=body, headers={"X-Org-ID": str(org)})
    assert resp.status_code == 422


async def test_search_requires_org(client: httpx.AsyncClient) -> None:
    assert (await client.post("/v1/search", json={"query": "x"})).status_code == 401
