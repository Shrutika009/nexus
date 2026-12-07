"""Caches in isolation: hits, misses, invalidation, and never failing a request."""

import uuid
from typing import Any

import pytest

from nexus.cache import CachedRanking, CachingEmbedder, RetrievalCache, retrieval_fingerprint
from nexus.ingest.embedder import FakeEmbedder


class FakeRedis:
    def __init__(self, *, broken: bool = False) -> None:
        self.data: dict[str, bytes] = {}
        self.broken = broken
        self.ttls: dict[str, int | None] = {}

    def _check(self) -> None:
        if self.broken:
            raise ConnectionError("redis down")

    async def get(self, key: str) -> bytes | None:
        self._check()
        return self.data.get(key)

    async def set(self, key: str, value: bytes | str, ex: int | None = None) -> None:
        self._check()
        self.data[key] = value.encode() if isinstance(value, str) else value
        self.ttls[key] = ex

    async def incr(self, key: str) -> int:
        self._check()
        n = int(self.data.get(key, b"0")) + 1
        self.data[key] = str(n).encode()
        return n


class CountingEmbedder(FakeEmbedder):
    def __init__(self) -> None:
        super().__init__(8)
        self.query_calls = 0

    async def embed_query(self, text: str) -> list[float]:
        self.query_calls += 1
        return await super().embed_query(text)


def _cache(redis: FakeRedis, inner: CountingEmbedder) -> CachingEmbedder:
    r: Any = redis
    return CachingEmbedder(inner, r, ttl_s=60)


async def test_query_embeddings_are_cached_exactly() -> None:
    inner, redis = CountingEmbedder(), FakeRedis()
    cached = _cache(redis, inner)

    first = await cached.embed_query("notice period")
    second = await cached.embed_query("notice period")

    assert inner.query_calls == 1
    assert second == pytest.approx(first, abs=1e-6)  # float32 round trip
    assert list(redis.ttls.values()) == [60]
    await cached.embed_query("a different question")
    assert inner.query_calls == 2


async def test_a_redis_outage_falls_back_to_the_model() -> None:
    inner = CountingEmbedder()
    cached = _cache(FakeRedis(broken=True), inner)

    assert len(await cached.embed_query("anything")) == 8
    assert inner.query_calls == 1


async def test_retrieval_entries_are_invalidated_per_org() -> None:
    redis: Any = FakeRedis()
    cache = RetrievalCache(redis, ttl_s=60)
    mine, theirs = uuid.uuid4(), uuid.uuid4()
    fp = retrieval_fingerprint(query="q", k=5)
    value = CachedRanking(ranked=[(uuid.uuid4(), 0.5, 1, None)], top_similarity=0.8)

    await cache.put(mine, fp, value)
    await cache.put(theirs, fp, value)
    assert await cache.get(mine, fp) == value

    await cache.invalidate(mine)

    assert await cache.get(mine, fp) is None
    assert await cache.get(theirs, fp) == value  # other tenants keep theirs


async def test_retrieval_cache_outage_is_a_miss_not_an_error() -> None:
    redis: Any = FakeRedis(broken=True)
    cache = RetrievalCache(redis, ttl_s=60)
    fp = retrieval_fingerprint(query="q")
    await cache.put(uuid.uuid4(), fp, CachedRanking(ranked=[], top_similarity=None))
    await cache.invalidate(uuid.uuid4())
    assert await cache.get(uuid.uuid4(), fp) is None


def test_fingerprint_covers_every_input() -> None:
    base = {"query": "q", "k": 5, "mode": "hybrid", "documents": [], "model": "m@1"}
    fps = {retrieval_fingerprint(**base)}
    for key, other in [("query", "q2"), ("k", 6), ("mode", "dense"), ("documents", ["d"]),
                       ("model", "m@2")]:  # fmt: skip
        fps.add(retrieval_fingerprint(**{**base, key: other}))
    assert len(fps) == 6
    assert retrieval_fingerprint(**base) == retrieval_fingerprint(**dict(reversed(base.items())))
