"""Answering endpoints: one JSON response, or Server-Sent Events.

SSE rather than WebSockets: answering is one request and a one-way stream of
text, which is exactly what SSE is for, and it survives proxies, reconnects and
``curl`` without a protocol upgrade (docs/adr/0008-generation-citations-streaming.md).
"""

import asyncio
import contextlib
import json
import logging
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from nexus.api.deps import (
    AnyRole,
    Principal,
    RetrievalCacheDep,
    SessionDep,
    SettingsDep,
    get_embedder,
    get_llm,
)
from nexus.auth import audit
from nexus.db.tenant import bind_tenant
from nexus.generation.answer import Answer, Delta, Plan, answer_question, stream_answer
from nexus.generation.prompt import Source
from nexus.generation.provider import LLMConfigError, LLMError, LLMProvider
from nexus.ingest.embedder import Embedder, EmbeddingConfigError, EmbeddingError
from nexus.observability.metrics import ANSWER_STREAMS, ANSWERS
from nexus.retrieval.search import Mode

router = APIRouter(prefix="/v1", tags=["answers"])
log = logging.getLogger(__name__)


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    mode: Mode = Mode.HYBRID
    document_ids: list[uuid.UUID] | None = Field(
        default=None, max_length=100, description="Restrict the answer to these documents."
    )


class SourceOut(BaseModel):
    index: int = Field(description="The number the answer cites, e.g. 1 for [1]")
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    filename: str
    document_title: str | None
    page_start: int
    page_end: int
    heading_path: list[str]
    text: str

    @classmethod
    def of(cls, s: Source) -> "SourceOut":
        h = s.hit
        return cls(
            index=s.index,
            chunk_id=h.chunk_id,
            document_id=h.document_id,
            filename=h.filename,
            document_title=h.document_title,
            page_start=h.page_start,
            page_end=h.page_end,
            heading_path=h.heading_path,
            text=h.text,
        )


class AnswerOut(BaseModel):
    answer: str
    abstained: bool = Field(description="True when the sources did not support an answer")
    cited: list[int] = Field(description="Source numbers the answer actually cites")
    sources: list[SourceOut]
    mode: Mode
    degraded: str | None = None
    warnings: list[str] = Field(
        default_factory=list, description="Citations removed, abstention reasons"
    )
    timings_ms: dict[str, float] = Field(default_factory=dict)

    @classmethod
    def of(cls, a: Answer) -> "AnswerOut":
        return cls(
            answer=a.answer,
            abstained=a.abstained,
            cited=list(a.cited),
            sources=[SourceOut.of(s) for s in a.sources],
            mode=a.mode,
            degraded=a.degraded,
            warnings=a.warnings,
            timings_ms=a.timings_ms,
        )


EmbedderDep = Annotated[Embedder, Depends(get_embedder)]
LlmDep = Annotated[LLMProvider, Depends(get_llm)]


def _unavailable(exc: Exception) -> HTTPException:
    return HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        f"the language model is unavailable: {exc}",
        headers={"Retry-After": "10"},
    )


@router.post("/answers", response_model=AnswerOut)
async def ask(
    *,
    body: AskRequest,
    request: Request,
    caller: AnyRole,
    session: SessionDep,
    settings: SettingsDep,
    embedder: EmbedderDep,
    llm: LlmDep,
    cache: RetrievalCacheDep,
) -> AnswerOut:
    """Answer a question from this org's documents, with citations.

    Returns an abstention rather than a guess when retrieval finds nothing
    relevant, and every ``[n]`` in the answer is guaranteed to refer to one of
    the returned sources.
    """
    await _audit_question(session, caller, request, body)
    try:
        answer = await answer_question(
            session,
            embedder,
            llm,
            caller.org_id,
            body.question,
            settings=settings,
            mode=body.mode,
            document_ids=body.document_ids,
            cache=cache,
        )
    except (LLMError, LLMConfigError) as exc:
        ANSWERS.labels("error").inc()
        raise _unavailable(exc) from exc
    except (EmbeddingError, EmbeddingConfigError) as exc:  # only reachable in dense-only mode
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, f"embedding service unavailable: {exc}"
        ) from exc
    return AnswerOut.of(answer)


async def _audit_question(
    session: AsyncSession, caller: Principal, request: Request, body: AskRequest
) -> None:
    """Record who asked what, before the answer is produced, so an abandoned
    stream is still accounted for."""
    await audit.record(
        session,
        org_id=caller.org_id,
        action=audit.Action.ANSWER,
        actor_user_id=caller.user_id,
        actor_email=caller.email,
        request=request,
        detail={
            "question": body.question[:500],
            "mode": body.mode.value,
            "document_ids": [str(d) for d in body.document_ids or []][:20],
        },
    )
    await session.commit()


