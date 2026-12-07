"""Answering: retrieve, decide whether to answer at all, generate, verify.

The order matters and is the same for both the streaming and the non-streaming
path:

1. **Retrieve** with the production hybrid retriever, scoped to one org.
2. **Gate.** If nothing was retrieved, or the nearest chunk is too far from the
   question, abstain *without calling the model*. An LLM given irrelevant
   sources is exactly where fabrication comes from, and skipping it is also the
   cheapest path.
3. **Generate** from numbered sources (:mod:`nexus.generation.prompt`).
4. **Verify.** Fabricated citations are stripped; an answer that cites nothing
   is downgraded to an abstention when ``answer_require_citation`` is set.

Both paths share :func:`plan` and :func:`finish`, so a change to the gate or
the verification applies to both.
"""

import asyncio
import logging
import secrets
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession

from nexus.cache import RetrievalCache
from nexus.core.config import Settings
from nexus.generation.citations import (
    ABSTENTION,
    CitationCheck,
    CitationFilter,
    check_citations,
)
from nexus.generation.prompt import Source, build_messages, select_sources
from nexus.generation.provider import (
    GenerationOptions,
    LLMError,
    LLMProvider,
    Message,
    collect,
)
from nexus.ingest.embedder import Embedder
from nexus.observability.metrics import ANSWERS, observe_stage
from nexus.observability.tracing import tracer
from nexus.retrieval.search import Mode, SearchConfig, SearchResult, search

log = logging.getLogger(__name__)

NO_SOURCES = "I don't know based on the available documents: nothing relevant was found."


@dataclass(frozen=True, slots=True)
class Plan:
    """What retrieval produced, and whether it is worth asking the model."""

    retrieval: SearchResult
    sources: list[Source]
    messages: list[Message]
    abstain_reason: str | None

    @property
    def should_generate(self) -> bool:
        return self.abstain_reason is None


@dataclass(slots=True)
class Answer:
    answer: str
    abstained: bool
    sources: list[Source]
    cited: tuple[int, ...]
    fabricated: tuple[int, ...]
    mode: Mode
    degraded: str | None
    warnings: list[str] = field(default_factory=list)
    timings_ms: dict[str, float] = field(default_factory=dict)
    top_similarity: float | None = None


def _options(settings: Settings) -> GenerationOptions:
    return GenerationOptions(
        temperature=settings.llm_temperature,
        max_tokens=settings.llm_max_tokens,
        num_ctx=settings.llm_num_ctx,
    )


def gate(result: SearchResult, settings: Settings) -> str | None:
    """Why this question should not be put to the model, or ``None`` to proceed."""
    if len(result.hits) < settings.answer_min_hits:
        return "no relevant documents were retrieved"
    sim = result.top_similarity
    if sim is not None and settings.answer_min_similarity and sim < settings.answer_min_similarity:
        return (
            f"the closest passage scored {sim:.2f}, below the "
            f"{settings.answer_min_similarity:.2f} confidence threshold"
        )
    return None


async def plan(
    session: AsyncSession,
    embedder: Embedder,
    llm: LLMProvider,
    org_id: uuid.UUID,
    question: str,
    *,
    settings: Settings,
    mode: Mode = Mode.HYBRID,
    document_ids: Sequence[uuid.UUID] | None = None,
    cache: RetrievalCache | None = None,
    nonce: str | None = None,
) -> Plan:
    """Steps 1 and 2: retrieve and apply the confidence gate."""
    result = await search(
        session,
        embedder,
        org_id,
        question,
        k=settings.answer_context_chunks,
        mode=mode,
        config=SearchConfig(
            candidates=settings.search_candidates,
            rrf_k=settings.rrf_k,
            dense_weight=settings.rrf_dense_weight,
            sparse_weight=settings.rrf_sparse_weight,
            ef_search=settings.hnsw_ef_search,
        ),
        document_ids=document_ids,
        cache=cache,
    )
    sources = select_sources(
        result.hits,
        max_chunks=settings.answer_context_chunks,
        max_chars=settings.answer_context_chars,
    )
    reason = gate(result, settings)
    messages = (
        []
        if reason
        else build_messages(
            question,
            sources,
            max_chars=settings.answer_context_chars,
            nonce=nonce or secrets.token_hex(4),
        )
    )
    return Plan(retrieval=result, sources=sources, messages=messages, abstain_reason=reason)


def record(answer: "Answer") -> "Answer":
    """Count the outcome and observe the answer's stage timings."""
    ANSWERS.labels("abstained" if answer.abstained else "answered").inc()
    for stage in ("ttft", "generation", "total"):
        if (ms := answer.timings_ms.get(stage)) is not None:
            observe_stage(f"answer_{stage}", ms / 1000)
    return answer


def abstention(p: Plan, *, reason: str, timings: dict[str, float]) -> Answer:
    return Answer(
        answer=NO_SOURCES if not p.sources else ABSTENTION,
        abstained=True,
        sources=p.sources,
        cited=(),
        fabricated=(),
        mode=p.retrieval.mode,
        degraded=p.retrieval.degraded,
        warnings=[f"abstained: {reason}"],
        timings_ms=timings,
        top_similarity=p.retrieval.top_similarity,
    )


