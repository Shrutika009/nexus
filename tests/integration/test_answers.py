"""Answering against real Postgres: citations resolve, and tenants stay separate."""

import json
import uuid

import httpx
import pytest
from fastapi import FastAPI

from nexus.devtools.pdfgen import PdfWriter
from nexus.generation.provider import FakeLLM
from nexus.ingest.pipeline import IngestContext, Outcome, ingest_document
from tests.integration.conftest import NewOrg

pytestmark = pytest.mark.integration


def _pdf(topic: str, secret: str) -> bytes:
    w = PdfWriter()
    w.heading(f"{topic} Handbook", 1)
    w.heading("Overview", 2)
    w.paragraph(f"This handbook explains the {topic} process. The codeword is {secret}.")
    return w.to_bytes()


async def _ingest(
    client: httpx.AsyncClient, ctx: IngestContext, org: uuid.UUID, topic: str, secret: str
) -> uuid.UUID:
    resp = await client.post(
        "/v1/documents",
        params={"filename": f"{topic}.pdf"},
        content=_pdf(topic, secret),
        headers={"Content-Type": "application/pdf", "X-Org-ID": str(org)},
    )
    doc_id = uuid.UUID(resp.json()["id"])
    assert await ingest_document(ctx, doc_id) == Outcome.READY
    return doc_id


async def _ask(
    client: httpx.AsyncClient, org: uuid.UUID, question: str, path: str = "/v1/answers"
) -> httpx.Response:
    return await client.post(path, json={"question": question}, headers={"X-Org-ID": str(org)})


def _events(body: str) -> list[tuple[str, dict[str, object]]]:
    out = []
    for block in body.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        out.append((lines["event"], json.loads(lines["data"])))
    return out


async def test_an_answers_citation_resolves_to_a_real_chunk_of_a_real_document(
    client: httpx.AsyncClient, ingest_ctx: IngestContext, new_org: NewOrg
) -> None:
    org = await new_org()
    doc_id = await _ingest(client, ingest_ctx, org, "onboarding", "ALBATROSS")

    body = (await _ask(client, org, "What is the onboarding codeword?")).json()

    assert body["cited"] == [1]
    source = next(s for s in body["sources"] if s["index"] == 1)
    assert source["document_id"] == str(doc_id)
    assert source["page_start"] >= 1
    # The cited chunk is fetchable, which is what makes the citation clickable.
    chunks = await client.get(f"/v1/documents/{doc_id}/chunks", headers={"X-Org-ID": str(org)})
    assert source["chunk_id"] in {c["id"] for c in chunks.json()}


async def test_answering_never_cites_another_orgs_document(
    client: httpx.AsyncClient, ingest_ctx: IngestContext, new_org: NewOrg
) -> None:
    mine, theirs = await new_org(), await new_org()
    await _ingest(client, ingest_ctx, theirs, "payroll", "ZEPPELIN")

    body = (await _ask(client, mine, "What is the payroll codeword?")).json()

    assert body["sources"] == []
    assert body["abstained"] is True
    assert "ZEPPELIN" not in json.dumps(body)


async def test_an_org_with_no_documents_abstains_without_calling_the_model(
    client: httpx.AsyncClient, new_org: NewOrg, llm: FakeLLM
) -> None:
    body = (await _ask(client, await new_org(), "Anything at all?")).json()

    assert body["abstained"] is True
    assert llm.calls == []


async def test_the_streaming_path_returns_the_same_answer_as_the_json_path(
    client: httpx.AsyncClient, ingest_ctx: IngestContext, new_org: NewOrg
) -> None:
    org = await new_org()
    await _ingest(client, ingest_ctx, org, "security", "PELICAN")
    question = "What is the security codeword?"

    once = (await _ask(client, org, question)).json()
    streamed = _events((await _ask(client, org, question, "/v1/answers/stream")).text)

    names = [name for name, _ in streamed]
    assert names[0] == "meta"
    assert names[-1] == "done"
    done = streamed[-1][1]
    assert done["answer"] == once["answer"]
    assert done["cited"] == once["cited"]
    text = "".join(str(p["text"]) for name, p in streamed if name == "delta")
    assert text == once["answer"]


async def test_a_question_restricted_to_one_document_ignores_the_others(
    client: httpx.AsyncClient, ingest_ctx: IngestContext, new_org: NewOrg
) -> None:
    org = await new_org()
    wanted = await _ingest(client, ingest_ctx, org, "travel", "MERIDIAN")
    await _ingest(client, ingest_ctx, org, "expenses", "TANGERINE")

    resp = await client.post(
        "/v1/answers",
        json={"question": "What is the codeword?", "document_ids": [str(wanted)]},
        headers={"X-Org-ID": str(org)},
    )

    assert {s["document_id"] for s in resp.json()["sources"]} == {str(wanted)}


async def test_a_citation_to_a_source_that_was_never_offered_is_removed(
    client: httpx.AsyncClient, ingest_ctx: IngestContext, new_org: NewOrg, app: FastAPI
) -> None:
    org = await new_org()
    await _ingest(client, ingest_ctx, org, "fleet", "CARAVAN")
    # One real source is offered; the model invents a ninth.
    app.state.llm = FakeLLM(["The codeword is CARAVAN [1], as confirmed elsewhere [9]."])

    body = (await _ask(client, org, "What is the fleet codeword?")).json()

    assert "[9]" not in body["answer"]
    assert body["cited"] == [1]
    assert any("[9]" in w for w in body["warnings"])
