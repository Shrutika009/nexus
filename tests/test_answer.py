"""Answering: the confidence gate, verification, and the streaming contract."""

import asyncio
import uuid
from collections.abc import AsyncIterator, Sequence

import pytest

from nexus.core.config import Settings
from nexus.generation import answer as answer_mod
from nexus.generation.answer import Answer, Delta, Plan, answer_question, gate, stream_answer
from nexus.generation.citations import ABSTENTION
from nexus.generation.provider import FakeLLM, GenerationOptions, LLMError, Message
from nexus.ingest.embedder import FakeEmbedder
from nexus.retrieval.search import Hit, Mode, SearchResult
from tests.test_prompt import hit


def result(hits: Sequence[Hit], *, similarity: float | None = 0.9) -> SearchResult:
    return SearchResult(
        hits=list(hits),
        mode=Mode.HYBRID,
        timings_ms={"total": 1.0},
        top_similarity=similarity,
    )


@pytest.fixture
def answering(settings: Settings) -> Settings:
    return settings.model_copy(update={"answer_min_similarity": 0.5, "llm_timeout_s": 5.0})


@pytest.fixture
def retrieved(monkeypatch: pytest.MonkeyPatch) -> list[SearchResult]:
    """Replace retrieval with a scripted result, so answering is tested on its own."""
    box: list[SearchResult] = [result([hit("Carry-over is capped at five days.")])]

    async def fake_search(*_args: object, **_kwargs: object) -> SearchResult:
        return box[0]

    monkeypatch.setattr(answer_mod, "search", fake_search)
    return box


async def ask(llm: FakeLLM, settings: Settings) -> Answer:
    return await answer_question(
        None,  # type: ignore[arg-type]  # retrieval is patched; no session is used
        FakeEmbedder(8),
        llm,
        uuid.uuid4(),
        "How much leave carries over?",
        settings=settings,
    )


# --- the gate -----------------------------------------------------------------


def test_the_gate_stops_a_question_with_no_hits(answering: Settings) -> None:
    assert gate(result([]), answering) == "no relevant documents were retrieved"


def test_the_gate_stops_a_question_whose_best_match_is_too_far(answering: Settings) -> None:
    reason = gate(result([hit("unrelated")], similarity=0.11), answering)

    assert reason is not None
    assert "0.11" in reason


def test_the_gate_allows_a_close_match(answering: Settings) -> None:
    assert gate(result([hit("relevant")], similarity=0.77), answering) is None


def test_the_gate_cannot_judge_keyword_only_results(answering: Settings) -> None:
    # Dense search was unavailable, so there is no similarity to threshold:
    # answering proceeds on keyword results rather than refusing everything.
    assert gate(result([hit("relevant")], similarity=None), answering) is None


def test_a_zero_threshold_disables_the_similarity_gate(answering: Settings) -> None:
    off = answering.model_copy(update={"answer_min_similarity": 0.0})

    assert gate(result([hit("x")], similarity=0.01), off) is None


async def test_abstaining_never_calls_the_model(
    retrieved: list[SearchResult], answering: Settings
) -> None:
    retrieved[0] = result([], similarity=None)
    llm = FakeLLM(["The answer is 42 [1]."])

    answer = await ask(llm, answering)

    assert llm.calls == []
    assert answer.abstained
    assert "nothing relevant was found" in answer.answer


# --- verification -------------------------------------------------------------


async def test_a_cited_answer_is_served_as_written(
    retrieved: list[SearchResult], answering: Settings
) -> None:
    answer = await ask(FakeLLM(["Five days carry over [1]."]), answering)

    assert answer.answer == "Five days carry over [1]."
    assert answer.cited == (1,)
    assert not answer.abstained
    assert answer.warnings == []
    assert answer.timings_ms["generation"] >= 0


async def test_a_fabricated_citation_is_removed_and_reported(
    retrieved: list[SearchResult], answering: Settings
) -> None:
    answer = await ask(FakeLLM(["Five days carry over [1], per policy [4]."]), answering)

    assert "[4]" not in answer.answer
    assert answer.fabricated == (4,)
    assert any("removed [4]" in w for w in answer.warnings)


async def test_an_answer_that_cites_nothing_becomes_an_abstention(
    retrieved: list[SearchResult], answering: Settings
) -> None:
    answer = await ask(FakeLLM(["Five days carry over."]), answering)

    assert answer.answer == ABSTENTION
    assert answer.abstained
    assert any("cited no source" in w for w in answer.warnings)


