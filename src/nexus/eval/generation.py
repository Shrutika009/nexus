"""Generation evaluation on the golden set: ``nexus-eval-gen``.

    nexus-eval-gen                                  # run, write eval/results/generation.{json,md}
    nexus-eval-gen --limit 20                       # a quick subset while iterating
    nexus-eval-gen --check                          # fail if quality regressed (CI)
    nexus-eval-gen --write-baseline                 # accept current numbers as the baseline

What is measured, and how much each number can be trusted:

**Deterministic** (no judge, so reproducible):

* *fabricated citation rate* — answers containing a ``[n]`` that was never a
  source. The served rate is zero by construction, so this counts what the
  model attempted before :mod:`nexus.generation.citations` removed it.
* *citation precision* — of the citations the model made, how many point at a
  chunk that genuinely contains the question's evidence quote. This reuses the
  retrieval golden labels, so it needs no human and no judge.
* *grounded citation rate* — answers citing at least one genuinely relevant chunk.
* *false abstention* on answerable questions, and *correct abstention* on
  questions the corpus cannot answer at all (``unanswerable.jsonl``). Together
  these calibrate the confidence gate.

**Judged** (an LLM grades; treat as indicative, not exact):

* *faithfulness* — every claim supported by the cited sources.
* *answer relevance* — the answer addresses the question.

Latency (time to first token, total) is measured on the streaming path, which
is the one users wait on.
"""

import argparse
import asyncio
import contextlib
import json
import statistics
import sys
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.core.config import Settings, get_settings
from nexus.db.session import create_engine, create_sessionmaker
from nexus.eval.golden import Question, fetch_sources, load_questions, load_sources
from nexus.eval.judge import Verdict, judge_faithfulness, judge_relevance
from nexus.eval.run import fingerprint, prepare_corpus
from nexus.generation.answer import Answer, Delta, Plan, stream_answer
from nexus.generation.prompt import Source
from nexus.generation.provider import LLMConfigError, LLMError, LLMProvider, open_llm
from nexus.ingest.embedder import Embedder, open_embedder
from nexus.ingest.pipeline import IngestContext
from nexus.ingest.queue import RecordingQueue
from nexus.storage import InMemoryObjectStore

# A drop of more than this in a gated metric fails CI.
GATED = ("faithfulness", "citation_precision", "grounded_citation_rate", "correct_abstention_rate")
MAX_FABRICATED = 0.0


@dataclass(frozen=True, slots=True)
class Case:
    id: str
    question: str
    style: str
    answerable: bool
    evidence: tuple[str, ...] = ()


@dataclass(slots=True)
class Outcome:
    case: Case
    answer: str
    abstained: bool
    cited: tuple[int, ...]
    fabricated: tuple[int, ...]
    n_sources: int
    cited_relevant: int
    """How many cited sources actually contain the question's evidence."""
    cited_total: int
    retrieved_relevant: bool
    """Whether any offered source was relevant: separates a retrieval failure
    from a generation failure."""
    ttft_ms: float | None
    total_ms: float
    sources: list[Source] = field(default_factory=list)
    """Exactly what the model was shown, so the judge grades the same material."""
    warnings: list[str] = field(default_factory=list)
    faithful: Verdict | None = None
    relevant: Verdict | None = None


def load_cases(golden: Path, *, limit: int | None) -> list[Case]:
    answerable = [
        Case(q.id, q.question, q.style, answerable=True, evidence=q.evidence)
        for q in load_questions(golden / "questions.jsonl")
    ]
    unanswerable: list[Case] = []
    if (path := golden / "unanswerable.jsonl").exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                d = json.loads(line)
                unanswerable.append(Case(d["id"], d["question"], d["style"], answerable=False))
    if limit:
        # Keep both kinds in a subset, proportionally.
        share = max(1, round(limit * len(unanswerable) / (len(answerable) + len(unanswerable))))
        return answerable[: limit - share] + unanswerable[:share]
    return answerable + unanswerable


