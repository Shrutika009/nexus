"""Application settings (12-factor: everything comes from the environment).

Every variable is prefixed with ``NEXUS_``. A local ``.env`` file is read for
convenience; see ``.env.example``. Nothing secret has a default here: the
database URL is required and is held as a ``SecretStr`` so it never ends up in
logs or reprs.
"""

from enum import StrEnum
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Environment(StrEnum):
    LOCAL = "local"
    TEST = "test"
    STAGING = "staging"
    PRODUCTION = "production"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="NEXUS_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- runtime -------------------------------------------------------
    env: Environment = Environment.LOCAL
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_json: bool = True

    # --- infrastructure (required, no defaults) ---------------------------
    database_url: SecretStr = Field(
        description="SQLAlchemy async URL, e.g. postgresql+asyncpg://user:pass@host:5432/db",
    )
    redis_url: SecretStr = Field(description="e.g. redis://localhost:6379/0")

    db_pool_size: int = Field(default=10, ge=1)
    db_max_overflow: int = Field(default=10, ge=0)
    readiness_timeout_s: float = Field(default=2.0, gt=0)

    # --- models (swappable; see docs/adr/0004-llm-and-embedding-models.md) --
    ollama_base_url: str = "http://localhost:11434"
    llm_model: str = "llama3.1:8b"
    embedding_model: str = "nomic-embed-text"
    embedding_dim: int = Field(default=768, ge=1)

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, v: object) -> object:
        return v.upper() if isinstance(v, str) else v


@lru_cache
def get_settings() -> Settings:
    # Required values come from the environment / .env.
    return Settings()
