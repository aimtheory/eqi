from __future__ import annotations

import pytest

from eqi.extraction_windows import (
    PROCEEDS_ANCHORS,
    has_extraction_anchor,
    select_extraction_windows,
)


MARKER = "\n[…]\n"
# Design parameters the hand-derived expectations below are built on.
HEAD = 3000
RADIUS = 500


def _segments(result: str) -> list[str]:
    return result.split(MARKER)


def test_text_that_fits_is_returned_unchanged() -> None:
    # Longer than the cover-page head and with a hit past it, but still inside the budget.
    text = "x" * 3_500 + "gross proceeds" + "y" * 500

    assert select_extraction_windows(text, max_chars=10_000) == text


def test_empty_text_returns_empty() -> None:
    assert select_extraction_windows("", max_chars=1_000) == ""


@pytest.mark.parametrize("max_chars", [0, -5])
def test_non_positive_budget_raises(max_chars: int) -> None:
    with pytest.raises(ValueError):
        select_extraction_windows("some filing text", max_chars=max_chars)


def test_head_is_first_and_never_exceeds_budget() -> None:
    text = "a" * 1_000

    assert select_extraction_windows(text, max_chars=400) == "a" * 400


def test_text_without_anchors_keeps_only_a_prefix_of_a_long_filing() -> None:
    text = "b" * 50_000

    result = select_extraction_windows(text, max_chars=12_000)

    assert result == text[: len(result)]
    assert MARKER not in result
    assert 0 < len(result) < len(text)


def test_anchor_neighborhood_is_added_after_the_head_with_radius() -> None:
    text = "x" * 5_000 + "GROSS PROCEEDS" + "y" * 9_000

    result = select_extraction_windows(text, max_chars=12_000)

    assert result == text[:HEAD] + MARKER + text[5_000 - RADIUS : 5_000 + len("GROSS PROCEEDS") + RADIUS]


def test_overlapping_anchor_windows_merge_into_one() -> None:
    text = "x" * 8_000 + "offering price is $5.00 per share" + "y" * 9_000

    result = select_extraction_windows(text, max_chars=12_000)

    # The neighborhood of the first hit survives whole; the overlapping second hit adds nothing.
    assert result == text[:HEAD] + MARKER + text[8_000 - RADIUS : 8_000 + len("offering price") + RADIUS]


def test_windows_keep_document_order() -> None:
    text = "x" * 6_000 + "gross proceeds" + "y" * 14_000 + "warrant" + "z" * 20_000

    result = select_extraction_windows(text, max_chars=12_000)

    assert result.startswith(text[:HEAD])
    assert result.index("gross proceeds") < result.index("warrant")


def test_budget_admits_whole_windows_only() -> None:
    # Each anchor neighborhood is 1_000 + len(phrase) chars; the head is 3_000.
    text = "x" * 6_000 + "gross proceeds" + "y" * 6_000 + "warrant" + "z" * 6_000 + "per share" + "w" * 6_000
    budget = HEAD + RADIUS * 2 + len("gross proceeds") + 500

    result = select_extraction_windows(text, max_chars=budget)

    segments = _segments(result)
    assert len(segments) == 2
    assert "gross proceeds" in segments[1]
    assert "warrant" not in result
    assert sum(len(segment) for segment in segments) <= budget


def test_repeated_anchor_is_capped_regardless_of_case() -> None:
    text = "x" * 4_000 + "".join(("GROSS PROCEEDS" if i % 2 else "gross proceeds") + "y" * 3_000 for i in range(10))

    # The budget would admit all ten neighborhoods; only the per-term cap limits it to two.
    result = select_extraction_windows(text, max_chars=20_000)

    assert len(_segments(result)) == 3


def test_every_segment_is_a_substring_of_the_source() -> None:
    text = (
        "x" * 9_000
        + "The offering price is $4.25 per share. "
        + "y" * 9_000
        + "Net proceeds will fund clinical trials. "
        + "z" * 9_000
        + "The warrants expire in five years. "
        + "w" * 9_000
    )

    result = select_extraction_windows(text, max_chars=12_000)

    segments = _segments(result)
    assert len(segments) > 1
    assert all(segment in text for segment in segments)
    assert "The offering price is $4.25 per share." in result


def test_custom_anchors_change_what_counts_as_a_hit() -> None:
    text = "x" * 5_000 + "aggregate offering price" + "y" * 5_000 + "per share" + "z" * 5_000

    result = select_extraction_windows(text, max_chars=12_000, anchors=PROCEEDS_ANCHORS)

    assert "aggregate offering price" in result
    assert "per share" not in result


def test_has_extraction_anchor_detects_offering_terms_case_insensitively() -> None:
    assert has_extraction_anchor("We are offering shares at $5.00 PER SHARE.") is True
    assert has_extraction_anchor("The company reported quarterly revenue of $10 million.") is False
    assert has_extraction_anchor("") is False


def test_has_extraction_anchor_honors_custom_anchors() -> None:
    text = "Shares may be sold at $5.00 per share."

    assert has_extraction_anchor(text, anchors=PROCEEDS_ANCHORS) is False