async def run_case(
    sm: async_sessionmaker[AsyncSession],
    embedder: Embedder,
    llm: LLMProvider,
    org_id: uuid.UUID,
    case: Case,
    *,
    settings: Settings,
) -> Outcome:
    """Answer one question through the production streaming path."""
    t0 = time.perf_counter()
    plan: Plan | None = None
    final: Answer | None = None
    async with sm() as session:
        async for item in stream_answer(
            session, embedder, llm, org_id, case.question, settings=settings
        ):
            match item:
                case Plan():
                    plan = item
                case Answer():
                    final = item
                case Delta():
                    pass
    if plan is None or final is None:  # stream_answer always yields both
        raise RuntimeError(f"{case.id}: incomplete answer stream")

    def is_relevant(index: int) -> bool:
        if not case.evidence:
            return False
        q = Question(case.id, "", "lexical", case.question, case.evidence)
        return q.is_relevant(plan.sources[index - 1].hit.text)

    cited = [n for n in final.cited if 1 <= n <= len(plan.sources)]
    return Outcome(
        case=case,
        answer=final.answer,
        abstained=final.abstained,
        cited=final.cited,
        fabricated=final.fabricated,
        n_sources=len(plan.sources),
        cited_relevant=sum(is_relevant(n) for n in cited),
        cited_total=len(cited),
        retrieved_relevant=any(is_relevant(i + 1) for i in range(len(plan.sources))),
        ttft_ms=final.timings_ms.get("ttft"),
        total_ms=round((time.perf_counter() - t0) * 1000, 1),
        sources=list(plan.sources),
        warnings=list(final.warnings),
    )


def _rate(numerator: int, denominator: int) -> float:
    return round(numerator / denominator, 4) if denominator else 0.0


def _pct(values: Sequence[float], q: float) -> float:
    return round(sorted(values)[int(q * (len(values) - 1))], 1) if values else 0.0


def summarise(outcomes: list[Outcome]) -> dict[str, Any]:
    answerable = [o for o in outcomes if o.case.answerable]
    unanswerable = [o for o in outcomes if not o.case.answerable]
    answered = [o for o in answerable if not o.abstained]
    judged_f = [o for o in answered if o.faithful and o.faithful.parsed]
    judged_r = [o for o in answered if o.relevant and o.relevant.parsed]
    # Only questions where retrieval actually supplied a relevant chunk can
    # fairly be scored on citation choice.
    retrievable = [o for o in answered if o.retrieved_relevant]
    totals = sum(o.cited_total for o in retrievable)
    latency = [o.total_ms for o in outcomes]
    ttft = [o.ttft_ms for o in outcomes if o.ttft_ms is not None]

    return {
        "counts": {
            "answerable": len(answerable),
            "unanswerable": len(unanswerable),
            "answered": len(answered),
            "retrieval_found_evidence": len(retrievable),
            "judge_unparseable": sum(1 for o in answered if o.faithful and not o.faithful.parsed),
        },
        # Zero by construction: anything else is a bug in citation checking.
        "fabricated_citation_rate": _rate(
            sum(1 for o in answerable if o.fabricated), len(answerable)
        ),
        "citation_precision": _rate(sum(o.cited_relevant for o in retrievable), totals),
        "grounded_citation_rate": _rate(
            sum(1 for o in retrievable if o.cited_relevant > 0), len(retrievable)
        ),
        "citations_per_answer": round(statistics.fmean([o.cited_total for o in answered]), 2)
        if answered
        else 0.0,
        "false_abstention_rate": _rate(sum(1 for o in answerable if o.abstained), len(answerable)),
        "false_abstention_rate_when_evidence_retrieved": _rate(
            sum(1 for o in answerable if o.abstained and o.retrieved_relevant),
            sum(1 for o in answerable if o.retrieved_relevant),
        ),
        "correct_abstention_rate": _rate(
            sum(1 for o in unanswerable if o.abstained), len(unanswerable)
        ),
        "faithfulness": _rate(
            sum(1 for o in judged_f if o.faithful and o.faithful.value), len(judged_f)
        ),
        "answer_relevance": _rate(
            sum(1 for o in judged_r if o.relevant and o.relevant.value), len(judged_r)
        ),
        "latency_ms": {
            "ttft_p50": _pct(ttft, 0.5),
            "ttft_p95": _pct(ttft, 0.95),
            "total_p50": _pct(latency, 0.5),
            "total_p95": _pct(latency, 0.95),
        },
    }


