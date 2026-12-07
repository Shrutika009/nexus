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

# RFC 7518 §3.2: for HS256 the key should be at least as long as the hash output.
MIN_JWT_SECRET_BYTES = 32
# Deliberately not a secret: a fixed key so local development and tests need no
# configuration. Rejected outside local/test by `Settings._check_auth`.
LOCAL_DEV_SIGNING_KEY = "nexus-insecure-local-development-signing-key"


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
    # RRF k and weights were chosen on the golden set's dev split only (nexus-eval
    # sweeps k in {10,30,60,100} x five weight ratios); the held-out test split is
    # the reported estimate. The textbook k=60, 1:1 scored 0.064 nDCG@10 lower on
    # test. Re-tune with `nexus-eval` after changing the embedding model or chunking.
    search_candidates: int = Field(default=50, ge=1, le=500)
    rrf_k: int = Field(default=10, ge=1)
    rrf_dense_weight: float = Field(default=0.25, ge=0)
    rrf_sparse_weight: float = Field(default=1.0, ge=0)
    hnsw_ef_search: int = Field(default=100, ge=1, le=1000)

    # --- caching (see docs/adr/0011-observability-and-caching.md) ---------------
    query_embedding_cache_ttl_s: int = Field(
        default=24 * 3600,
        ge=0,
        description="Cache query embeddings in Redis. Keyed by model version; 0 disables.",
    )
    retrieval_cache_ttl_s: int = Field(
        default=300,
        ge=0,
        description=(
            "Cache retrieval results per organization; invalidated when a document in "
            "that org changes, and expires after this long regardless. 0 disables."
        ),
    )

    # --- observability ------------------------------------------------------------
    otel_endpoint: str = Field(
        default="",
        description="OTLP/HTTP collector, e.g. http://jaeger:4318. Empty disables tracing.",
    )
    otel_sample_ratio: float = Field(default=1.0, ge=0, le=1)
    metrics_enabled: bool = Field(default=True, description="Serve Prometheus /metrics.")
    worker_metrics_port: int = Field(
        default=9101, ge=0, le=65535, description="Worker's Prometheus port; 0 disables."
    )

    # --- answering (see docs/adr/0008-generation-citations-streaming.md) ------
    llm_provider: Literal["ollama", "fake"] = "ollama"
    llm_temperature: float = Field(default=0.0, ge=0, le=2)
    llm_max_tokens: int = Field(default=800, ge=1)
    llm_timeout_s: float = Field(default=120.0, gt=0)
    llm_num_ctx: int = Field(
        default=8192, ge=512, description="Ollama context window; must fit prompt + answer."
    )
    answer_context_chunks: int = Field(
        default=6, ge=1, le=20, description="How many retrieved chunks are offered as sources."
    )
    answer_context_chars: int = Field(
        default=12_000, ge=500, description="Hard cap on the characters of source text in a prompt."
    )
    # The abstain gate; calibrated on the golden set by `nexus-eval-gen`.
    answer_min_hits: int = Field(default=1, ge=1)
    answer_min_similarity: float = Field(
        default=0.5,
        ge=0,
        le=1,
        description=(
            "Abstain when the nearest chunk's cosine similarity is below this. "
            "Scale depends on the embedding model; 0 disables the gate."
        ),
    )
    answer_heartbeat_s: float = Field(
        default=15.0,
        gt=0,
        description="Send an SSE keep-alive comment after this much silence in an answer stream.",
    )
    answer_require_citation: bool = Field(
        default=True,
        description="Replace an answer that cites nothing with an abstention.",
    )

    # --- auth (see docs/adr/0009-auth-and-rbac.md) -----------------------------
    jwt_secret: SecretStr = Field(
        default=SecretStr(""),
        description="HS256 signing key for access tokens. Required outside local/test.",
    )
    jwt_issuer: str = "nexus"
    access_token_ttl_s: int = Field(default=900, ge=60)
    refresh_token_ttl_s: int = Field(default=30 * 24 * 3600, ge=300)
    password_min_length: int = Field(default=12, ge=8)
    # Argon2id, OWASP's second recommended configuration (19 MiB, t=2, p=1).
    argon2_time_cost: int = Field(default=2, ge=1)
    argon2_memory_cost_kib: int = Field(default=19 * 1024, ge=8 * 1024)
    argon2_parallelism: int = Field(default=1, ge=1)
    db_app_role: str = Field(
        default="nexus_app",
        description=(
            "Non-superuser role each API request switches into, so Postgres row-level "
            "security applies even when the connection owns the tables. Empty disables it."
        ),
    )
    dev_org_header: bool = Field(
        default=False,
        description="local/test only: accept X-Org-ID instead of a token (no user, no roles).",
    )

    @model_validator(mode="after")
    def _check_chunking(self) -> Self:
        if not (self.chunk_overlap_tokens < self.chunk_target_tokens <= self.chunk_max_tokens):
            raise ValueError("need chunk_overlap_tokens < chunk_target_tokens <= chunk_max_tokens")
        return self

    @model_validator(mode="after")
    def _check_auth(self) -> Self:
        """Fail at startup, not at the first login, if signing isn't configured."""
        secret = self.jwt_secret.get_secret_value()
        if not secret:
            if self.env not in (Environment.LOCAL, Environment.TEST):
                raise ValueError("NEXUS_JWT_SECRET is required outside local/test")
        elif len(secret.encode()) < MIN_JWT_SECRET_BYTES:
            # RFC 7518 §3.2: an HMAC key shorter than the hash output weakens it.
            raise ValueError(
                f"NEXUS_JWT_SECRET must be at least {MIN_JWT_SECRET_BYTES} bytes "
                "(generate one with `openssl rand -hex 32`)"
            )
        return self

    @property
    def dev_org_header_enabled(self) -> bool:
        """Escape hatch for local development: name the tenant in ``X-Org-ID`` with no
        token, no user and no role. Never available outside local/test."""
        return self.dev_org_header and self.env in (Environment.LOCAL, Environment.TEST)

    @property
    def signing_key(self) -> str:
        """The signing key, with a fixed local/test fallback so tests need no secret.

        The fallback is long enough for HS256 but is published in this file, so
        ``_check_auth`` refuses to let it be used outside local/test.
        """
        return self.jwt_secret.get_secret_value() or LOCAL_DEV_SIGNING_KEY

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, v: object) -> object:
        return v.upper() if isinstance(v, str) else v


@lru_cache
def get_settings() -> Settings:
    # Required values come from the environment / .env.
    return Settings()
