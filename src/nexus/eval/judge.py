"""LLM-as-judge scoring for generated answers.

Two judgements, each asked separately and with a deliberately narrow question,
because a judge asked for several things at once tends to collapse them into
one impression:

* **Faithfulness** — is every claim in the answer supported by the sources it
  was given? This is the one that catches fabrication.
* **Answer relevance** — does the answer address the question that was asked?
  A faithful answer to a different question is still a bad answer.

Known limitation: by default the judge is the same model family that produced
the answer, which is known to be self-favouring. ``--judge-model`` exists so
the number can be reproduced with an independent model, and the report always
records which model judged.
"""

import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass

from nexus.generation.prompt import Source, sanitize_source_text
from nexus.generation.provider import (
    GenerationOptions,
    LLMError,
    LLMProvider,
    Message,
    collect,
)

log = logging.getLogger(__name__)

# Judging is a classification, so it gets no room to ramble.
JUDGE_OPTIONS = GenerationOptions(temperature=0.0, max_tokens=300, num_ctx=8192)
_JSON = re.compile(r"\{.*\}", re.DOTALL)

FAITHFULNESS_PROMPT = """\
You are grading whether an answer stays within its sources.

Read the sources, then the answer. Decide whether EVERY factual claim in the \
answer is supported by the sources. Judge only support by the sources, not \
whether the claim is true in the world, and not style or completeness.

Reply with JSON only, no other text:
{"supported": true or false, "unsupported_claim": "<the first unsupported claim, or empty>"}
"""

RELEVANCE_PROMPT = """\
You are grading whether an answer addresses the question asked.

Decide whether the answer is a direct response to the question. An answer that \
is about a related but different matter is not relevant. A refusal to answer \
("I don't know...") is NOT relevant.

Reply with JSON only, no other text:
{"relevant": true or false, "reason": "<one short clause>"}
"""


@dataclass(frozen=True, slots=True)
class Verdict:
    value: bool
    note: str
    parsed: bool
    """False when the judge's reply could not be read; such cases are reported
    separately instead of being silently counted as a pass or a failure."""


def _sources_block(sources: Sequence[Source], *, max_chars: int) -> str:
    return "\n\n".join(
        f"[{s.index}] {sanitize_source_text(s.hit.text, max_chars=max_chars)}" for s in sources
    )


def _parse(reply: str, key: str, note_key: str) -> Verdict:
    match = _JSON.search(reply)
    if match is None:
        return Verdict(False, f"unparseable: {reply[:120]!r}", parsed=False)
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return Verdict(False, f"invalid JSON: {reply[:120]!r}", parsed=False)
    value = data.get(key)
    if not isinstance(value, bool):
        return Verdict(False, f"missing {key!r}: {reply[:120]!r}", parsed=False)
    return Verdict(value, str(data.get(note_key, ""))[:300], parsed=True)


async def judge_faithfulness(
    llm: LLMProvider, answer: str, sources: Sequence[Source], *, max_chars: int = 4000
) -> Verdict:
    """Whether every claim in ``answer`` is supported by ``sources``."""
    if not sources:
        return Verdict(False, "no sources were given to the model", parsed=True)
    user = (
        f"SOURCES:\n{_sources_block(sources, max_chars=max_chars)}\n\n"
        f"ANSWER:\n{sanitize_source_text(answer, max_chars=max_chars)}"
    )
    return _parse(await _ask(llm, FAITHFULNESS_PROMPT, user), "supported", "unsupported_claim")


async def judge_relevance(llm: LLMProvider, question: str, answer: str) -> Verdict:
    """Whether ``answer`` addresses ``question``."""
    user = (
        f"QUESTION:\n{sanitize_source_text(question, max_chars=2000)}\n\n"
        f"ANSWER:\n{sanitize_source_text(answer, max_chars=4000)}"
    )
    return _parse(await _ask(llm, RELEVANCE_PROMPT, user), "relevant", "reason")


async def _ask(llm: LLMProvider, system: str, user: str) -> str:
    try:
        return await collect(llm, [Message("system", system), Message("user", user)], JUDGE_OPTIONS)
    except LLMError as exc:
        log.warning("judge call failed", exc_info=True)
        return f"judge unavailable: {exc}"
