"""Password hashing with Argon2id.

Argon2id is the current first choice for password storage (OWASP, PHC winner):
memory-hard, so a GPU or ASIC buys an attacker much less than it would against
PBKDF2 or bcrypt. Parameters default to OWASP's second recommended profile
(19 MiB, t=2, p=1) and are configuration, because the right cost depends on the
hardware the API runs on.

Each hash records the parameters it was made with, so raising the cost later
does not invalidate existing passwords: :func:`verify` reports when a hash
should be rebuilt, and the login path rewrites it in place.
"""

import logging
from dataclasses import dataclass

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from nexus.core.config import Settings

log = logging.getLogger(__name__)

# Long enough to be unguessable, short enough that hashing can't be a DoS lever.
MAX_PASSWORD_BYTES = 1024


class PasswordTooLongError(ValueError):
    """Refused before hashing: an unbounded password is a free CPU burn."""


@dataclass(frozen=True, slots=True)
class VerifyResult:
    ok: bool
    needs_rehash: bool = False


def hasher(settings: Settings) -> PasswordHasher:
    return PasswordHasher(
        time_cost=settings.argon2_time_cost,
        memory_cost=settings.argon2_memory_cost_kib,
        parallelism=settings.argon2_parallelism,
    )


def hash_password(password: str, settings: Settings) -> str:
    _check_length(password)
    return hasher(settings).hash(password)


def verify_password(password: str, stored_hash: str, settings: Settings) -> VerifyResult:
    """Check a password. Never raises for a wrong password or an unreadable hash."""
    try:
        _check_length(password)
    except PasswordTooLongError:
        return VerifyResult(False)
    ph = hasher(settings)
    try:
        ph.verify(stored_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return VerifyResult(False)
    try:
        return VerifyResult(True, needs_rehash=ph.check_needs_rehash(stored_hash))
    except InvalidHashError:  # verified but unparseable: rebuild it anyway
        return VerifyResult(True, needs_rehash=True)


def _check_length(password: str) -> None:
    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        raise PasswordTooLongError(f"password exceeds {MAX_PASSWORD_BYTES} bytes")


def check_policy(password: str, settings: Settings) -> list[str]:
    """Reasons the password is unacceptable, or an empty list.

    Length only, deliberately: composition rules ("one capital, one symbol")
    push people towards predictable substitutions and are no longer recommended
    (NIST SP 800-63B). A breached-password check belongs here later.
    """
    problems = []
    if len(password) < settings.password_min_length:
        problems.append(f"password must be at least {settings.password_min_length} characters")
    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        problems.append(f"password must be at most {MAX_PASSWORD_BYTES} bytes")
    if password.strip() == "":
        problems.append("password must not be only whitespace")
    return problems
