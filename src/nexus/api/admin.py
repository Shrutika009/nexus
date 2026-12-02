"""Administration within one organization: users, roles and the audit log.

Admin-only, and still tenant-scoped: an admin of one org has no more reach into
another org than a viewer does. Row-level security applies to these queries as
it does to every other (docs/adr/0003-tenant-isolation.md), so an admin cannot
read or create users outside their own tenant even if a filter were missed.

Creating an *organization* is not here: it is an operator action
(``nexus-admin org create``), because nothing in a tenant should be able to
create a new tenant.
"""

import logging
import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from nexus.api.deps import AdminOnly, SessionDep, SettingsDep
from nexus.auth import audit
from nexus.auth.passwords import check_policy, hash_password
from nexus.auth.service import normalize_email, revoke_all_for_user
from nexus.db.models import AuditEvent, Role, User

router = APIRouter(prefix="/v1/admin", tags=["admin"])
log = logging.getLogger(__name__)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    role: Role
    is_active: bool
    created_at: datetime
    last_login_at: datetime | None


class UserList(BaseModel):
    items: list[UserOut]
    total: int


class CreateUserRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=1024)
    role: Role = Role.MEMBER


class UpdateUserRequest(BaseModel):
    role: Role | None = None
    is_active: bool | None = None
    password: str | None = Field(default=None, min_length=1, max_length=1024)


class AuditEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    at: datetime
    actor_user_id: uuid.UUID | None
    actor_email: str | None
    action: str
    resource_type: str | None
    resource_id: str | None
    outcome: str
    request_id: str | None
    ip: str | None
    detail: dict[str, object] | None


class AuditEventList(BaseModel):
    items: list[AuditEventOut]
    total: int


async def _get_user(session: SessionDep, org_id: uuid.UUID, user_id: uuid.UUID) -> User:
    user = await session.scalar(select(User).where(User.id == user_id, User.org_id == org_id))
    if user is None:  # same answer whether absent or another tenant's
        raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
    return user


@router.get("/users")
async def list_users(
    *,
    caller: AdminOnly,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> UserList:
    where = (User.org_id == caller.org_id,)
    total = await session.scalar(select(func.count()).select_from(User).where(*where)) or 0
    rows = await session.scalars(
        select(User).where(*where).order_by(User.created_at, User.id).limit(limit).offset(offset)
    )
    return UserList(items=[UserOut.model_validate(u) for u in rows], total=total)


@router.post("/users", status_code=status.HTTP_201_CREATED)
async def create_user(
    *,
    body: CreateUserRequest,
    request: Request,
    caller: AdminOnly,
    session: SessionDep,
    settings: SettingsDep,
) -> UserOut:
    """Add a user to the caller's organization.

    The new user always lands in the caller's org: there is no parameter for
    choosing one, so this endpoint cannot be used to plant a user elsewhere.
    """
    if problems := check_policy(body.password, settings):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "; ".join(problems))
    user = User(
        org_id=caller.org_id,
        email=normalize_email(body.email),
        password_hash=hash_password(body.password, settings),
        role=body.role.value,
        is_active=True,
    )
    session.add(user)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        # Email is unique across the deployment, so the clash may be in another
        # org. Saying only "already registered" avoids confirming that.
        raise HTTPException(
            status.HTTP_409_CONFLICT, "that email address is already registered"
        ) from exc
    await audit.record(
        session,
        org_id=caller.org_id,
        action=audit.Action.USER_CREATED,
        actor_user_id=caller.user_id,
        actor_email=caller.email,
        resource_type="user",
        resource_id=str(user.id),
        request=request,
        detail={"email": user.email, "role": user.role},
    )
    await session.commit()
    await session.refresh(user)
    return UserOut.model_validate(user)


@router.patch("/users/{user_id}")
async def update_user(
    *,
    user_id: uuid.UUID,
    body: UpdateUserRequest,
    request: Request,
    caller: AdminOnly,
    session: SessionDep,
    settings: SettingsDep,
) -> UserOut:
    """Change a user's role, activity or password.

    Two guards against an org locking itself out: an admin cannot remove their
    own admin role or deactivate themselves. Dropping a role or deactivating an
    account revokes that user's refresh tokens, so the change takes effect
    within the access token's lifetime rather than at its leisure.
    """
    user = await _get_user(session, caller.org_id, user_id)
    changes: dict[str, object] = {}

    if body.is_active is False and user.id == caller.user_id:
        raise HTTPException(status.HTTP_409_CONFLICT, "you cannot deactivate your own account")
    if body.role is not None and body.role is not Role.ADMIN and user.id == caller.user_id:
        raise HTTPException(status.HTTP_409_CONFLICT, "you cannot remove your own admin role")

    if body.role is not None and body.role.value != user.role:
        changes["role"] = {"from": user.role, "to": body.role.value}
        user.role = body.role.value
    if body.is_active is not None and body.is_active != user.is_active:
        changes["is_active"] = body.is_active
        user.is_active = body.is_active
    if body.password is not None:
        if problems := check_policy(body.password, settings):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "; ".join(problems))
        user.password_hash = hash_password(body.password, settings)
        changes["password"] = "changed"  # noqa: S105 (an audit note, not a secret)

    if changes:
        # Any of these invalidates what the user's live sessions were granted.
        await revoke_all_for_user(session, user.id, reason="account_changed")
        action = (
            audit.Action.USER_DEACTIVATED if body.is_active is False else audit.Action.USER_UPDATED
        )
        await audit.record(
            session,
            org_id=caller.org_id,
            action=action,
            actor_user_id=caller.user_id,
            actor_email=caller.email,
            resource_type="user",
            resource_id=str(user.id),
            request=request,
            detail={"email": user.email, "changes": changes},
        )
    await session.commit()
    await session.refresh(user)
    return UserOut.model_validate(user)


@router.get("/audit")
async def list_audit_events(
    *,
    caller: AdminOnly,
    session: SessionDep,
    action: Annotated[str | None, Query(max_length=64)] = None,
    actor_user_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AuditEventList:
    """Read this organization's audit log, newest first.

    The log is append-only in the database: there is no endpoint, and no
    privilege for the API's role, that edits or deletes an entry.
    """
    where = [AuditEvent.org_id == caller.org_id]
    if action:
        where.append(AuditEvent.action == action)
    if actor_user_id:
        where.append(AuditEvent.actor_user_id == actor_user_id)
    total = await session.scalar(select(func.count()).select_from(AuditEvent).where(*where)) or 0
    rows = await session.scalars(
        select(AuditEvent)
        .where(*where)
        .order_by(AuditEvent.at.desc(), AuditEvent.id)
        .limit(limit)
        .offset(offset)
    )
    return AuditEventList(items=[AuditEventOut.model_validate(e) for e in rows], total=total)


@router.post("/users/{user_id}/revoke-sessions", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_sessions(
    *, user_id: uuid.UUID, request: Request, caller: AdminOnly, session: SessionDep
) -> None:
    """End every session a user holds. Their access token still works until it expires."""
    user = await _get_user(session, caller.org_id, user_id)
    await revoke_all_for_user(session, user.id, reason="revoked_by_admin")
    await audit.record(
        session,
        org_id=caller.org_id,
        action=audit.Action.USER_UPDATED,
        actor_user_id=caller.user_id,
        actor_email=caller.email,
        resource_type="user",
        resource_id=str(user.id),
        request=request,
        detail={"email": user.email, "changes": {"sessions": "revoked"}},
    )
    await session.commit()
