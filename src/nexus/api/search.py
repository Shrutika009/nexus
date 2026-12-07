"""Search endpoint: hybrid (default), dense or keyword retrieval within the caller's org."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from nexus.api.deps import AnyRole, RetrievalCacheDep, SessionDep, SettingsDep, get_embedder
from nexus.auth import audit
from nexus.ingest.embedder import Embedder, EmbeddingConfigError, EmbeddingError
from nexus.retrieval.search import Mode, SearchConfig, search

router = APIRouter(prefix="/v1", tags=["search"])


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    k: int = Field(default=10, ge=1, le=50)
    mode: Mode = Mode.HYBRID
    document_ids: list[uuid.UUID] | None = Field(default=None, max_length=100)


class SearchHit(BaseModel):
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    document_title: str | None
    filename: str
    ordinal: int
    text: str
    page_start: int
    page_end: int
    heading_path: list[str]
    score: float = Field(description="RRF score (hybrid) or the retriever's own score")
    dense_rank: int | None
    sparse_rank: int | None


class SearchResponse(BaseModel):
    mode: Mode
    degraded: str | None = Field(
        description="Set when hybrid search fell back to keyword-only results"
    )
    hits: list[SearchHit]
    timings_ms: dict[str, float]


@router.post("/search")
async def search_chunks(
    *,
    body: SearchRequest,
    request: Request,
    caller: AnyRole,
    session: SessionDep,
    settings: SettingsDep,
    embedder: Annotated[Embedder, Depends(get_embedder)],
    cache: RetrievalCacheDep,
) -> SearchResponse:
    config = SearchConfig(
        candidates=settings.search_candidates,
        rrf_k=settings.rrf_k,
        dense_weight=settings.rrf_dense_weight,
        sparse_weight=settings.rrf_sparse_weight,
        ef_search=settings.hnsw_ef_search,
    )
    await audit.record(
        session,
        org_id=caller.org_id,
        action=audit.Action.SEARCH,
        actor_user_id=caller.user_id,
        actor_email=caller.email,
        request=request,
        detail={"query": body.query[:200], "mode": body.mode.value, "k": body.k},
    )
    await session.commit()
    try:
        result = await search(
            session,
            embedder,
            caller.org_id,
            body.query,
            k=body.k,
            mode=body.mode,
            config=config,
            document_ids=body.document_ids,
            cache=cache,
        )
    except (EmbeddingError, EmbeddingConfigError) as exc:  # dense-only mode can't degrade
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, f"embedding service unavailable: {exc}"
        ) from exc
    return SearchResponse(
        mode=result.mode,
        degraded=result.degraded,
        hits=[SearchHit.model_validate(h, from_attributes=True) for h in result.hits],
        timings_ms=result.timings_ms,
    )
