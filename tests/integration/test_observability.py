"""Metrics and caching against the real stack (ADR 0011)."""

import re
import uuid

import httpx
import pytest

from nexus.ingest.pipeline import IngestContext
from tests.integration.conftest import NewOrg
from tests.integration.test_search import _docs, _ingest, _pdf, _search

pytestmark = pytest.mark.integration


async def test_metrics_label_routes_by_template_never_by_id(
    client: httpx.AsyncClient, new_org: NewOrg
) -> None:
    org = await new_org()
    missing = uuid.uuid4()
    await client.get(f"/v1/documents/{missing}", headers={"X-Org-ID": str(org)})

    body = (await client.get("/metrics")).text

    assert re.search(
        r'nexus_http_requests_total\{method="GET",route="/v1/documents/\{document_id\}",'
        r'status="4xx"\} [1-9]',
        body,
    )
    # Neither the document id nor the org id ever becomes a label value.
    assert str(missing) not in body
    assert str(org) not in body


async def test_search_reports_stage_timings_and_cache_traffic(
    client: httpx.AsyncClient, ingest_ctx: IngestContext, new_org: NewOrg
) -> None:
    org = await new_org()
    await _ingest(client, ingest_ctx, org, _pdf("harbour", "KESTREL"), "harbour.pdf")
    await _search(client, org, "harbour codeword")

    body = (await client.get("/metrics")).text

    for stage in ("retrieval_embed", "retrieval_dense", "retrieval_sparse", "retrieval_total"):
        assert f'nexus_stage_duration_seconds_count{{stage="{stage}"}}' in body
    assert 'nexus_cache_requests_total{cache="retrieval",result="miss"}' in body
    assert 'nexus_searches_total{degraded="false",mode="hybrid"}' in body


async def test_a_repeated_search_is_served_from_the_cache_until_the_org_changes(
    client: httpx.AsyncClient, ingest_ctx: IngestContext, new_org: NewOrg
) -> None:
    org = await new_org()
    first_doc = await _ingest(client, ingest_ctx, org, _pdf("harbour", "KESTREL"), "a.pdf")
    query = "harbour escalation duty manager"

    cold = (await _search(client, org, query)).json()
    warm = (await _search(client, org, query)).json()

    assert "cache" not in cold["timings_ms"]
    assert "cache" in warm["timings_ms"]
    assert [h["chunk_id"] for h in warm["hits"]] == [h["chunk_id"] for h in cold["hits"]]

    # A new document in the org invalidates its cached results...
    second_doc = await _ingest(client, ingest_ctx, org, _pdf("harbour", "OSPREY"), "b.pdf")
    after = (await _search(client, org, query)).json()
    assert "cache" not in after["timings_ms"]
    assert _docs(after["hits"]) == {str(first_doc), str(second_doc)}


async def test_the_cache_is_scoped_to_one_organization(
    client: httpx.AsyncClient, ingest_ctx: IngestContext, new_org: NewOrg
) -> None:
    mine, theirs = await new_org(), await new_org()
    await _ingest(client, ingest_ctx, theirs, _pdf("payroll", "ZEPPELIN"), "p.pdf")
    query = "payroll codeword ZEPPELIN"

    await _search(client, theirs, query)  # warms *their* cache
    resp = (await _search(client, mine, query)).json()

    assert resp["hits"] == []
    assert "cache" not in resp["timings_ms"]