def render_markdown(res: dict[str, Any]) -> str:
    m, meta, c = res["metrics"], res["meta"], res["metrics"]["counts"]
    lat = m["latency_ms"]
    lines = [
        "# Generation evaluation: faithfulness and citations",
        "",
        f"- {c['answerable']} answerable questions over {meta['documents']} NIST publications, "
        f"plus {c['unanswerable']} questions the corpus cannot answer.",
        f"- Answer model `{meta['llm_model']}`, judge `{meta['judge_model']}`, embeddings "
        f"`{meta['embedding_model']}`. Corpus fingerprint `{meta['fingerprint']}`.",
        f"- Confidence gate: abstain below cosine similarity "
        f"{meta['answer_min_similarity']}; {meta['answer_context_chunks']} sources per answer.",
        f"- Generated {meta['generated_at']}.",
        "",
        "## Measured without a judge",
        "",
        "| Metric | Value | Reading |",
        "|---|---|---|",
        f"| Fabricated citations served | {m['fabricated_citation_rate']:.3f} | "
        "answers where the model cited a source it was never given (removed before serving) |",
        f"| Citation precision | {m['citation_precision']:.3f} | "
        "of all citations made, the share pointing at a chunk holding the evidence |",
        f"| Grounded citation rate | {m['grounded_citation_rate']:.3f} | "
        "answers citing at least one genuinely relevant chunk |",
        f"| Citations per answer | {m['citations_per_answer']:.2f} | |",
        f"| False abstention (all answerable) | {m['false_abstention_rate']:.3f} | "
        "includes questions where retrieval found nothing, so this is an upper bound |",
        f"| False abstention (evidence was retrieved) | "
        f"{m['false_abstention_rate_when_evidence_retrieved']:.3f} | "
        "generation's own fault: the evidence was on the table |",
        f"| Correct abstention (unanswerable) | {m['correct_abstention_rate']:.3f} | "
        "refused rather than invented an answer |",
        "",
        "## Judged by an LLM",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Faithfulness (claims supported by cited sources) | {m['faithfulness']:.3f} |",
        f"| Answer relevance | {m['answer_relevance']:.3f} |",
        "",
        f"Judged {c['answered']} answers; {c['judge_unparseable']} judge replies were "
        "unreadable and are excluded rather than counted either way.",
        "",
        "## Latency (ms)",
        "",
        f"Time to first token p50 {lat['ttft_p50']} / p95 {lat['ttft_p95']}; "
        f"whole answer p50 {lat['total_p50']} / p95 {lat['total_p95']}.",
        "",
    ]
    return "\n".join(lines)


def check_baseline(res: dict[str, Any], baseline: dict[str, Any], max_drop: float) -> list[str]:
    failures = []
    if res["metrics"]["fabricated_citation_rate"] > MAX_FABRICATED:
        failures.append(
            f"fabricated citations reached a caller: "
            f"{res['metrics']['fabricated_citation_rate']:.3f} > {MAX_FABRICATED}"
        )
    for metric in GATED:
        now, then = res["metrics"][metric], baseline["metrics"][metric]
        if now < then - max_drop:
            failures.append(f"{metric}: {now:.3f} < baseline {then:.3f} - {max_drop}")
    return failures


