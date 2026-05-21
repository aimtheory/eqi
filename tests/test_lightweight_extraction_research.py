from __future__ import annotations

from eqi.lightweight_extraction_research import (
    ExtractionEvaluationCase,
    TableSectionSpanExtractor,
    LightweightSpanExtractor,
    evaluate_extraction_benchmark,
    evaluate_lightweight_extractor,
    reconstruct_tables,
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


def test_reconstruct_tables_preserves_exact_table_and_cell_source_spans() -> None:
    text = (
        "before "
        "<table><tr><th>Security Type</th><th>Maximum Aggregate Offering Amount</th></tr>"
        "<tr><td>Common Stock</td><td>$125,000,000</td></tr></table>"
        " after"
    )

    tables = reconstruct_tables(text)

    assert len(tables) == 1
    table = tables[0]
    assert table.validates_against(text)
    assert table.quote == text[table.start : table.end]
    assert table.flattened_text() == (
        "Security Type | Maximum Aggregate Offering Amount\n"
        "Common Stock | $125,000,000"
    )
    cells = [cell for row in table.rows for cell in row]
    assert [cell.text for cell in cells] == [
        "Security Type",
        "Maximum Aggregate Offering Amount",
        "Common Stock",
        "$125,000,000",
    ]
    assert all(cell.validates_against(text) for cell in cells)


def test_table_section_extractor_recovers_fee_table_from_structured_cells() -> None:
    text = (
        "<html><body><table>"
        "<tr><th>Security Type</th><th>Security Class Title</th>"
        "<th>Fee Calculation Rule</th><th>Maximum Aggregate Offering Amount</th></tr>"
        "<tr><td>Equity</td><td>Common Stock</td><td>Rule 457(o)</td>"
        "<td>$125,000,000</td></tr>"
        "</table></body></html>"
    )

    result = TableSectionSpanExtractor(window_radius=40).extract(text)

    assert result.accepted_fields()["registration.total_dollar_registered"] == 125_000_000.0
    table_candidates = [
        candidate for candidate in result.candidates if candidate.span.trigger == "reconstructed-table"
    ]
    assert table_candidates
    assert all(candidate.span.validates_against(text) for candidate in table_candidates)


def test_table_section_extractor_rejects_per_unit_as_registration_capacity() -> None:
    text = (
        "<html><body><table>"
        "<tr><th>Security Type</th><th>Security Class Title</th>"
        "<th>Fee Calculation Rule</th><th>Amount Registered</th>"
        "<th>Proposed Maximum Offering Price Per Unit</th>"
        "<th>Maximum Aggregate Offering Price</th>"
        "<th>Fee Rate</th><th>Amount of Registration Fee</th></tr>"
        "<tr><td>Fees to Be Paid</td><td>Equity</td>"
        "<td>Common Stock, no par value</td><td>40,020,000</td>"
        "<td>$27.00</td><td>$1,080,540,000</td>"
        "<td>0.00015310</td><td>$165,430.67</td></tr>"
        "</table></body></html>"
    )

    result = TableSectionSpanExtractor(window_radius=80).extract(text)

    assert result.accepted_fields()["registration.total_dollar_registered"] == 1_080_540_000.0
    assert result.accepted_fields().get("registration.total_dollar_registered") != 27.0


def test_table_section_extractor_rejects_par_value_as_registration_capacity() -> None:
    text = (
        "<html><body><table>"
        "<tr><th>Security Type</th><th>Security Class Title</th>"
        "<th>Fee Calculation Rule</th><th>Amount Registered</th>"
        "<th>Proposed Maximum Offering Price Per Unit</th>"
        "<th>Maximum Aggregate Offering Price</th>"
        "<th>Fee Rate</th><th>Amount of Registration Fee</th></tr>"
        "<tr><td>Fees to Be Paid</td><td>Equity</td>"
        "<td>Common Stock, par value $0.75 per share</td><td>410,187</td>"
        "<td>$148.73</td><td>$61,007,112.51</td>"
        "<td>0.00015310</td><td>$9,340.19</td></tr>"
        "</table></body></html>"
    )

    result = TableSectionSpanExtractor(window_radius=80).extract(text)

    assert result.accepted_fields()["registration.total_dollar_registered"] == 61_007_112.51
    assert result.accepted_fields().get("registration.total_dollar_registered") != 0.75


def test_table_section_extractor_rejects_merger_proxy_capacity_context() -> None:
    text = (
        "<html><body>SCHEDULE 14A proxy statement for a merger transaction."
        + ("<p>Filler between explanatory note and fee table.</p>" * 30)
        + "<table>"
        "<tr><th>Security Type</th><th>Security Class Title</th>"
        "<th>Fee Calculation Rule</th><th>Amount Registered</th>"
        "<th>Proposed Maximum Offering Price Per Unit</th>"
        "<th>Maximum Aggregate Offering Price</th>"
        "<th>Fee Rate</th><th>Amount of Registration Fee</th></tr>"
        "<tr><td>Fees to Be Paid</td><td>Equity</td>"
        "<td>Common Stock, par value $0.75 per share</td><td>410,187</td>"
        "<td>$148.73</td><td>$61,007,112.51</td>"
        "<td>0.00015310</td><td>$9,340.19</td></tr>"
        "</table></body></html>"
    )

    result = TableSectionSpanExtractor(window_radius=80).extract(text)

    assert "registration.total_dollar_registered" not in result.accepted_fields()


def test_span_extractor_rejects_merger_proxy_capacity_context_outside_window() -> None:
    text = (
        "This Registration Statement registers shares offered in connection with "
        "equity awards assumed pursuant to an Agreement and Plan of Merger. "
        + ("Filler between explanatory note and fee table. " * 80)
        + "Calculation of filing fee table Maximum Aggregate Offering Price "
        "$61,007,112.51 Amount of Registration Fee $9,340.19"
    )

    result = LightweightSpanExtractor(window_radius=120).extract(text)

    assert "registration.total_dollar_registered" not in result.accepted_fields()


def test_table_section_extractor_rejects_excluded_shares_as_registration_capacity() -> None:
    text = (
        "<html><body><table>"
        "<tr><td>Common stock offered by us</td><td>1,428,600 shares.</td></tr>"
        "<tr><td>(1)</td><td>The number of shares described in this prospectus supplement, "
        "unless otherwise indicated, excludes 709,845 shares of common stock.</td></tr>"
        "</table></body></html>"
    )

    result = TableSectionSpanExtractor(window_radius=80).extract(text)

    assert "registration.total_shares_registered" not in result.accepted_fields()
    assert result.accepted_fields().get("registration.total_shares_registered") != 1_428_600.0
    assert result.accepted_fields().get("registration.total_shares_registered") != 709_845.0


def test_extraction_benchmark_reports_variants_and_abstention_metrics() -> None:
    cases = [
        ExtractionEvaluationCase(
            case_id="structured-fee-table",
            text=(
                "<table>"
                "<tr><th>Maximum Aggregate Offering Amount</th></tr>"
                "<tr><td>$125,000,000</td></tr>"
                "</table>"
            ),
            expected_fields={"registration.total_dollar_registered": 125_000_000.0},
        ),
        ExtractionEvaluationCase(
            case_id="negative-control",
            text="No offering or registration capacity is stated here.",
            expected_fields={"registration.total_dollar_registered": None},
        ),
    ]

    span_summary = evaluate_extraction_benchmark(cases, variant="span_window")
    table_summary = evaluate_extraction_benchmark(cases, variant="table_section")

    assert span_summary.variant == "span_window"
    assert span_summary.true_positive == 0
    assert span_summary.abstention == 1
    assert table_summary.variant == "table_section"
    assert table_summary.true_positive == 1
    assert table_summary.true_negative == 1
    assert table_summary.false_positive == 0
    assert table_summary.provenance_validated == 1
    assert table_summary.validator_pass == 1
    assert table_summary.p95_runtime_ms >= 0.0
