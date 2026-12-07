"""Redis caches for the two repeated costs of a query (ADR 0011).

**Query embeddings.** Embedding a question costs a model call (tens to hundreds
of milliseconds on CPU). The vector depends only on the model version and the
text, so it is cached under exactly that key. It holds nothing tenant-specific.

**Retrieval results.** A repeated question in the same organization returns
the same ranked chunk ids until that organization's documents change. Keys are
scoped to the org and to the org's *generation*, a counter the worker bumps
whenever one of the org's documents becomes ready or fails. Bumping makes every
older entry for that org unreachable at once (no scan, no delete). Entries also
expire after ``NEXUS_RETRIEVAL_CACHE_TTL_S``, which bounds staleness if a bump
is ever lost.

Only chunk ids and ranks are cached, never text. Hits are still loaded from
Postgres with the tenant filter and row-level security, so a cache entry can
never surface a chunk the caller couldn't read anyway.

Both caches are best-effort: if Redis is down or slow, lookups count as errors
and the request goes on without them. A cache must never fail a search.
"""

import array
import hashlib
import json
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis

from nexus.ingest.embedder import Embedder
from nexus.observability.metrics import CACHE_REQUESTS

log = logging.getLogger(__name__)

_PREFIX = "nexus:v1"


def _digest(*parts: str) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(p.encode())
        h.update(b"\x00")
    return h.hexdigest()


class CachingEmbedder:
    """An :class:`Embedder` whose ``embed_query`` is cached in Redis.

    Documents are not cached: each chunk is embedded once per ingestion, so a
    cache would only cost memory.
    """

    def __init__(self, inner: Embedder, redis: Redis, *, ttl_s: int) -> None:
        self._inner = inner
        self._redis = redis
        self._ttl = ttl_s

    @property
    def model_version(self) -> str:
        return self._inner.model_version

    async def ensure_version(self) -> str:
        return await self._inner.ensure_version()

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return await self._inner.embed_documents(texts)

    async def embed_query(self, text: str) -> list[float]:
        version = await self._inner.ensure_version()
        key = f"{_PREFIX}:qemb:{_digest(version, text)}"
        try:
            raw = await self._redis.get(key)
        except Exception:
            log.debug("query-embedding cache unavailable", exc_info=True)
            CACHE_REQUESTS.labels("query_embedding", "error").inc()
            return await self._inner.embed_query(text)
        if raw is not None:
            CACHE_REQUESTS.labels("query_embedding", "hit").inc()
            return array.array("f", raw).tolist()
        CACHE_REQUESTS.labels("query_embedding", "miss").inc()
        vector = await self._inner.embed_query(text)
        try:
            await self._redis.set(key, array.array("f", vector).tobytes(), ex=self._ttl)
        except Exception:
            log.debug("could not store query embedding", exc_info=True)
        return vector


@dataclass(frozen=True, slots=True)
class CachedRanking:
    """What a retrieval produced, minus anything the database must re-check."""

    ranked: list[tuple[uuid.UUID, float, int | None, int | None]]
    top_similarity: float | None


class RetrievalCache:
    def __init__(self, redis: Redis, *, ttl_s: int) -> None:
        self._redis = redis
        self._ttl = ttl_s

    def _gen_key(self, org_id: uuid.UUID) -> str:
        return f"{_PREFIX}:retrieval:gen:{org_id}"

    async def _key(self, org_id: uuid.UUID, fingerprint: str) -> str:
        gen = await self._redis.get(self._gen_key(org_id))
        return f"{_PREFIX}:retrieval:{org_id}:{(gen or b'0').decode()}:{fingerprint}"

    async def get(self, org_id: uuid.UUID, fingerprint: str) -> CachedRanking | None:
        try:
            raw = await self._redis.get(await self._key(org_id, fingerprint))
        except Exception:
            log.debug("retrieval cache unavailable", exc_info=True)
            CACHE_REQUESTS.labels("retrieval", "error").inc()
            return None
        if raw is None:
            CACHE_REQUESTS.labels("retrieval", "miss").inc()
            return None
        CACHE_REQUESTS.labels("retrieval", "hit").inc()
        data = json.loads(raw)
        return CachedRanking(
            ranked=[(uuid.UUID(c), s, d, sp) for c, s, d, sp in data["ranked"]],
            top_similarity=data["top_similarity"],
        )

    async def put(self, org_id: uuid.UUID, fingerprint: str, value: CachedRanking) -> None:
        payload = json.dumps(
            {
                "ranked": [[str(c), s, d, sp] for c, s, d, sp in value.ranked],
                "top_similarity": value.top_similarity,
            }
        )
        try:
            await self._redis.set(await self._key(org_id, fingerprint), payload, ex=self._ttl)
        except Exception:
            log.debug("could not store retrieval result", exc_info=True)

    async def invalidate(self, org_id: uuid.UUID) -> None:
        """Make every cached retrieval for ``org_id`` unreachable."""
        try:
            await self._redis.incr(self._gen_key(org_id))
        except Exception:
            # Entries still expire after the TTL; that is the bound on staleness.
            log.warning("could not invalidate retrieval cache", exc_info=True)


def retrieval_fingerprint(**parts: Any) -> str:
    """A stable key for everything that changes a retrieval's result."""
    return _digest(json.dumps(parts, sort_keys=True, default=str))
