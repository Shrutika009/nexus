"""Ranking metrics with binary relevance, plus a paired bootstrap for comparing systems.

``ranked`` is the relevance (True/False) of each returned result in rank order;
``n_relevant`` is how many relevant chunks exist in the whole corpus, so recall
and nDCG are penalised for relevant chunks that were never retrieved.
"""

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass


def recall_at_k(ranked: Sequence[bool], n_relevant: int, k: int) -> float:
    if n_relevant <= 0:
        raise ValueError("question has no relevant chunks")
    return sum(ranked[:k]) / n_relevant


def hit_at_k(ranked: Sequence[bool], k: int) -> float:
    return 1.0 if any(ranked[:k]) else 0.0


def mrr_at_k(ranked: Sequence[bool], k: int) -> float:
    for i, rel in enumerate(ranked[:k]):
        if rel:
            return 1.0 / (i + 1)
    return 0.0


def ndcg_at_k(ranked: Sequence[bool], n_relevant: int, k: int) -> float:
    if n_relevant <= 0:
        raise ValueError("question has no relevant chunks")
    dcg = sum(1.0 / math.log2(i + 2) for i, rel in enumerate(ranked[:k]) if rel)
    ideal = sum(1.0 / math.log2(i + 2) for i in range(min(n_relevant, k)))
    return dcg / ideal


@dataclass(frozen=True, slots=True)
class PairedComparison:
    mean_diff: float
    ci_low: float
    ci_high: float
    wins: int
    ties: int
    losses: int

    @property
    def significant(self) -> bool:
        """The 95% interval excludes zero."""
        return self.ci_low > 0 or self.ci_high < 0


def paired_bootstrap(
    a: Sequence[float], b: Sequence[float], *, resamples: int = 10_000, seed: int = 0
) -> PairedComparison:
    """Mean of per-question differences (a - b) with a percentile 95% interval.

    Pairs are resampled together, so the interval reflects how consistently one
    system beats the other on the *same* questions.
    """
    if len(a) != len(b) or not a:
        raise ValueError("need two equal-length, non-empty score lists")
    diffs = [x - y for x, y in zip(a, b, strict=True)]
    rng = random.Random(seed)
    n = len(diffs)
    means = sorted(sum(rng.choices(diffs, k=n)) / n for _ in range(resamples))
    eps = 1e-12
    return PairedComparison(
        mean_diff=sum(diffs) / n,
        ci_low=means[int(0.025 * resamples)],
        ci_high=means[int(0.975 * resamples) - 1],
        wins=sum(d > eps for d in diffs),
        ties=sum(abs(d) <= eps for d in diffs),
        losses=sum(d < -eps for d in diffs),
    )