async def test_requiring_citations_can_be_turned_off(
    retrieved: list[SearchResult], answering: Settings
) -> None:
    lenient = answering.model_copy(update={"answer_require_citation": False})

    answer = await ask(FakeLLM(["Five days carry over."]), lenient)

    assert answer.answer == "Five days carry over."
    assert not answer.abstained


async def test_an_empty_generation_becomes_an_abstention(
    retrieved: list[SearchResult], answering: Settings
) -> None:
    answer = await ask(FakeLLM([""]), answering)

    assert answer.abstained
    assert "returned nothing usable" in " ".join(answer.warnings)


async def test_the_models_own_refusal_is_passed_through(
    retrieved: list[SearchResult], answering: Settings
) -> None:
    answer = await ask(FakeLLM([ABSTENTION]), answering)

    assert answer.abstained
    assert answer.answer == ABSTENTION
    assert answer.warnings == []  # it declined properly; nothing was corrected


# --- streaming ----------------------------------------------------------------


async def drain(llm: FakeLLM, settings: Settings) -> tuple[list[Plan | Delta | Answer], str]:
    items = [
        item
        async for item in stream_answer(
            None,  # type: ignore[arg-type]
            FakeEmbedder(8),
            llm,
            uuid.uuid4(),
            "How much leave carries over?",
            settings=settings,
        )
    ]
    return items, "".join(i.text for i in items if isinstance(i, Delta))


async def test_the_stream_is_a_plan_then_text_then_exactly_one_answer(
    retrieved: list[SearchResult], answering: Settings
) -> None:
    items, text = await drain(FakeLLM(["Five days carry over [1]."]), answering)

    assert isinstance(items[0], Plan)
    assert isinstance(items[-1], Answer)
    assert sum(isinstance(i, Answer) for i in items) == 1
    assert sum(isinstance(i, Delta) for i in items) > 1  # genuinely incremental
    assert text == "Five days carry over [1]."


async def test_the_plan_arrives_before_any_text_so_sources_can_be_shown(
    retrieved: list[SearchResult], answering: Settings
) -> None:
    items, _ = await drain(FakeLLM(["Five days [1]."]), answering)
    plan = items[0]

    assert isinstance(plan, Plan)
    assert [s.index for s in plan.sources] == [1]
    assert plan.should_generate


async def test_time_to_first_token_is_measured(
    retrieved: list[SearchResult], answering: Settings
) -> None:
    items, _ = await drain(FakeLLM(["Five days [1]."]), answering)
    final = items[-1]

    assert isinstance(final, Answer)
    assert final.timings_ms["ttft"] <= final.timings_ms["total"]


async def test_a_streamed_answer_with_no_citation_is_corrected_in_the_final_payload(
    retrieved: list[SearchResult], answering: Settings
) -> None:
    items, text = await drain(FakeLLM(["Five days carry over."]), answering)
    final = items[-1]

    assert text == "Five days carry over."  # already sent; cannot be unsent
    assert isinstance(final, Answer)
    assert final.answer == ABSTENTION  # which is why clients render this
    assert final.abstained


async def test_an_abstention_still_streams_its_text(
    retrieved: list[SearchResult], answering: Settings
) -> None:
    retrieved[0] = result([hit("unrelated")], similarity=0.1)

    items, text = await drain(FakeLLM(["ignored"]), answering)

    assert text == ABSTENTION
    assert isinstance(items[-1], Answer)


async def test_generation_timing_out_mid_stream_raises(
    retrieved: list[SearchResult], answering: Settings
) -> None:
    class Slow:
        model = "slow"

        async def ensure_ready(self) -> str:
            return "slow@1"

        async def stream(
            self, messages: Sequence[Message], options: GenerationOptions
        ) -> AsyncIterator[str]:
            yield "thinking"
            await asyncio.sleep(5)
            yield "never"

    impatient = answering.model_copy(update={"llm_timeout_s": 0.05})

    with pytest.raises(LLMError, match="exceeded"):
        async for _ in stream_answer(
            None,  # type: ignore[arg-type]
            FakeEmbedder(8),
            Slow(),
            uuid.uuid4(),
            "q",
            settings=impatient,
        ):
            pass
