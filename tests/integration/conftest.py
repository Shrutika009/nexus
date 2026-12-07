"""Fixtures for tests against real Postgres, Redis and S3-compatible storage.

Each test session uses its own queue name, so a running dev worker never picks
up test jobs, and each test creates its own organizations, so tests don't see
each other's data.
"""

import secrets
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nexus.cache import RetrievalCache
from nexus.core.config import Settings, get_settings
from nexus.db.models import Organization
from nexus.db.session import create_engine, create_sessionmaker
from nexus.generation.provider import FakeLLM
from nexus.ingest.embedder import FakeEmbedder
from nexus.ingest.pipeline import IngestContext
from nexus.ingest.queue import RecordingQueue
from nexus.main import create_app
from nexus.storage import S3ObjectStore

QUEUE = f"nexus:ingest:test-{secrets.token_hex(4)}"


@pytest.fixture
def settings() -> Settings:
    return get_settings().model_copy(
        update={
            "ingest_queue_name": QUEUE,
            "embedding_provider": "fake",
            "s3_create_bucket": True,
            "max_upload_bytes": 5 * 1024 * 1024,
            "reconcile_pending_after_s": 60,
            "ingest_max_tries": 3,
            # Tenant resolution has its own suite (test_auth.py); the rest of
            # the integration tests name their org directly.
            "dev_org_header": True,
            # Fake embeddings are random directions, so cosine similarity
            # carries no meaning: the confidence gate has nothing to work with.
            "answer_min_similarity": 0.0,
        }
    )


@pytest.fixture
async def engine(settings: Settings) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(settings)
    yield engine
    await engine.dispose()


@pytest.fixture
def sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return create_sessionmaker(engine)


@pytest.fixture
async def store(settings: Settings) -> AsyncIterator[S3ObjectStore]:
    async with S3ObjectStore.connect(settings) as s:
        await s.ensure_bucket()
        yield s


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Redis]:
    client = Redis.from_url(settings.redis_url.get_secret_value())
    yield client
    await client.aclose()


@pytest.fixture
def queue() -> RecordingQueue:
    return RecordingQueue()


@pytest.fixture
def ingest_ctx(
    engine: AsyncEngine,
    sessionmaker: async_sessionmaker[AsyncSession],
    store: S3ObjectStore,
    queue: RecordingQueue,
    settings: Settings,
    redis: Redis,
) -> IngestContext:
    return IngestContext(
        engine=engine,
        sessionmaker=sessionmaker,
        store=store,
        embedder=FakeEmbedder(settings.embedding_dim),
        queue=queue,
        settings=settings,
        # As in the worker: a newly ready document invalidates its org's cached results.
        retrieval_cache=RetrievalCache(redis, ttl_s=settings.retrieval_cache_ttl_s),
    )


NewOrg = Callable[[], Coroutine[Any, Any, uuid.UUID]]


@pytest.fixture
def new_org(sessionmaker: async_sessionmaker[AsyncSession]) -> NewOrg:
    async def make() -> uuid.UUID:
        async with sessionmaker() as s:
            org = Organization(name=f"test-{secrets.token_hex(3)}")
            s.add(org)
            await s.commit()
            return org.id

    return make


@pytest.fixture
def llm() -> FakeLLM:
    """A scripted model: these tests check plumbing and isolation, not answer quality."""
    return FakeLLM(["The codeword appears in the handbook [1]."])


@pytest.fixture
async def app(
    settings: Settings, store: S3ObjectStore, queue: RecordingQueue, llm: FakeLLM
) -> FastAPI:
    app = create_app(settings)
    app.state.store = store
    app.state.queue = queue
    app.state.llm = llm
    return app


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c,
    ):
        yield c
