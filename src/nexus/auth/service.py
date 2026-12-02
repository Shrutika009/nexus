"""Login, refresh and logout.

These functions start on an *unbound* session: authentication has to find an
account before the tenant is known, so the lookup cannot be inside a
tenant-scoped transaction. ``users`` and ``refresh_tokens`` are therefore the
two tables kept outside row-level security (migration 0004 explains why), and
every query here carries an explicit predicate and resolves to one row.

As soon as the account is identified the session **is** bound to its tenant, so
the audit write that follows satisfies the audit log's policy. Without that
binding the insert would only succeed when the application happens to connect as
a superuser, which is the one configuration where RLS is not enforced.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime

from fastapi import Request
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from nexus.auth import audit
from nexus.auth.passwords import hash_password, verify_password
from nexus.auth.tokens import (
    AccessClaims,
    hash_refresh_token,
    issue_access_token,
    new_refresh_token,
    now,
)
from nexus.core.config import Settings
from nexus.db.models import RefreshToken, Role, User
from nexus.db.tenant import bind_tenant

log = logging.getLogger(__name__)


class AuthError(Exception):
    """Authentication failed. The message is safe to return to the caller."""


class ReusedTokenError(AuthError):
    """A refresh token was presented twice: treated as a leak, not a mistake."""


@dataclass(frozen=True, slots=True)
class Session:
    access_token: str
    refresh_token: str
    expires_at: datetime
    claims: AccessClaims


def normalize_email(email: str) -> str:
    """Lower-cased and trimmed. The local part is case-sensitive per RFC 5321,
    but treating it otherwise lets two accounts differ only by capitalisation,
    which is a worse problem than the standards deviation."""
    return email.strip().lower()


async def _issue(
    settings: Settings, session: AsyncSession, user: User, *, family_id: uuid.UUID | None = None
) -> Session:
    role = Role(user.role)
    access, claims = issue_access_token(
        settings, user_id=user.id, org_id=user.org_id, role=role, email=user.email
    )
    refresh = new_refresh_token(settings, family_id=family_id)
    session.add(
        RefreshToken(
            user_id=user.id,
            org_id=user.org_id,
            family_id=refresh.family_id,
            token_hash=refresh.token_hash,
            expires_at=refresh.expires_at,
        )
    )
    return Session(
        access_token=access,
        refresh_token=refresh.secret,
        expires_at=claims.expires_at,
        claims=claims,
    )


async def login(
    session: AsyncSession,
    settings: Settings,
    *,
    email: str,
    password: str,
    request: Request | None = None,
) -> Session:
    """Exchange a password for a session.

    The same error is returned whether the account is unknown, the password is
    wrong or the account is disabled, so the endpoint cannot be used to discover
    which emails are registered. A password check runs either way, so the reply
    takes about as long in each case.
    """
    address = normalize_email(email)
    user = await session.scalar(select(User).where(User.email == address))
    stored = user.password_hash if user else _DUMMY_HASH
    result = verify_password(password, stored, settings)

    if user is None or not result.ok or not user.is_active:
        if user is not None:
            await bind_tenant(session, user.org_id, settings)
            await audit.record(
                session,
                org_id=user.org_id,
                action=audit.Action.LOGIN_FAILED,
                actor_user_id=user.id,
                actor_email=user.email,
                outcome=audit.Outcome.FAILURE,
                request=request,
                detail={"reason": "inactive" if result.ok else "bad_password"},
            )
            await session.commit()
        log.info(
            "login failed",
            extra={"email_domain": address.rpartition("@")[2], "known_user": user is not None},
        )
        raise AuthError("incorrect email or password")

    if result.needs_rehash:
        # The cost parameters were raised since this password was set.
        user.password_hash = hash_password(password, settings)
    user.last_login_at = now()
    await bind_tenant(session, user.org_id, settings)
    out = await _issue(settings, session, user)
    await audit.record(
        session,
        org_id=user.org_id,
        action=audit.Action.LOGIN,
        actor_user_id=user.id,
        actor_email=user.email,
        request=request,
    )
    await session.commit()
    return out


async def refresh_session(
    session: AsyncSession,
    settings: Settings,
    *,
    refresh_token: str,
    request: Request | None = None,
) -> Session:
    """Rotate a refresh token for a new pair.

    A token that was already used means two parties hold it, so the whole family
    is revoked: both the thief's copy and the victim's stop working, and the
    victim has to log in again, which is the intended signal.
    """
    token_hash = hash_refresh_token(refresh_token)
    row = await session.scalar(select(RefreshToken).where(RefreshToken.token_hash == token_hash))
    if row is None:
        raise AuthError("invalid refresh token")

    if row.used_at is not None or row.revoked_at is not None:
        await _revoke_family(session, row.family_id, reason="reuse_detected")
        user = await session.scalar(select(User).where(User.id == row.user_id))
        await bind_tenant(session, row.org_id, settings)
        await audit.record(
            session,
            org_id=row.org_id,
            action=audit.Action.TOKEN_REUSE_DETECTED,
            actor_user_id=row.user_id,
            actor_email=user.email if user else None,
            outcome=audit.Outcome.FAILURE,
            request=request,
            detail={"family_id": str(row.family_id)},
        )
        await session.commit()
        log.warning(
            "refresh token reuse: the family was revoked",
            extra={"user_id": str(row.user_id), "family_id": str(row.family_id)},
        )
        raise ReusedTokenError("this session has been ended; sign in again")

    if row.expires_at <= now():
        raise AuthError("refresh token has expired")

    user = await session.scalar(
        select(User).where(User.id == row.user_id, User.is_active.is_(True))
    )
    if user is None:
        raise AuthError("account is no longer active")

    row.used_at = now()
    await bind_tenant(session, user.org_id, settings)
    out = await _issue(settings, session, user, family_id=row.family_id)
    await audit.record(
        session,
        org_id=user.org_id,
        action=audit.Action.TOKEN_REFRESH,
        actor_user_id=user.id,
        actor_email=user.email,
        request=request,
    )
    await session.commit()
    return out


async def logout(
    session: AsyncSession,
    settings: Settings,
    *,
    refresh_token: str,
    request: Request | None = None,
) -> None:
    """End the session the token belongs to.

    Succeeds silently for an unknown token: a logout that reports "no such
    token" tells a caller which tokens exist, and the caller's intent (be
    logged out) is satisfied either way. The access token keeps working until
    it expires, which is what its short lifetime is for.
    """
    row = await session.scalar(
        select(RefreshToken).where(RefreshToken.token_hash == hash_refresh_token(refresh_token))
    )
    if row is None:
        return
    await _revoke_family(session, row.family_id, reason="logout")
    user = await session.scalar(select(User).where(User.id == row.user_id))
    await bind_tenant(session, row.org_id, settings)
    await audit.record(
        session,
        org_id=row.org_id,
        action=audit.Action.LOGOUT,
        actor_user_id=row.user_id,
        actor_email=user.email if user else None,
        request=request,
    )
    await session.commit()


async def _revoke_family(session: AsyncSession, family_id: uuid.UUID, *, reason: str) -> None:
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=now(), revoked_reason=reason)
    )


async def revoke_all_for_user(session: AsyncSession, user_id: uuid.UUID, *, reason: str) -> None:
    """End every session a user has. Used when an account is disabled or its role changes."""
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=now(), revoked_reason=reason)
    )


# A real Argon2 hash of an unguessable string. Verifying against it when the
# email is unknown keeps the response time similar either way, so the endpoint
# does not leak which accounts exist through timing.
_DUMMY_HASH = (
    "$argon2id$v=19$m=19456,t=2,p=1$"
    "c29tZXNhbHRzb21lc2FsdA$Iv0xVGCcGHhQpJHMPJTUPOFLBKPRdCxfpVLBg9nxDmQ"
)