def finish(p: Plan, check: CitationCheck, settings: Settings, timings: dict[str, float]) -> Answer:
    """Step 4: turn a verified generation into the answer that is served."""
    warnings: list[str] = []
    text, abstained = check.text, check.abstained
    if check.fabricated:
        # Already removed from `text`; recorded so the eval can count them.
        cites = ", ".join(f"[{n}]" for n in check.fabricated)
        warnings.append(f"removed {cites}: no such source was retrieved")
        log.warning(
            "model cited sources it was not given",
            extra={"fabricated": list(check.fabricated), "sources": len(p.sources)},
        )
    if not text.strip():
        text, abstained = ABSTENTION, True
        warnings.append("abstained: the model returned nothing usable")
    elif not abstained and not check.cited and settings.answer_require_citation:
        # An uncited answer cannot be traced to a document, which is the one
        # thing this system promises. Treated as a failure to answer.
        text, abstained = ABSTENTION, True
        warnings.append("abstained: the model's answer cited no source")
    return Answer(
        answer=text,
        abstained=abstained,
        sources=p.sources,
        cited=check.cited,
        fabricated=check.fabricated,
        mode=p.retrieval.mode,
        degraded=p.retrieval.degraded,
        warnings=warnings,
        timings_ms=timings,
        top_similarity=p.retrieval.top_similarity,
    )


async def answer_question(
    session: AsyncSession,
    embedder: Embedder,
    llm: LLMProvider,
    org_id: uuid.UUID,
    question: str,
    *,
    settings: Settings,
    mode: Mode = Mode.HYBRID,
    document_ids: Sequence[uuid.UUID] | None = None,
    cache: RetrievalCache | None = None,
) -> Answer:
    """Answer in one response. Raises :class:`LLMError` if generation fails."""
    t0 = time.perf_counter()
    p = await plan(
        session,
        embedder,
        llm,
        org_id,
        question,
        settings=settings,
        mode=mode,
        document_ids=document_ids,
        cache=cache,
    )
    timings = dict(p.retrieval.timings_ms)
    timings["retrieval"] = timings.pop("total", 0.0)
    if p.abstain_reason:
        timings["total"] = round((time.perf_counter() - t0) * 1000, 1)
        return record(abstention(p, reason=p.abstain_reason, timings=timings))

    t1 = time.perf_counter()
    with tracer.start_as_current_span("answer.generate"):
        async with asyncio.timeout(settings.llm_timeout_s):
            raw = await collect(llm, p.messages, _options(settings))
    timings["generation"] = round((time.perf_counter() - t1) * 1000, 1)
    timings["total"] = round((time.perf_counter() - t0) * 1000, 1)
    return record(finish(p, check_citations(raw, len(p.sources)), settings, timings))


@dataclass(frozen=True, slots=True)
class Delta:
    """A piece of answer text, already citation-checked."""

    text: str


async def stream_answer(
    session: AsyncSession,
    embedder: Embedder,
    llm: LLMProvider,
    org_id: uuid.UUID,
    question: str,
    *,
    settings: Settings,
    mode: Mode = Mode.HYBRID,
    document_ids: Sequence[uuid.UUID] | None = None,
    cache: RetrievalCache | None = None,
) -> AsyncIterator[Plan | Delta | Answer]:
    """Answer incrementally.

    Yields the :class:`Plan` first (so a caller can show the sources before any
    text arrives), then :class:`Delta` pieces, then exactly one :class:`Answer`.
    Abandoning the iterator cancels generation.
    """
    t0 = time.perf_counter()
    p = await plan(
        session,
        embedder,
        llm,
        org_id,
        question,
        settings=settings,
        mode=mode,
        document_ids=document_ids,
        cache=cache,
    )
    timings = dict(p.retrieval.timings_ms)
    timings["retrieval"] = timings.pop("total", 0.0)
    yield p
    if p.abstain_reason:
        timings["total"] = round((time.perf_counter() - t0) * 1000, 1)
        a = record(abstention(p, reason=p.abstain_reason, timings=timings))
        yield Delta(a.answer)
        yield a
        return

    t1 = time.perf_counter()
    filt = CitationFilter(len(p.sources))
    sent: list[str] = []
    first_token_at: float | None = None
    # Not start_as_current_span: this generator yields mid-span, and a span made
    # "current" here would leak into the consumer's context between yields.
    span = tracer.start_span("answer.generate")
    try:
        async with asyncio.timeout(settings.llm_timeout_s):
            async for piece in llm.stream(p.messages, _options(settings)):
                for safe in filt.feed(piece):
                    if first_token_at is None:
                        first_token_at = time.perf_counter()
                    sent.append(safe)
                    yield Delta(safe)
            for safe in filt.close():
                sent.append(safe)
                yield Delta(safe)
    except TimeoutError as exc:
        span.record_exception(exc)
        raise LLMError(f"generation exceeded {settings.llm_timeout_s}s") from exc
    finally:
        span.end()

    if first_token_at is not None:
        timings["ttft"] = round((first_token_at - t0) * 1000, 1)
    timings["generation"] = round((time.perf_counter() - t1) * 1000, 1)
    timings["total"] = round((time.perf_counter() - t0) * 1000, 1)
    final = record(finish(p, filt.result("".join(sent)), settings, timings))
    # `final.answer` can differ from the pieces already sent (an uncited answer
    # becomes an abstention), so clients must render the final payload.
    yield final
