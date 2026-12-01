"""Shared FastAPI dependencies."""

import uuid
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nexus.core.config import Settings
from nexus.db.models import Organization
from nexus.db.session import get_session
from nexus.ingest.queue import IngestQueue
from nexus.storage import ObjectStore


def get_settings_dep(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_store(request: Request) -> ObjectStore:
    store: ObjectStore = request.app.state.store
    return store


def get_queue(request: Request) -> IngestQueue:
    queue: IngestQueue = request.app.state.queue
    return queue


SessionDep = Annotated[AsyncSession, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings_dep)]
StoreDep = Annotated[ObjectStore, Depends(get_store)]
QueueDep = Annotated[IngestQueue, Depends(get_queue)]


async def current_org_id(
    settings: SettingsDep,
    session: SessionDep,
    x_org_id: Annotated[uuid.UUID | None, Header(alias="X-Org-ID")] = None,
) -> uuid.UUID:
    """TEMPORARY tenant resolution until real auth (Phase 4).

    In ``local``/``test`` the caller names its org in ``X-Org-ID``. In any other
    environment this fails closed: there is no way to reach tenant data without
    authentication. Every tenant-scoped query must take its org from here.
    """
    if not settings.dev_org_header_enabled:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "authentication is not configured for this environment"
        )
    if x_org_id is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing X-Org-ID header")
    if await session.scalar(select(Organization.id).where(Organization.id == x_org_id)) is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "unknown organization")
    return x_org_id


OrgId = Annotated[uuid.UUID, Depends(current_org_id)]
