"""Readiness against real Postgres + Redis. Run with ``pytest -m integration``.

Requires NEXUS_DATABASE_URL / NEXUS_REDIS_URL and ``alembic upgrade head``
to have been applied (CI does both).
"""

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from nexus.core.config import get_settings
from nexus.main import create_app

pytestmark = pytest.mark.integration


async def test_ready_against_real_dependencies() -> None:
    app = create_app(get_settings())
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c,
    ):
        resp = await c.get("/ready")
    assert resp.status_code == 200, resp.text
    assert resp.json()["checks"] == {"database": "ok", "redis": "ok", "storage": "ok"}


async def test_migrations_enabled_pgvector() -> None:
    engine = create_async_engine(get_settings().database_url.get_secret_value())
    try:
        async with engine.connect() as conn:
            ext = await conn.scalar(
                text("SELECT extversion FROM pg_extension WHERE extname='vector'")
            )
    finally:
        await engine.dispose()
    assert ext is not None
