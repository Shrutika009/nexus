import pytest
from pydantic import ValidationError

from nexus.core.config import Settings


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
