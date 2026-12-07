"""Shared FastAPI dependencies, including the single authorization layer.

Every tenant-scoped endpoint depends on :data:`OrgId` or on
:func:`require_role`, and both resolve through :func:`principal`. There is one
place where a caller's identity, role and tenant are decided, so a new endpoint
cannot accidentally be written without them.

Order matters inside :func:`current_org_id`:

1. The access token is verified and the user is **reloaded from the database**,
   so a token that outlived a role change, a deactivation or a move between orgs
   is rejected rather than honoured.
2. Only then is the session bound to that tenant
   (:func:`nexus.db.tenant.bind_tenant`). It has to be this way round: the
   ``users`` table is itself under row-level security, so the lookup must happen
   before the session is restricted.
"""

import uuid
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, Header, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nexus.auth import audit
from nexus.auth.tokens import TokenError, decode_access_token
from nexus.cache import RetrievalCache
from nexus.core.config import Settings
from nexus.db.models import Organization, Role, User
from nexus.db.session import get_session
from nexus.db.tenant import TenantBindingError, bind_tenant
from nexus.generation.provider import LLMProvider
from nexus.ingest.embedder import Embedder
from nexus.ingest.queue import IngestQueue
from nexus.storage import ObjectStore

# auto_error=False: a missing header must produce our own 401 with a
# WWW-Authenticate challenge, not FastAPI's bare 403.
bearer = HTTPBearer(auto_error=False, description="Access token from POST /v1/auth/login")

UNAUTHENTICATED = "not authenticated"


def get_settings_dep(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_store(request: Request) -> ObjectStore:
    store: ObjectStore = request.app.state.store
    return store


def get_queue(request: Request) -> IngestQueue:
    queue: IngestQueue = request.app.state.queue
    return queue


def get_embedder(request: Request) -> Embedder:
    embedder: Embedder = request.app.state.embedder
    return embedder


def get_llm(request: Request) -> LLMProvider:
    llm: LLMProvider = request.app.state.llm
    return llm


def get_retrieval_cache(request: Request) -> RetrievalCache | None:
    cache: RetrievalCache | None = getattr(request.app.state, "retrieval_cache", None)
    return cache


RetrievalCacheDep = Annotated[RetrievalCache | None, Depends(get_retrieval_cache)]


SessionDep = Annotated[AsyncSession, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings_dep)]
StoreDep = Annotated[ObjectStore, Depends(get_store)]
QueueDep = Annotated[IngestQueue, Depends(get_queue)]


@dataclass(frozen=True, slots=True)
class Principal:
    """Who is making this request, and what they may do."""

    org_id: uuid.UUID
    role: Role
    user_id: uuid.UUID | None = None
    email: str | None = None

    @property
    def is_dev_header(self) -> bool:
        """True for the local-only ``X-Org-ID`` escape hatch: a tenant with no user."""
        return self.user_id is None

    def may(self, needed: Role) -> bool:
        return self.role.covers(needed)


def _unauthenticated(detail: str = UNAUTHENTICATED) -> HTTPException:
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED, detail, headers={"WWW-Authenticate": "Bearer"}
    )


async def principal(
    settings: SettingsDep,
    session: SessionDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)] = None,
    x_org_id: Annotated[uuid.UUID | None, Header(alias="X-Org-ID")] = None,
) -> Principal:
    """Resolve the caller from a bearer token, or from ``X-Org-ID`` in local dev."""
    if credentials is not None and credentials.credentials:
        return await _from_token(settings, session, credentials.credentials)
    if x_org_id is not None and settings.dev_org_header_enabled:
        return await _from_dev_header(session, x_org_id)
    if x_org_id is not None:
        # Fail loudly: a deployment that still sends the dev header should hear
        # about it rather than silently see 401 "not authenticated".
        raise _unauthenticated("X-Org-ID is not accepted in this environment; use a bearer token")
    raise _unauthenticated()


async def _from_token(settings: Settings, session: AsyncSession, token: str) -> Principal:
    try:
        claims = decode_access_token(settings, token)
    except TokenError as exc:
        raise _unauthenticated(f"invalid access token: {exc}") from exc

    # The token is only a claim. The database is the authority.
    user = await session.scalar(select(User).where(User.id == claims.user_id))
    if user is None or not user.is_active:
        raise _unauthenticated("account is not active")
    if user.org_id != claims.org_id:
        # The user moved organizations after this token was minted.
        raise _unauthenticated("token no longer matches the account")
    return Principal(org_id=user.org_id, role=Role(user.role), user_id=user.id, email=user.email)


async def _from_dev_header(session: AsyncSession, org_id: uuid.UUID) -> Principal:
    if await session.scalar(select(Organization.id).where(Organization.id == org_id)) is None:
        raise _unauthenticated("unknown organization")
    # No user, so no meaningful role: local development gets the highest one.
    return Principal(org_id=org_id, role=Role.ADMIN)


PrincipalDep = Annotated[Principal, Depends(principal)]


async def current_org_id(
    caller: PrincipalDep, session: SessionDep, settings: SettingsDep
) -> uuid.UUID:
    """The caller's tenant, with the session restricted to it.

    Binding here rather than in each endpoint means every query in the request
    is covered by row-level security, including ones a future endpoint adds.
    """
    try:
        await bind_tenant(session, caller.org_id, settings)
    except TenantBindingError as exc:
        # Failing closed: without the binding, isolation would rest on
        # application filters alone, which is not what this promises.
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "tenant isolation is not configured"
        ) from exc
    return caller.org_id


OrgId = Annotated[uuid.UUID, Depends(current_org_id)]


def require_role(needed: Role) -> Callable[..., Coroutine[Any, Any, Principal]]:
    """Dependency enforcing at least ``needed`` (admin > member > viewer).

    Also binds the tenant, so an endpoint can depend on this alone.
    """

    async def dependency(
        caller: PrincipalDep,
        session: SessionDep,
        settings: SettingsDep,
        request: Request,
    ) -> Principal:
        org_id = await current_org_id(caller, session, settings)
        if not caller.may(needed):
            await audit.record(
                session,
                org_id=org_id,
                action=audit.Action.PERMISSION_DENIED,
                actor_user_id=caller.user_id,
                actor_email=caller.email,
                outcome=audit.Outcome.DENIED,
                request=request,
                detail={
                    "needed": needed.value,
                    "has": caller.role.value,
                    "path": request.url.path,
                    "method": request.method,
                },
            )
            await session.commit()
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                f"this action requires the {needed.value} role; you have {caller.role.value}",
            )
        return caller

    return dependency


AdminOnly = Annotated[Principal, Depends(require_role(Role.ADMIN))]
MemberOrAbove = Annotated[Principal, Depends(require_role(Role.MEMBER))]
AnyRole = Annotated[Principal, Depends(require_role(Role.VIEWER))]
