"""Access tokens (JWT) and refresh tokens (opaque, rotated).

**Access token: a short-lived HS256 JWT.** It carries the user, the org and the
role, so the request path needs no database lookup to authorize. The cost of
that is revocation latency: a token stays valid until it expires, which is why
the lifetime is minutes, not days.

**Refresh token: a long random string, never a JWT.** Only its SHA-256 hash is
stored, so a database leak does not yield usable tokens. Refreshing *rotates*:
the presented token is marked used and a successor is issued. Presenting a used
token means it leaked — the legitimate client and the thief cannot both hold the
newest one — so the whole family is revoked and the session ends. That is the
standard reuse-detection scheme from OAuth 2.0's browser-based-apps guidance.

``org_id`` is in the access token but is never trusted on its own: the request
path reloads the user and compares, so a stale token cannot outlive a change.
"""

import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt

from nexus.core.config import Settings
from nexus.db.models import Role

ALGORITHM = "HS256"
TOKEN_TYPE = "access"  # noqa: S105 (a claim value, not a credential)
REFRESH_BYTES = 32


class TokenError(Exception):
    """The token is missing, malformed, expired or not ours."""


@dataclass(frozen=True, slots=True)
class AccessClaims:
    user_id: uuid.UUID
    org_id: uuid.UUID
    role: Role
    email: str
    expires_at: datetime
    jti: uuid.UUID


@dataclass(frozen=True, slots=True)
class RefreshToken:
    """A freshly minted refresh token: the secret goes to the client, the hash to the database."""

    secret: str
    token_hash: str
    family_id: uuid.UUID
    expires_at: datetime


def now() -> datetime:
    return datetime.now(UTC)


def issue_access_token(
    settings: Settings, *, user_id: uuid.UUID, org_id: uuid.UUID, role: Role, email: str
) -> tuple[str, AccessClaims]:
    issued = now()
    expires = issued + timedelta(seconds=settings.access_token_ttl_s)
    jti = uuid.uuid4()
    payload: dict[str, Any] = {
        "sub": str(user_id),
        "org": str(org_id),
        "role": role.value,
        "email": email,
        "typ": TOKEN_TYPE,
        "iss": settings.jwt_issuer,
        "iat": int(issued.timestamp()),
        "exp": int(expires.timestamp()),
        "jti": str(jti),
    }
    token = jwt.encode(payload, settings.signing_key, algorithm=ALGORITHM)
    return token, AccessClaims(user_id, org_id, role, email, expires, jti)


def decode_access_token(settings: Settings, token: str) -> AccessClaims:
    """Verify and parse an access token. Raises :class:`TokenError` for anything wrong.

    The algorithm is pinned to a single value: accepting a list of algorithms is
    how the classic "alg: none" and RS256-to-HS256 confusion attacks get in.
    """
    try:
        payload = jwt.decode(
            token,
            settings.signing_key,
            algorithms=[ALGORITHM],
            issuer=settings.jwt_issuer,
            options={"require": ["exp", "iat", "sub", "iss"]},
        )
    except jwt.InvalidTokenError as exc:
        raise TokenError(str(exc) or "invalid token") from exc

    if payload.get("typ") != TOKEN_TYPE:
        # Stops a token minted for another purpose being replayed as an access token.
        raise TokenError("not an access token")
    try:
        return AccessClaims(
            user_id=uuid.UUID(payload["sub"]),
            org_id=uuid.UUID(payload["org"]),
            role=Role(payload["role"]),
            email=str(payload["email"]),
            expires_at=datetime.fromtimestamp(payload["exp"], tz=UTC),
            jti=uuid.UUID(payload["jti"]),
        )
    except (KeyError, ValueError) as exc:
        raise TokenError(f"malformed claims: {exc}") from exc


def hash_refresh_token(secret: str) -> str:
    """SHA-256, not Argon2: the token is 256 bits of randomness, so there is
    nothing to brute-force and the lookup must stay cheap."""
    return hashlib.sha256(secret.encode()).hexdigest()


def new_refresh_token(settings: Settings, *, family_id: uuid.UUID | None = None) -> RefreshToken:
    secret = secrets.token_urlsafe(REFRESH_BYTES)
    return RefreshToken(
        secret=secret,
        token_hash=hash_refresh_token(secret),
        family_id=family_id or uuid.uuid4(),
        expires_at=now() + timedelta(seconds=settings.refresh_token_ttl_s),
    )


def tokens_equal(a: str, b: str) -> bool:
    """Constant-time comparison, for anything compared outside the database."""
    return hmac.compare_digest(a, b)
