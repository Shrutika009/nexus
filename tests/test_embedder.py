import json
import math

import httpx
import pytest

from nexus.ingest.embedder import (
    EmbeddingConfigError,
    EmbeddingError,
    FakeEmbedder,
    OllamaEmbedder,
)

DIM = 4


def _ollama(handler: httpx.MockTransport, *, batch_size: int = 2) -> OllamaEmbedder:
    client = httpx.AsyncClient(transport=handler, base_url="http://ollama")
    return OllamaEmbedder(
        client,
        model="nomic-embed-text",
        dim=DIM,
        batch_size=batch_size,
        document_prefix="search_document: ",
        query_prefix="search_query: ",
    )


async def test_batches_and_prefixes_inputs() -> None:
    seen: list[list[str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen.append(body["input"])
        return httpx.Response(200, json={"embeddings": [[0.1] * DIM for _ in body["input"]]})

    emb = _ollama(httpx.MockTransport(handler), batch_size=2)
    vectors = await emb.embed_documents(["a", "b", "c"])

    assert len(vectors) == 3
    assert seen == [["search_document: a", "search_document: b"], ["search_document: c"]]
    await emb.embed_query("q")
    assert seen[-1] == ["search_query: q"]


async def test_resolves_versioned_model_name() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/api/tags"
        return httpx.Response(
            200,
            json={"models": [{"name": "nomic-embed-text:latest", "digest": "0a109f422b47e3a3"}]},
        )

    emb = _ollama(httpx.MockTransport(handler))
    assert await emb.resolve_version() == "nomic-embed-text@0a109f422b47"
    assert emb.model_version == "nomic-embed-text@0a109f422b47"


async def test_missing_model_is_a_config_error() -> None:
    emb = _ollama(httpx.MockTransport(lambda r: httpx.Response(200, json={"models": []})))
    with pytest.raises(EmbeddingConfigError, match="make pull-models"):
        await emb.resolve_version()


async def test_wrong_dimension_is_a_config_error() -> None:
    emb = _ollama(httpx.MockTransport(lambda r: httpx.Response(200, json={"embeddings": [[1.0]]})))
    with pytest.raises(EmbeddingConfigError, match="expected 4"):
        await emb.embed_documents(["a"])


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503, text="loading model"),
        httpx.Response(200, json={"embeddings": []}),  # count mismatch
    ],
)
async def test_server_errors_are_transient(response: httpx.Response) -> None:
    emb = _ollama(httpx.MockTransport(lambda r: response))
    with pytest.raises(EmbeddingError):
        await emb.embed_documents(["a"])


async def test_connection_errors_are_transient() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=req)

    with pytest.raises(EmbeddingError):
        await _ollama(httpx.MockTransport(handler)).embed_documents(["a"])


async def test_fake_embedder_is_deterministic_unit_vectors() -> None:
    fake = FakeEmbedder(dim=16)
    a1, a2, b = await fake.embed_documents(["alpha", "alpha", "beta"])
    assert a1 == a2
    assert a1 != b
    assert math.isclose(sum(x * x for x in a1), 1.0, rel_tol=1e-9)
