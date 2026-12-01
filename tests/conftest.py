from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from nexus.core.config import Environment, Settings
from nexus.main import create_app


@pytest.fixture
def settings() -> Settings:
    # Explicit values so unit tests never depend on a developer's .env.
    return Settings(
        _env_file=None,
        env=Environment.TEST,
        database_url=SecretStr("postgresql+asyncpg://test:test@localhost:5432/test"),
        redis_url=SecretStr("redis://localhost:6379/15"),
        log_json=True,
        readiness_timeout_s=0.5,
    )


async def _ok() -> None:
    return None


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    app = create_app(settings)
    # Unit tests don't need real Postgres/Redis; integration tests replace these.
    app.state.readiness_checks = {"database": _ok, "redis": _ok}
    return app


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c,
    ):
        yield c
