"""Liveness and readiness probes.

* ``/health``: the process is up. Never touches dependencies, so a database
  outage doesn't make Kubernetes restart healthy pods.
* ``/ready``: the dependencies needed to serve traffic respond. Returns 503
  otherwise so load balancers stop routing to this instance.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Literal

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel

from nexus import __version__

ReadinessCheck = Callable[[], Awaitable[object]]

router = APIRouter(tags=["ops"])
log = logging.getLogger(__name__)


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    version: str = __version__


class ReadyResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    checks: dict[str, Literal["ok", "fail"]]


@router.get("/health")
async def health() -> HealthResponse:
    return HealthResponse()


@router.get(
    "/ready",
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ReadyResponse}},
)
async def ready(request: Request, response: Response) -> ReadyResponse:
    checks: dict[str, ReadinessCheck] = request.app.state.readiness_checks
    timeout: float = request.app.state.settings.readiness_timeout_s

    async def run(name: str, check: ReadinessCheck) -> tuple[str, bool]:
        try:
            await asyncio.wait_for(check(), timeout=timeout)
        except Exception as exc:
            log.warning("readiness check failed", extra={"check": name, "error": repr(exc)})
            return name, False
        return name, True

    results = await asyncio.gather(*(run(n, c) for n, c in checks.items()))
    ok = all(passed for _, passed in results)
    if not ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return ReadyResponse(
        status="ready" if ok else "not_ready",
        checks={name: "ok" if passed else "fail" for name, passed in results},
    )
