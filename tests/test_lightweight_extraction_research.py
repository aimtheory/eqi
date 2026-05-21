from __future__ import annotations

from eqi.lightweight_extraction_research import (
    ExtractionEvaluationCase,
    LightweightSpanExtractor,
    evaluate_lightweight_extractor,
)


def test_lightweight_span_extractor_preserves_exact_source_spans() -> None:
    text = (
        "Introductory boilerplate that should not matter. "
        "Public Offering Price (1) Underwriting Discount Offering Proceeds "
        "to Pfizer, Before Expenses Per Floating Rate Note 100.000 % "
        "0.200 % 99.800 % Floating Rate Notes Total $ 500,000,000 "
        "$ 1,000,000 $ 499,000,000 "
        "Closing boilerplate."
    )

    result = LightweightSpanExtractor(window_radius=160).extract(text)

    assert result.accepted_fields()["offering.gross_proceeds"] == 500_000_000.0
    assert result.candidates
    for candidate in result.candidates:
        assert candidate.span.quote == text[candidate.span.start : candidate.span.end]
        assert candidate.span.validates_against(text)


def test_lightweight_span_extractor_fails_closed_on_conflicting_candidates() -> None:
    text = (
        "Cover page: Warrants to Purchase up to 11,300,000 Common Shares. "
        + "Filler text that separates independently retrievable filing regions. " * 10
        + "Later exhibit: Warrants to Purchase up to 2,000,000 Common Shares."
    )

    result = LightweightSpanExtractor(window_radius=90).extract(text)

    assert len([c for c in result.candidates if c.label == "warrant_underlying"]) == 2
    assert "warrant.shares_underlying" not in result.accepted_fields()


def test_lightweight_extraction_evaluation_reports_precision_recall_like_metrics() -> None:
    cases = [
        ExtractionEvaluationCase(
            case_id="offering-note-total",
            text=(
                "Public Offering Price (1) Underwriting Discount Offering Proceeds "
                "to Issuer, Before Expenses Per Note 100.000 % 0.200 % 99.800 % "
                "Notes Total $ 500,000,000 $ 1,000,000 $ 499,000,000"
            ),
            expected_fields={"offering.gross_proceeds": 500_000_000.0},
        ),
        ExtractionEvaluationCase(
            case_id="registration-fee-table",
            text=(
                "CALCULATION OF FILING FEE TABLES Newly Registered Securities "
                "Security Type Security Class Title Fee Calculation Rule Amount "
                "Registered Proposed Maximum Offering Price Per Unit Maximum "
                "Aggregate Offering Amount Amount of Registration Fee Common Stock "
                "Rule 457(o) $100,000,000 $10,910"
            ),
            expected_fields={"registration.total_dollar_registered": 100_000_000.0},
        ),
        ExtractionEvaluationCase(
            case_id="warrant-underlying",
            text="warrants exercisable for up to 3,013,125 shares of our common stock",
            expected_fields={"warrant.shares_underlying": 3_013_125.0},
        ),
        ExtractionEvaluationCase(
            case_id="tax-gross-proceeds-negative-control",
            text="Backup withholding may apply to gross proceeds from a disposition of a note.",
            expected_fields={"offering.gross_proceeds": None},
        ),
    ]

    summary = evaluate_lightweight_extractor(cases, extractor=LightweightSpanExtractor(window_radius=360))

    assert summary.cases == 4
    assert summary.true_positive == 3
    assert summary.true_negative == 1
    assert summary.false_positive == 0
    assert summary.false_negative == 0
    assert summary.precision == 1.0
    assert summary.recall == 1.0