# An SSE comment line: clients ignore it, proxies see traffic.
HEARTBEAT = b": keep-alive\n\n"


async def with_heartbeat(source: AsyncIterator[bytes], *, every_s: float) -> AsyncGenerator[bytes]:
    """Pass ``source`` through, sending a heartbeat after ``every_s`` of silence.

    A model that is loading or slow on CPU can be silent for minutes after the
    sources are sent, and proxies close connections that look idle (nginx after
    ``proxy_read_timeout``). ``source`` runs to completion in its own task, so
    timeouts inside it keep working; closing this generator (the client went
    away) cancels that task, which cancels generation.
    """
    queue: asyncio.Queue[bytes | None] = asyncio.Queue()

    async def pump() -> None:
        try:
            async for chunk in source:
                queue.put_nowait(chunk)
        finally:
            queue.put_nowait(None)

    task = asyncio.create_task(pump())
    try:
        while True:
            try:
                chunk = await asyncio.wait_for(queue.get(), every_s)
            except TimeoutError:
                yield HEARTBEAT
                continue
            if chunk is None:
                break
            yield chunk
        await task  # surface anything the source raised
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def sse(event: str, data: dict[str, Any]) -> bytes:
    """One Server-Sent Event. JSON is compact and newline-free, so it is always one `data:` line."""
    payload = json.dumps(data, separators=(",", ":"), default=str)
    return f"event: {event}\ndata: {payload}\n\n".encode()


@router.post(
    "/answers/stream",
    response_class=StreamingResponse,
    responses={
        200: {
            "content": {"text/event-stream": {}},
            "description": (
                "Events in order: `meta` (sources), `delta` (text, repeated), "
                "`done` (verified answer) or `error`."
            ),
        }
    },
)
async def ask_streaming(
    *,
    body: AskRequest,
    request: Request,
    caller: AnyRole,
    session: SessionDep,
    settings: SettingsDep,
    embedder: EmbedderDep,
    llm: LlmDep,
    cache: RetrievalCacheDep,
) -> StreamingResponse:
    """Stream an answer as Server-Sent Events.

    Event sequence: `meta` once, `delta` zero or more times, then exactly one
    `done` or `error`. Clients should render `done.answer` as the final text:
    an answer that cited nothing is replaced by an abstention after the fact.

    Disconnecting cancels generation. Text in `delta` events is already
    citation-checked, so a fabricated `[9]` never reaches the client.
    """

    await _audit_question(session, caller, request, body)
    org_id = caller.org_id

    async def produce() -> AsyncIterator[bytes]:
        # A new session, not the request-scoped one: FastAPI closes dependency
        # sessions before the response body is streamed. It must be bound to the
        # tenant explicitly, exactly as the dependency would have.
        sessionmaker = request.app.state.sessionmaker
        ANSWER_STREAMS.inc()
        try:
            async with sessionmaker() as own:
                await bind_tenant(own, org_id, settings)
                async for item in stream_answer(
                    own,
                    embedder,
                    llm,
                    org_id,
                    body.question,
                    settings=settings,
                    mode=body.mode,
                    document_ids=body.document_ids,
                    cache=cache,
                ):
                    match item:
                        case Plan():
                            yield sse(
                                "meta",
                                {
                                    "mode": item.retrieval.mode,
                                    "degraded": item.retrieval.degraded,
                                    "sources": [
                                        SourceOut.of(s).model_dump(mode="json")
                                        for s in item.sources
                                    ],
                                },
                            )
                        case Delta():
                            yield sse("delta", {"text": item.text})
                        case Answer():
                            yield sse("done", AnswerOut.of(item).model_dump(mode="json"))
        except (LLMError, LLMConfigError, EmbeddingError, EmbeddingConfigError) as exc:
            # The status line is long gone, so the failure is an event, not a 503.
            log.warning("answer stream failed", exc_info=True)
            ANSWERS.labels("error").inc()
            yield sse("error", {"detail": f"{type(exc).__name__}: {exc}"})
        except Exception:
            log.exception("answer stream failed unexpectedly")
            ANSWERS.labels("error").inc()
            yield sse("error", {"detail": "internal error"})
        finally:
            ANSWER_STREAMS.dec()

    return StreamingResponse(
        with_heartbeat(produce(), every_s=settings.answer_heartbeat_s),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # nginx must not buffer the stream
        },
    )
