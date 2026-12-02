"""Access tokens, refresh tokens, passwords and the role hierarchy."""

import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from pydantic import SecretStr

from nexus.auth.passwords import (
    MAX_PASSWORD_BYTES,
    PasswordTooLongError,
    check_policy,
    hash_password,
    verify_password,
)
from nexus.auth.tokens import (
    ALGORITHM,
    TokenError,
    decode_access_token,
    hash_refresh_token,
    issue_access_token,
    new_refresh_token,
)
from nexus.core.config import Settings
from nexus.db.models import Role

USER = uuid.uuid4()
ORG = uuid.uuid4()


def issue(settings: Settings, **over: object) -> str:
    fields: dict[str, object] = {
        "user_id": USER,
        "org_id": ORG,
        "role": Role.MEMBER,
        "email": "someone@example.com",
    }
    token, _ = issue_access_token(settings, **(fields | over))  # type: ignore[arg-type]
    return token


# --- the role hierarchy -------------------------------------------------------


def test_an_admin_covers_every_role() -> None:
    assert all(Role.ADMIN.covers(r) for r in Role)


def test_a_member_covers_a_viewer_but_not_an_admin() -> None:
    assert Role.MEMBER.covers(Role.VIEWER)
    assert Role.MEMBER.covers(Role.MEMBER)
    assert not Role.MEMBER.covers(Role.ADMIN)


def test_a_viewer_covers_only_itself() -> None:
    assert Role.VIEWER.covers(Role.VIEWER)
    assert not Role.VIEWER.covers(Role.MEMBER)
    assert not Role.VIEWER.covers(Role.ADMIN)


# --- access tokens ------------------------------------------------------------


def test_a_token_round_trips_its_claims(settings: Settings) -> None:
    claims = decode_access_token(settings, issue(settings))

    assert claims.user_id == USER
    assert claims.org_id == ORG
    assert claims.role is Role.MEMBER
    assert claims.email == "someone@example.com"
    assert claims.expires_at > datetime.now(UTC)


def test_a_token_signed_with_another_key_is_rejected(settings: Settings) -> None:
    other = settings.model_copy(update={"jwt_secret": SecretStr("b" * 40)})

    with pytest.raises(TokenError):
        decode_access_token(other, issue(settings))


def test_a_tampered_payload_is_rejected(settings: Settings) -> None:
    token = issue(settings)
    header, payload, signature = token.split(".")
    forged = f"{header}.{payload[:-4]}AAAA.{signature}"

    with pytest.raises(TokenError):
        decode_access_token(settings, forged)


def test_an_unsigned_token_is_rejected(settings: Settings) -> None:
    # The "alg: none" attack: only HS256 is accepted, so this cannot pass.
    unsigned = jwt.encode(
        {
            "sub": str(USER),
            "org": str(ORG),
            "role": "admin",
            "typ": "access",
            "iss": settings.jwt_issuer,
            "iat": 0,
            "exp": 9999999999,
            "jti": str(uuid.uuid4()),
            "email": "x@y.z",
        },
        key="",
        algorithm="none",
    )

    with pytest.raises(TokenError):
        decode_access_token(settings, unsigned)


def test_an_expired_token_is_rejected(settings: Settings) -> None:
    past = datetime.now(UTC) - timedelta(hours=1)
    expired = jwt.encode(
        {
            "sub": str(USER),
            "org": str(ORG),
            "role": "member",
            "typ": "access",
            "iss": settings.jwt_issuer,
            "iat": int(past.timestamp()),
            "exp": int(past.timestamp()) + 60,
            "jti": str(uuid.uuid4()),
            "email": "x@y.z",
        },
        settings.signing_key,
        algorithm=ALGORITHM,
    )

    with pytest.raises(TokenError, match="expired"):
        decode_access_token(settings, expired)


def test_a_token_from_another_issuer_is_rejected(settings: Settings) -> None:
    foreign = jwt.encode(
        {
            "sub": str(USER),
            "org": str(ORG),
            "role": "admin",
            "typ": "access",
            "iss": "somebody-else",
            "iat": 0,
            "exp": 9999999999,
            "jti": str(uuid.uuid4()),
            "email": "x@y.z",
        },
        settings.signing_key,
        algorithm=ALGORITHM,
    )

    with pytest.raises(TokenError):
        decode_access_token(settings, foreign)


def test_a_token_minted_for_another_purpose_cannot_be_replayed(settings: Settings) -> None:
    other_use = jwt.encode(
        {
            "sub": str(USER),
            "org": str(ORG),
            "role": "admin",
            "typ": "password-reset",
            "iss": settings.jwt_issuer,
            "iat": 0,
            "exp": 9999999999,
            "jti": str(uuid.uuid4()),
            "email": "x@y.z",
        },
        settings.signing_key,
        algorithm=ALGORITHM,
    )

    with pytest.raises(TokenError, match="not an access token"):
        decode_access_token(settings, other_use)


