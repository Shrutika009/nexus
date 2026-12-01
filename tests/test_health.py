import asyncio

import httpx
from fastapi import FastAPI

from nexus import __version__


async def test_health_ok(client: httpx.AsyncClient) -> None:
    resp = await client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "version": __version__}


async def test_ready_when_all_checks_pass(client: httpx.AsyncClient) -> None:
    resp = await client.get("/ready")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ready", "checks": {"database": "ok", "redis": "ok"}}


async def test_ready_returns_503_when_a_check_fails(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    async def broken() -> None:
        raise ConnectionError("db down")

    app.state.readiness_checks["database"] = broken

    resp = await client.get("/ready")
    assert resp.status_code == 503
    assert resp.json() == {"status": "not_ready", "checks": {"database": "fail", "redis": "ok"}}


async def test_ready_treats_slow_check_as_failure(app: FastAPI, client: httpx.AsyncClient) -> None:
    async def hangs() -> None:
        await asyncio.sleep(10)

    app.state.readiness_checks["redis"] = hangs

    resp = await client.get("/ready")
    assert resp.status_code == 503
    assert resp.json()["checks"]["redis"] == "fail"
