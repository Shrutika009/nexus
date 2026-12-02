import pytest
from pydantic import SecretStr, ValidationError

from nexus.core.config import (
    LOCAL_DEV_SIGNING_KEY,
    MIN_JWT_SECRET_BYTES,
    Environment,
    Settings,
)


def test_database_and_redis_urls_are_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NEXUS_DATABASE_URL", raising=False)
    monkeypatch.delenv("NEXUS_REDIS_URL", raising=False)
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=None)
    missing = {e["loc"][0] for e in exc.value.errors()}
    assert missing == {"database_url", "redis_url"}


def test_reads_prefixed_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_DATABASE_URL", "postgresql+asyncpg://u:s3cret@h/db")
    monkeypatch.setenv("NEXUS_REDIS_URL", "redis://h:6379/0")
    monkeypatch.setenv("NEXUS_LLM_MODEL", "qwen2.5:7b-instruct")
    monkeypatch.setenv("NEXUS_LOG_LEVEL", "debug")

    s = Settings(_env_file=None)

    assert s.llm_model == "qwen2.5:7b-instruct"
    assert s.log_level == "DEBUG"
    assert s.database_url.get_secret_value().endswith("@h/db")


def test_secrets_are_not_leaked_in_repr(settings: Settings) -> None:
    assert "test:test" not in repr(settings)
    assert "test:test" not in str(settings.model_dump())


def test_a_short_jwt_secret_is_refused() -> None:
    # RFC 7518 §3.2: an HMAC key shorter than the hash output weakens HS256.
    with pytest.raises(ValidationError, match="at least 32 bytes"):
        Settings(
            _env_file=None,
            env=Environment.PRODUCTION,
            database_url=SecretStr("postgresql+asyncpg://u:p@h/d"),
            redis_url=SecretStr("redis://h"),
            jwt_secret=SecretStr("too-short"),
        )


def test_production_requires_a_jwt_secret() -> None:
    with pytest.raises(ValidationError, match="NEXUS_JWT_SECRET is required"):
        Settings(
            _env_file=None,
            env=Environment.PRODUCTION,
            database_url=SecretStr("postgresql+asyncpg://u:p@h/d"),
            redis_url=SecretStr("redis://h"),
        )


def test_local_falls_back_to_a_fixed_signing_key() -> None:
    local = Settings(
        _env_file=None,
        env=Environment.LOCAL,
        database_url=SecretStr("postgresql+asyncpg://u:p@h/d"),
        redis_url=SecretStr("redis://h"),
    )

    assert local.signing_key == LOCAL_DEV_SIGNING_KEY
    assert len(local.signing_key.encode()) >= MIN_JWT_SECRET_BYTES


def test_the_dev_org_header_is_impossible_outside_local_and_test() -> None:
    prod = Settings(
        _env_file=None,
        env=Environment.PRODUCTION,
        database_url=SecretStr("postgresql+asyncpg://u:p@h/d"),
        redis_url=SecretStr("redis://h"),
        jwt_secret=SecretStr("x" * 40),
        dev_org_header=True,  # asked for, and still refused
    )

    assert not prod.dev_org_header_enabled


def test_the_dev_org_header_is_off_unless_asked_for() -> None:
    local = Settings(
        _env_file=None,
        env=Environment.LOCAL,
        database_url=SecretStr("postgresql+asyncpg://u:p@h/d"),
        redis_url=SecretStr("redis://h"),
    )

    assert not local.dev_org_header_enabled
    assert local.model_copy(update={"dev_org_header": True}).dev_org_header_enabled