@pytest.mark.parametrize("junk", ["", "not.a.token", "a.b", "....", "Bearer xyz"])
def test_malformed_tokens_are_rejected_without_crashing(settings: Settings, junk: str) -> None:
    with pytest.raises(TokenError):
        decode_access_token(settings, junk)


def test_an_unknown_role_in_a_token_is_rejected(settings: Settings) -> None:
    bad_role = jwt.encode(
        {
            "sub": str(USER),
            "org": str(ORG),
            "role": "superuser",
            "typ": "access",
            "iss": settings.jwt_issuer,
            "iat": 0,
            "exp": 9999999999,
            "jti": str(uuid.uuid4()),
            "email": "x@y.z",
        },
        settings.signing_key,
        algorithm=ALGORITHM,
    )

    with pytest.raises(TokenError, match="malformed claims"):
        decode_access_token(settings, bad_role)


def test_each_token_has_its_own_id(settings: Settings) -> None:
    _, a = issue_access_token(settings, user_id=USER, org_id=ORG, role=Role.MEMBER, email="a@b.c")
    _, b = issue_access_token(settings, user_id=USER, org_id=ORG, role=Role.MEMBER, email="a@b.c")

    assert a.jti != b.jti


# --- refresh tokens -----------------------------------------------------------


def test_a_refresh_token_is_long_random_and_stored_only_as_a_hash(settings: Settings) -> None:
    token = new_refresh_token(settings)

    assert len(token.secret) >= 32
    assert token.token_hash == hash_refresh_token(token.secret)
    assert token.secret not in token.token_hash
    assert len(token.token_hash) == 64  # sha256 hex


def test_two_refresh_tokens_differ_and_start_separate_families(settings: Settings) -> None:
    a, b = new_refresh_token(settings), new_refresh_token(settings)

    assert a.secret != b.secret
    assert a.family_id != b.family_id


def test_a_rotated_token_stays_in_its_family(settings: Settings) -> None:
    first = new_refresh_token(settings)
    second = new_refresh_token(settings, family_id=first.family_id)

    assert second.family_id == first.family_id
    assert second.secret != first.secret


def test_a_refresh_token_expires_later_than_an_access_token(settings: Settings) -> None:
    assert settings.refresh_token_ttl_s > settings.access_token_ttl_s
    assert new_refresh_token(settings).expires_at > datetime.now(UTC)


# --- passwords ----------------------------------------------------------------


def test_a_password_verifies_against_its_own_hash(settings: Settings) -> None:
    stored = hash_password("correct horse battery staple", settings)

    assert verify_password("correct horse battery staple", stored, settings).ok
    assert not verify_password("Correct horse battery staple", stored, settings).ok


def test_the_hash_is_argon2id_and_does_not_contain_the_password(settings: Settings) -> None:
    stored = hash_password("hunter2hunter2", settings)

    assert stored.startswith("$argon2id$")
    assert "hunter2" not in stored


def test_the_same_password_hashes_differently_every_time(settings: Settings) -> None:
    assert hash_password("same password", settings) != hash_password("same password", settings)


def test_an_unreadable_stored_hash_is_a_failed_login_not_a_crash(settings: Settings) -> None:
    assert not verify_password("anything", "not-a-hash", settings).ok
    assert not verify_password("anything", "", settings).ok


def test_raising_the_cost_marks_existing_hashes_for_rehash(settings: Settings) -> None:
    cheap = settings.model_copy(update={"argon2_time_cost": 1})
    stored = hash_password("a long enough password", cheap)

    dearer = settings.model_copy(update={"argon2_time_cost": 3})
    result = verify_password("a long enough password", stored, dearer)

    assert result.ok
    assert result.needs_rehash


def test_an_absurdly_long_password_is_refused_before_hashing(settings: Settings) -> None:
    with pytest.raises(PasswordTooLongError):
        hash_password("x" * (MAX_PASSWORD_BYTES + 1), settings)

    stored = hash_password("a long enough password", settings)
    assert not verify_password("x" * (MAX_PASSWORD_BYTES + 1), stored, settings).ok


@pytest.mark.parametrize("password", ["short", "", "           "])
def test_the_policy_rejects_weak_passwords(settings: Settings, password: str) -> None:
    assert check_policy(password, settings)


def test_the_policy_accepts_a_long_passphrase(settings: Settings) -> None:
    assert check_policy("a reasonably long passphrase", settings) == []


def test_the_policy_does_not_demand_symbols_or_capitals(settings: Settings) -> None:
    # NIST SP 800-63B advises against composition rules.
    assert check_policy("allsmallnoscharacters", settings) == []
