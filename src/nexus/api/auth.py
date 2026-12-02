"""Authentication endpoints: login, refresh, logout, and who am I.

These are the only endpoints that run on an unbound session, because the tenant
is not known until the caller has been identified.

Tokens are returned in the response body rather than set as cookies: the API is
consumed by a SPA and by scripts, and a bearer token carries no CSRF exposure.
A cookie-based variant would need SameSite and CSRF tokens, which is a separate
decision (docs/adr/0009-auth-and-rbac.md).
"""

import logging

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, EmailStr, Field

from nexus.api.deps import PrincipalDep, SessionDep, SettingsDep
from nexus.auth import service
from nexus.auth.service import AuthError, ReusedTokenError
from nexus.db.models import Role

router = APIRouter(prefix="/v1/auth", tags=["auth"])
log = logging.getLogger(__name__)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=1024)


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=1, max_length=512)


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"  # noqa: S105 (the OAuth token type, not a secret)
    expires_in: int = Field(description="Seconds until the access token expires")
    role: Role
    org_id: str


class MeResponse(BaseModel):
    user_id: str | None
    email: str | None
    org_id: str
    role: Role
    authenticated_by: str


def _response(out: service.Session, settings: SettingsDep) -> TokenResponse:
    return TokenResponse(
        access_token=out.access_token,
        refresh_token=out.refresh_token,
        expires_in=settings.access_token_ttl_s,
        role=out.claims.role,
        org_id=str(out.claims.org_id),
    )


@router.post("/login", responses={401: {"description": "Incorrect email or password"}})
async def login(
    *, body: LoginRequest, request: Request, session: SessionDep, settings: SettingsDep
) -> TokenResponse:
    """Exchange an email and password for an access token and a refresh token.

    The reply is identical whether the account is unknown, the password is wrong
    or the account is disabled, so this cannot be used to enumerate accounts.
    """
    try:
        out = await service.login(
            session, settings, email=body.email, password=body.password, request=request
        )
    except AuthError as exc:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, str(exc), headers={"WWW-Authenticate": "Bearer"}
        ) from exc
    return _response(out, settings)


@router.post("/refresh", responses={401: {"description": "Invalid, used or expired token"}})
async def refresh(
    *, body: RefreshRequest, request: Request, session: SessionDep, settings: SettingsDep
) -> TokenResponse:
    """Rotate a refresh token for a new pair.

    Each refresh token works once. Presenting one twice is treated as a leak:
    every token in that session's family is revoked and the caller must log in
    again.
    """
    try:
        out = await service.refresh_session(
            session, settings, refresh_token=body.refresh_token, request=request
        )
    except ReusedTokenError as exc:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, str(exc), headers={"WWW-Authenticate": "Bearer"}
        ) from exc
    except AuthError as exc:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, str(exc), headers={"WWW-Authenticate": "Bearer"}
        ) from exc
    return _response(out, settings)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    *, body: RefreshRequest, request: Request, session: SessionDep, settings: SettingsDep
) -> None:
    """End the session this refresh token belongs to.

    Always 204, even for a token that does not exist: the caller's intent is
    satisfied either way, and reporting otherwise would reveal which tokens are
    real. The access token remains valid until it expires.
    """
    await service.logout(session, settings, refresh_token=body.refresh_token, request=request)


@router.get("/me")
async def me(caller: PrincipalDep) -> MeResponse:
    """The caller's identity, org and role, as the API sees them."""
    return MeResponse(
        user_id=str(caller.user_id) if caller.user_id else None,
        email=caller.email,
        org_id=str(caller.org_id),
        role=caller.role,
        authenticated_by="x-org-id-header" if caller.is_dev_header else "access-token",
    )
