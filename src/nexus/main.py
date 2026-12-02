"""FastAPI application factory.

Run with ``uvicorn --factory nexus.main:create_app`` so settings are read at
startup, not at import time.
"""

import contextlib
import logging
from collections.abc import AsyncIterator

from arq.connections import ArqRedis
from fastapi import FastAPI
from sqlalchemy import text

from nexus import __version__
from nexus.api import admin, answers, auth, documents, health, search
from nexus.core.config import Settings, get_settings
from nexus.core.logging import configure_logging
from nexus.core.middleware import RequestContextMiddleware
from nexus.db.session import create_engine, create_sessionmaker
from nexus.generation.provider import open_llm
from nexus.ingest.embedder import open_embedder
from nexus.ingest.queue import ArqIngestQueue
from nexus.storage import S3ObjectStore

log = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, json_output=settings.log_json)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # No client connects here; connections open lazily on first use, so the
        # app starts even if a dependency is down (and /ready reports it).
        # Tests may pre-populate app.state (store, queue, readiness_checks) with fakes.
        async with contextlib.AsyncExitStack() as stack:
            engine = create_engine(settings)
            stack.push_async_callback(engine.dispose)
            redis = ArqRedis.from_url(settings.redis_url.get_secret_value())
            stack.push_async_callback(redis.aclose)

            if not hasattr(app.state, "store"):
                store = await stack.enter_async_context(S3ObjectStore.connect(settings))
                if settings.s3_create_bucket:
                    try:
                        await store.ensure_bucket()
                    except Exception:
                        log.warning("could not create bucket (storage down?)", exc_info=True)
                app.state.store = store
            if not hasattr(app.state, "queue"):
                app.state.queue = ArqIngestQueue(redis, settings.ingest_queue_name)
            if not hasattr(app.state, "embedder"):
                # Resolved lazily: the API starts (and keyword search works) even if
                # the embedding service is down.
                app.state.embedder = await open_embedder(settings, stack)
            if not hasattr(app.state, "llm"):
                # Same deal: nothing connects here, so the API serves search
                # and uploads even when the LLM is down.
                app.state.llm = await open_llm(settings, stack)

            async def check_db() -> None:
                async with engine.connect() as conn:
                    await conn.execute(text("SELECT 1"))

            async def check_redis() -> None:
                await redis.ping()

            async def check_storage() -> None:
                await app.state.store.check()

            app.state.engine = engine
            if not hasattr(app.state, "sessionmaker"):
                app.state.sessionmaker = create_sessionmaker(engine)
            app.state.redis = redis
            if not hasattr(app.state, "readiness_checks"):
                app.state.readiness_checks = {
                    "database": check_db,
                    "redis": check_redis,
                    "storage": check_storage,
                }

            log.info("startup", extra={"env": settings.env.value, "version": __version__})
            yield
            log.info("shutdown")

    app = FastAPI(title="NEXUS", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.add_middleware(RequestContextMiddleware)
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(admin.router)
    app.include_router(documents.router)
    app.include_router(search.router)
    app.include_router(answers.router)
    return app