async def amain(args: argparse.Namespace) -> int:
    settings = get_settings()
    cases = load_cases(args.golden, limit=args.limit)
    sources = load_sources(args.golden / "sources.json")
    pdfs = fetch_sources(sources, args.cache)

    engine = create_engine(settings)
    sm = create_sessionmaker(engine)
    try:
        async with contextlib.AsyncExitStack() as stack:
            embedder = await open_embedder(settings, stack, wait_s=60)
            version = await embedder.ensure_version()
            llm = await open_llm(settings, stack)
            judge = llm
            if args.judge_model and args.judge_model != settings.llm_model:
                judge = await open_llm(
                    settings.model_copy(update={"llm_model": args.judge_model}), stack
                )
            try:
                llm_version = await llm.ensure_ready()
                judge_version = await judge.ensure_ready()
            except (LLMError, LLMConfigError) as exc:
                print(f"the model is not available: {exc}", file=sys.stderr)
                return 2

            fp = fingerprint(settings, [s.sha256 for s in sources], version)
            org_id = await prepare_corpus(
                sm,
                lambda: IngestContext(
                    engine=engine,
                    sessionmaker=sm,
                    store=InMemoryObjectStore(),
                    embedder=embedder,
                    queue=RecordingQueue(),
                    settings=settings,
                ),
                pdfs,
                f"eval-golden-{fp}",
                fresh=args.fresh,
            )
            async with sm() as s:
                chunks = await s.scalar(
                    text("SELECT count(*) FROM chunks WHERE org_id = :o"), {"o": org_id}
                )

            outcomes: list[Outcome] = []
            for i, case in enumerate(cases, start=1):
                outcome = await run_case(sm, embedder, llm, org_id, case, settings=settings)
                outcomes.append(outcome)
                print(
                    f"  [{i}/{len(cases)}] {case.id} "
                    f"{'abstained' if outcome.abstained else 'answered'} "
                    f"cited={list(outcome.cited)} {outcome.total_ms:.0f}ms"
                )

            # Judging is a second pass so a judge outage doesn't lose the answers.
            for outcome in outcomes:
                if outcome.abstained or not outcome.case.answerable:
                    continue
                outcome.faithful = await judge_faithfulness(judge, outcome.answer, outcome.sources)
                outcome.relevant = await judge_relevance(
                    judge, outcome.case.question, outcome.answer
                )
    finally:
        await engine.dispose()

    res: dict[str, Any] = {
        "meta": {
            "generated_at": datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
            "documents": len(sources),
            "corpus_chunks": chunks,
            "fingerprint": fp,
            "llm_model": llm_version,
            "judge_model": judge_version,
            "embedding_model": version,
            "answer_min_similarity": settings.answer_min_similarity,
            "answer_context_chunks": settings.answer_context_chunks,
            "answer_require_citation": settings.answer_require_citation,
        },
        "metrics": summarise(outcomes),
        "per_question": [
            {
                "id": o.case.id,
                "answerable": o.case.answerable,
                "abstained": o.abstained,
                "cited": list(o.cited),
                "fabricated": list(o.fabricated),
                "cited_relevant": o.cited_relevant,
                "retrieved_relevant": o.retrieved_relevant,
                "faithful": None if o.faithful is None else o.faithful.value,
                "faithful_note": None if o.faithful is None else o.faithful.note,
                "relevant": None if o.relevant is None else o.relevant.value,
                "ttft_ms": o.ttft_ms,
                "total_ms": o.total_ms,
                "warnings": o.warnings,
                "answer": o.answer,
            }
            for o in outcomes
        ],
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(res, indent=1) + "\n", encoding="utf-8")
    report = render_markdown(res)
    args.out.with_suffix(".md").write_text(report, encoding="utf-8")
    print(report)

    if args.write_baseline:
        args.baseline.write_text(
            json.dumps({"meta": res["meta"], "metrics": res["metrics"]}, indent=1) + "\n",
            encoding="utf-8",
        )
        print(f"wrote baseline {args.baseline}")
    elif args.check:
        if not args.baseline.exists():
            print(f"no baseline at {args.baseline}; run --write-baseline first", file=sys.stderr)
            return 1
        failures = check_baseline(res, json.loads(args.baseline.read_text()), args.max_drop)
        if failures:
            print("GENERATION REGRESSION:\n  " + "\n  ".join(failures))
            return 1
        print(f"no regression vs {args.baseline} (max drop {args.max_drop})")
    return 0


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="nexus-eval-gen", description=__doc__.split("\n\n")[0])
    ap.add_argument("--golden", type=Path, default=Path("eval/golden"))
    ap.add_argument("--cache", type=Path, default=Path(".cache/golden"))
    ap.add_argument("--out", type=Path, default=Path("eval/results/generation.json"))
    ap.add_argument("--baseline", type=Path, default=Path("eval/generation-baseline.json"))
    ap.add_argument("--judge-model", default=None, help="defaults to NEXUS_LLM_MODEL")
    ap.add_argument("--limit", type=int, default=None, help="score only the first N questions")
    ap.add_argument("--check", action="store_true", help="fail if worse than the baseline")
    ap.add_argument("--max-drop", type=float, default=0.05)
    ap.add_argument("--write-baseline", action="store_true")
    ap.add_argument("--fresh", action="store_true", help="re-ingest even if the corpus exists")
    sys.exit(asyncio.run(amain(ap.parse_args(argv))))


if __name__ == "__main__":
    main()
