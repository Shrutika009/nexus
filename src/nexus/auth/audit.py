"""Writing the audit log.

Append-only, enforced in the database: the application role has no UPDATE or
DELETE privilege on ``audit_events`` and a trigger rejects both regardless of
role (migration 0004). There is deliberately no function here that edits or
removes a record.

**An event joins the caller's transaction, so the action and its record commit
together or not at all.** If the audit row cannot be written, the action is
rolled back and the request fails. That is the deliberate choice: an audit log
with gaps in it is not evidence, and "we did it but could not record it" is the
one outcome worth refusing. The cost is that an audit failure turns into a 5xx,
which is why writing an event is a plain insert with no cleverness in it.

Security-relevant failures (a rejected login, a cross-tenant attempt) are also
in the application log, so they survive even a database outage.
"""

import uuid
from enum import StrEnum
from typing import Any

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from nexus.core.logging import request_id_ctx
from nexus.db.models import AuditEvent


class Action(StrEnum):
    LOGIN = "auth.login"
    LOGIN_FAILED = "auth.login_failed"
    LOGOUT = "auth.logout"
    TOKEN_REFRESH = "auth.token_refresh"  # noqa: S105 (an action name, not a secret)
    TOKEN_REUSE_DETECTED = "auth.token_reuse_detected"  # noqa: S105
    USER_CREATED = "user.created"
    USER_UPDATED = "user.updated"
    USER_DEACTIVATED = "user.deactivated"
    DOCUMENT_UPLOADED = "document.uploaded"
    DOCUMENT_VIEWED = "document.viewed"
    SEARCH = "search.query"
    ANSWER = "answer.query"
    PERMISSION_DENIED = "access.denied"


class Outcome(StrEnum):
    SUCCESS = "success"
    FAILURE = "failure"
    DENIED = "denied"


def client_ip(request: Request | None) -> str | None:
    """The caller's address, from the socket only.

    ``X-Forwarded-For`` is not read here: it is caller-controlled unless a proxy
    is known to overwrite it, and a forged address in an audit log is worse than
    a missing one. A deployment behind a trusted proxy should run uvicorn with
    ``--proxy-headers`` so ``request.client`` is already correct.
    """
    return request.client.host if request is not None and request.client else None


async def record(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    action: Action,
    actor_user_id: uuid.UUID | None = None,
    actor_email: str | None = None,
    outcome: Outcome = Outcome.SUCCESS,
    resource_type: str | None = None,
    resource_id: str | None = None,
    request: Request | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    """Append one event.

    Added, not committed: the caller's ``commit`` decides when it lands, and a
    failure to insert it fails the whole action.
    """
    session.add(
        AuditEvent(
            org_id=org_id,
            actor_user_id=actor_user_id,
            actor_email=actor_email,
            action=action.value,
            resource_type=resource_type,
            resource_id=resource_id,
            outcome=outcome.value,
            request_id=request_id_ctx.get(),
            ip=client_ip(request),
            detail=detail,
        )
    )
    # Flush here rather than leaving it to the commit, so a rejected insert is
    # reported from the call that caused it instead of from an unrelated commit.
    await session.flush()
