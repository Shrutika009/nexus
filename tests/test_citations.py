"""Citation checking: a model's `[n]` must point at a source it was actually given."""

import pytest

from nexus.generation.citations import (
    CitationFilter,
    check_citations,
    cited_sources,
    is_abstention,
)


def test_keeps_real_citations_and_reports_which_were_used() -> None:
    check = check_citations("Retention is seven years [2]. Backups are nightly [1][2].", 3)

    assert check.text == "Retention is seven years [2]. Backups are nightly [1][2]."
    assert check.cited == (1, 2)
    assert check.fabricated == ()
    assert check.grounded


def test_removes_citations_to_sources_that_were_never_retrieved() -> None:
    check = check_citations("The limit is 40 hours [9].", 3)

    assert check.text == "The limit is 40 hours."
    assert check.fabricated == (9,)
    assert check.cited == ()


def test_keeps_the_real_half_of_a_mixed_citation() -> None:
    check = check_citations("Both apply [1, 7].", 3)

    assert check.text == "Both apply [1]."
    assert check.cited == (1,)
    assert check.fabricated == (7,)


@pytest.mark.parametrize("marker", ["[0]", "[4]", "[99]"])
def test_zero_and_out_of_range_numbers_are_fabricated(marker: str) -> None:
    assert check_citations(f"Claim {marker}.", 3).fabricated != ()


def test_an_answer_with_no_citations_is_not_grounded() -> None:
    check = check_citations("The limit is 40 hours.", 3)

    assert check.cited == ()
    assert not check.grounded


@pytest.mark.parametrize(
    "answer",
    [
        "I don't know based on the available documents.",
        "I do not know.",
        "This cannot be answered from the sources.",
    ],
)
def test_abstentions_are_recognised_and_count_as_grounded(answer: str) -> None:
    assert is_abstention(answer)
    assert check_citations(answer, 2).grounded


def test_a_mid_answer_mention_of_not_knowing_is_not_an_abstention() -> None:
    long_answer = "The policy is clear. " * 20 + "I don't know the rest."
    assert not is_abstention(long_answer)


# --- streaming ----------------------------------------------------------------


def _stream(pieces: list[str], n_sources: int) -> tuple[str, CitationFilter]:
    filt = CitationFilter(n_sources)
    out = "".join(safe for piece in pieces for safe in filt.feed(piece))
    out += "".join(filt.close())
    return out, filt


def test_streaming_matches_the_batch_check() -> None:
    answer = "Retention is seven years [2]. Backups are nightly [1][2]."
    text, filt = _stream(list(answer), 3)  # one character at a time

    assert text == answer
    assert filt.result(text).cited == (1, 2)


def test_a_fabricated_citation_split_across_pieces_never_reaches_the_client() -> None:
    text, filt = _stream(["The limit is 40 hours ", "[", "9", "]", "."], 3)

    assert "[9]" not in text
    assert filt.result(text).fabricated == (9,)
    # The space before the deleted marker was already streamed and cannot be
    # taken back; the final payload clients render is tidied.
    assert text == "The limit is 40 hours ."
    assert filt.result(text).text == "The limit is 40 hours."


def test_an_unfinished_marker_is_flushed_as_text() -> None:
    # The model stopped mid-marker: it is literal text, not a citation.
    text, filt = _stream(["See table ", "[1"], 3)

    assert text == "See table [1"
    assert filt.result(text).cited == ()


def test_brackets_that_are_not_citations_pass_through() -> None:
    text, _ = _stream(["Use [the form] and [see §2]."], 3)

    assert text == "Use [the form] and [see §2]."


def test_cited_sources_maps_numbers_to_objects_and_ignores_strays() -> None:
    assert cited_sources(["a", "b", "c"], [1, 3, 9]) == ["a", "c"]
