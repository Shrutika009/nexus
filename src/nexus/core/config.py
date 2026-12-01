"""Application settings (12-factor: everything comes from the environment).

Every variable is prefixed with ``NEXUS_``. A local ``.env`` file is read for
convenience; see ``.env.example``. Nothing secret has a default here: the
database URL is required and is held as a ``SecretStr`` so it never ends up in
logs or reprs.
"""

from enum import StrEnum
from functools import lru_cache
from typing import Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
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

    # --- object storage (S3 API: SeaweedFS locally, S3 in prod) ----------
    s3_endpoint_url: str | None = Field(
        default=None, description="Unset for AWS S3; set for SeaweedFS/MinIO/etc."
    )
    s3_region: str = "us-east-1"
    s3_bucket: str = "nexus-documents"
    s3_access_key_id: SecretStr | None = None
    s3_secret_access_key: SecretStr | None = None
    s3_create_bucket: bool = Field(
        default=False, description="Create the bucket on startup (local dev only)."
    )

    # --- upload ------------------------------------------------------------
    max_upload_bytes: int = Field(default=50 * 1024 * 1024, ge=1)
    max_pdf_pages: int = Field(default=2000, ge=1)

    # --- ingestion worker --------------------------------------------------
    ingest_queue_name: str = "nexus:ingest"
    worker_concurrency: int = Field(default=4, ge=1)
    ingest_max_tries: int = Field(default=5, ge=1)
    ingest_job_timeout_s: int = Field(default=900, ge=10)
    ingest_retry_base_s: float = Field(default=5.0, gt=0)
    ingest_retry_max_s: float = Field(default=300.0, gt=0)
    reconcile_pending_after_s: int = Field(
        default=120,
        ge=1,
        description="A document pending this long with no queued job is re-enqueued.",
    )

    # --- chunking (see docs/adr/0005-chunking-strategy.md) --------------------
    chunk_max_tokens: int = Field(default=700, ge=50)
    chunk_target_tokens: int = Field(default=550, ge=25)
    chunk_overlap_tokens: int = Field(default=80, ge=0)
    chunk_min_section_tokens: int = Field(default=150, ge=0)

    # --- models (swappable; see docs/adr/0004-llm-and-embedding-models.md) --
    ollama_base_url: str = "http://localhost:11434"
    llm_model: str = "llama3.1:8b"
    embedding_provider: Literal["ollama", "fake"] = "ollama"
    embedding_model: str = "nomic-embed-text"
    embedding_dim: int = Field(default=768, ge=1)
    embedding_batch_size: int = Field(default=32, ge=1)
    # nomic-embed-text is trained with task prefixes; other models want "".
    embedding_document_prefix: str = "search_document: "
    embedding_query_prefix: str = "search_query: "
    embedding_timeout_s: float = Field(default=120.0, gt=0)
    fake_embedding_delay_s: float = Field(
        default=0.0, ge=0, description="Test-only: slow down the fake embedder (crash testing)."
    )

    # --- search (see docs/adr/0007-hybrid-retrieval-and-evaluation.md) ---------
    # Defaults are fixed a priori (RRF k=60 from Cormack et al., 2009; equal
    # weights), not tuned on the golden set; the eval reports a sensitivity sweep.
    search_candidates: int = Field(default=50, ge=1, le=500)
    rrf_k: int = Field(default=60, ge=1)
    rrf_dense_weight: float = Field(default=1.0, ge=0)
    rrf_sparse_weight: float = Field(default=1.0, ge=0)
    hnsw_ef_search: int = Field(default=100, ge=1, le=1000)

    @model_validator(mode="after")
    def _check_chunking(self) -> Self:
        if not (self.chunk_overlap_tokens < self.chunk_target_tokens <= self.chunk_max_tokens):
            raise ValueError("need chunk_overlap_tokens < chunk_target_tokens <= chunk_max_tokens")
        return self

    @property
    def dev_org_header_enabled(self) -> bool:
        """Until real auth lands (Phase 4), the org comes from a header in local/test only."""
        return self.env in (Environment.LOCAL, Environment.TEST)

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, v: object) -> object:
        return v.upper() if isinstance(v, str) else v


@lru_cache
def get_settings() -> Settings:
    # Required values come from the environment / .env.
    return Settings()
