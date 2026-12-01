"""Embedding providers.

The stored ``model_version`` pins exactly which weights produced a vector
(``nomic-embed-text@0a109f422b47``), so a model upgrade can re-embed only
the chunks that are out of date.
"""

import asyncio
import contextlib
import hashlib
import logging
import math
import struct
from collections.abc import Sequence
from typing import Protocol

import httpx

from nexus.core.config import Settings

log = logging.getLogger(__name__)


class EmbeddingError(Exception):
    """Embedding failed in a way that may succeed on retry (service down, timeout, 5xx)."""


class EmbeddingConfigError(Exception):
    """Misconfiguration that retrying can't fix (model missing, wrong dimension)."""


class Embedder(Protocol):
    @property
    def model_version(self) -> str: ...

    async def ensure_version(self) -> str:
        """Resolve (once) and return the versioned model name."""
        ...

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...

    async def embed_query(self, text: str) -> list[float]: ...


class OllamaEmbedder:
    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        model: str,
        dim: int,
        batch_size: int = 32,
        document_prefix: str = "",
        query_prefix: str = "",
    ) -> None:
        self._client = client
        self._model = model
        self._dim = dim
        self._batch_size = batch_size
        self._doc_prefix = document_prefix
        self._query_prefix = query_prefix
        self._version: str | None = None

    @property
    def model_version(self) -> str:
        if self._version is None:
            raise RuntimeError("call resolve_version() first")
        return self._version

    async def resolve_version(self) -> str:
        """Look up the model's digest; fail loudly if it isn't pulled."""
        try:
            resp = await self._client.get("/api/tags")
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise EmbeddingError(f"Ollama unreachable: {exc}") from exc
        wanted = self._model if ":" in self._model else f"{self._model}:latest"
        for m in resp.json().get("models", []):
            if m.get("name") == wanted or m.get("model") == wanted:
                self._version = f"{self._model}@{str(m.get('digest', 'unknown'))[:12]}"
                return self._version
        raise EmbeddingConfigError(
            f"embedding model {self._model!r} is not pulled in Ollama (run `make pull-models`)"
        )

    async def ensure_version(self) -> str:
        return self._version if self._version is not None else await self.resolve_version()

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), self._batch_size):
            batch = [self._doc_prefix + t for t in texts[i : i + self._batch_size]]
            out.extend(await self._embed(batch))
        return out

    async def embed_query(self, text: str) -> list[float]:
        return (await self._embed([self._query_prefix + text]))[0]

    async def _embed(self, inputs: list[str]) -> list[list[float]]:
        try:
            resp = await self._client.post(
                "/api/embed", json={"model": self._model, "input": inputs, "truncate": True}
            )
        except httpx.HTTPError as exc:
            raise EmbeddingError(f"Ollama request failed: {exc!r}") from exc
        if resp.status_code == httpx.codes.NOT_FOUND:
            raise EmbeddingConfigError(f"Ollama: model {self._model!r} not found")
        if resp.is_error:
            raise EmbeddingError(f"Ollama returned {resp.status_code}: {resp.text[:200]}")
        vectors: list[list[float]] = resp.json().get("embeddings", [])
        if len(vectors) != len(inputs):
            raise EmbeddingError(f"Ollama returned {len(vectors)} vectors for {len(inputs)} inputs")
        if any(len(v) != self._dim for v in vectors):
            raise EmbeddingConfigError(
                f"{self._model} returned {len(vectors[0])}-d vectors; expected {self._dim}"
                " (NEXUS_EMBEDDING_DIM and the chunks.embedding column must match)"
            )
        return vectors


class FakeEmbedder:
    """Deterministic, dependency-free vectors for tests and pipeline benchmarks.

    Same text → same unit vector; different texts → unrelated vectors. Useless
    for retrieval quality, which is the point: it isolates pipeline behaviour.
    """

    def __init__(self, dim: int = 768, *, delay_s: float = 0.0) -> None:
        self._dim = dim
        self._delay_s = delay_s  # simulate a slow model (crash/timeout testing)
        self.calls = 0

    @property
    def model_version(self) -> str:
        return "fake@1"

    async def ensure_version(self) -> str:
        return self.model_version

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls += 1
        if self._delay_s:
            await asyncio.sleep(self._delay_s)
        return [self._vector(t) for t in texts]

    async def embed_query(self, text: str) -> list[float]:
        return self._vector(text)

    def _vector(self, text: str) -> list[float]:
        raw = b""
        counter = 0
        while len(raw) < self._dim * 4:
            raw += hashlib.sha256(f"{counter}:{text}".encode()).digest()
            counter += 1
        ints = struct.unpack(f"<{self._dim}i", raw[: self._dim * 4])
        norm = math.sqrt(sum(x * x for x in ints)) or 1.0
        return [x / norm for x in ints]


async def open_embedder(
    settings: Settings, stack: contextlib.AsyncExitStack, *, wait_s: float = 0
) -> Embedder:
    """Build the configured embedder. With ``wait_s``, block until the model is
    resolvable (the worker); without, resolve lazily on first use (the API)."""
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
    deadline = asyncio.get_running_loop().time() + wait_s
    while wait_s:
        try:
            version = await embedder.resolve_version()
            log.info("embedding model resolved", extra={"model_version": version})
            break
        except EmbeddingError as exc:
            if asyncio.get_running_loop().time() > deadline:
                raise
            log.info("waiting for Ollama", extra={"error": str(exc)})
            await asyncio.sleep(2)
    return embedder
