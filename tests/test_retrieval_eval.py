import math
import uuid
from collections import Counter

import pytest

from nexus.eval.bm25 import Bm25Index
from nexus.eval.golden import Question, normalize_for_match
from nexus.eval.metrics import (
    hit_at_k,
    mrr_at_k,
    ndcg_at_k,
    paired_bootstrap,
    recall_at_k,
)
from nexus.eval.run import split_of
from nexus.retrieval.search import Candidate, rrf_fuse

A, B, C, D = (uuid.UUID(int=i) for i in range(1, 5))


# --- metrics -------------------------------------------------------------------


def test_recall_counts_relevant_chunks_never_retrieved() -> None:
    assert recall_at_k([True, False, True], n_relevant=4, k=3) == 0.5
    assert recall_at_k([True, False, True], n_relevant=4, k=1) == 0.25


def test_mrr_uses_first_relevant_rank_within_k() -> None:
    assert mrr_at_k([False, False, True], k=10) == pytest.approx(1 / 3)
    assert mrr_at_k([False, False, True], k=2) == 0.0
    assert hit_at_k([False, True], k=1) == 0.0
    assert hit_at_k([False, True], k=2) == 1.0


def test_ndcg_is_one_for_ideal_ranking_and_discounts_lower_ranks() -> None:
    assert ndcg_at_k([True, True, False], n_relevant=2, k=10) == pytest.approx(1.0)
    worse = ndcg_at_k([False, True, True], n_relevant=2, k=10)
    expected = (1 / math.log2(3) + 1 / math.log2(4)) / (1 + 1 / math.log2(3))
    assert worse == pytest.approx(expected)
    assert ndcg_at_k([False] * 10, n_relevant=1, k=10) == 0.0


def test_metrics_reject_questions_without_relevant_chunks() -> None:
    with pytest.raises(ValueError, match="no relevant"):
        ndcg_at_k([True], n_relevant=0, k=1)


def test_paired_bootstrap_detects_a_consistent_improvement() -> None:
    better = [0.5 + 0.01 * i for i in range(50)]
    worse = [x - 0.1 for x in better]
    cmp = paired_bootstrap(better, worse, resamples=2000)
    assert cmp.mean_diff == pytest.approx(0.1)
    assert cmp.significant
    assert (cmp.wins, cmp.ties, cmp.losses) == (50, 0, 0)


def test_paired_bootstrap_noise_is_not_significant() -> None:
    a = [1.0, 0.0] * 25
    b = [0.0, 1.0] * 25
    cmp = paired_bootstrap(a, b, resamples=2000)
    assert cmp.mean_diff == 0.0
    assert not cmp.significant
    assert cmp.wins == cmp.losses == 25


def test_paired_bootstrap_is_deterministic() -> None:
    a, b = [0.1, 0.9, 0.4, 0.7], [0.2, 0.5, 0.4, 0.1]
    assert paired_bootstrap(a, b, seed=7) == paired_bootstrap(a, b, seed=7)


# --- reciprocal rank fusion --------------------------------------------------------


def _c(*ids: uuid.UUID) -> list[Candidate]:
    return [Candidate(i, 1.0) for i in ids]


def test_rrf_rewards_agreement_between_retrievers() -> None:
    fused = rrf_fuse(_c(A, B, C), _c(C, A, D), k=60)
    assert [f.chunk_id for f in fused][:2] == [A, C]
    a = fused[0]
    assert (a.dense_rank, a.sparse_rank) == (1, 2)
    assert a.score == pytest.approx(1 / 61 + 1 / 62)
    d = next(f for f in fused if f.chunk_id == D)
    assert (d.dense_rank, d.sparse_rank) == (None, 3)


def test_rrf_weights_shift_preference() -> None:
    dense_heavy = rrf_fuse(_c(A), _c(B), k=60, dense_weight=2, sparse_weight=1)
    sparse_heavy = rrf_fuse(_c(A), _c(B), k=60, dense_weight=1, sparse_weight=2)
    assert dense_heavy[0].chunk_id == A
    assert sparse_heavy[0].chunk_id == B


def test_rrf_handles_empty_lists_and_ties_deterministically() -> None:
    assert rrf_fuse([], []) == []
    only_sparse = rrf_fuse([], _c(B, A))
    assert [f.chunk_id for f in only_sparse] == [B, A]
    tie = rrf_fuse(_c(B), _c(A))  # same rank in different lists: tie broken by id
    assert [f.chunk_id for f in tie] == [A, B]


# --- golden-set relevance ------------------------------------------------------------


def test_evidence_matching_ignores_case_whitespace_quotes_and_dashes() -> None:
    evidence = "organization\N{RIGHT SINGLE QUOTATION MARK}s mission \N{EM DASH} goals"
    q = Question("q", "d.pdf", "lexical", "?", (evidence,))
    assert q.is_relevant("The ORGANIZATION'S   mission\n- goals are set.")
    assert not q.is_relevant("The organization's vision - goals")
    fancy = (
        "\N{LATIN SMALL LIGATURE FI}le "
        "\N{LEFT DOUBLE QUOTATION MARK}X\N{RIGHT DOUBLE QUOTATION MARK}"
    )
    assert normalize_for_match(fancy) == 'file "x"'


# --- reference BM25 -----------------------------------------------------------------


def test_bm25_prefers_rare_terms_and_shorter_documents() -> None:
    tf = {
        A: Counter({"cat": 1, "the": 5}),
        B: Counter({"dog": 1, "the": 5}),
        C: Counter({"cat": 1, "the": 50}),
    }
    index = Bm25Index(tf=tf, doc_len={d: sum(c.values()) for d, c in tf.items()}, df=Counter())
    for c in tf.values():
        index.df.update(c.keys())

    ranked = [c.chunk_id for c in index.score(["cat"], limit=10)]
    assert ranked == [A, C]  # same tf, A is shorter
    assert index.idf("dog") > index.idf("the")
    assert index.score(["nonexistent"], limit=10) == []


# --- dev/test split ---------------------------------------------------------------------


def test_split_is_deterministic_and_roughly_40_60() -> None:
    ids = [f"q{i:03d}" for i in range(1, 501)]
    splits = [split_of(i) for i in ids]
    assert splits == [split_of(i) for i in ids]
    assert set(splits) == {"dev", "test"}
    assert 0.33 < splits.count("dev") / len(ids) < 0.47
