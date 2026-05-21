from __future__ import annotations

import json
from pathlib import Path
import sqlite3

from eqi.real_cohort_extraction_benchmark import (
    load_taxonomy_cases,
    run_real_cohort_benchmark,
)


def test_load_taxonomy_cases_reads_supported_buckets(tmp_path: Path) -> None:
    taxonomy = tmp_path / "taxonomy.json"
    taxonomy.write_text(
        json.dumps(
            {
                "samples": {
                    "registration_capacity_missing": {
                        "fee_table": [
                            {
                                "accession": "0001-23-000001",
                                "cik": "0000000001",
                                "filed_date": "2023-01-01",
                                "form_type": "S-3",
                                "snippets": ["Calculation of filing fee"],
                            }
                        ]
                    },
                    "offering_terms_missing": {
                        "offering": [
                            {
                                "accession": "0001-23-000002",
                                "cik": "0000000002",
                                "filed_date": "2023-01-02",
                                "form_type": "424B5",
                                "snippets": ["gross proceeds"],
                            }
                        ]
                    },
                    "warrant_underlying_missing": {
                        "not_in_scope": [{"accession": "0001-23-000003"}]
                    },
                }
            }
        )
    )

    cases = load_taxonomy_cases(taxonomy)

    assert [case.accession for case in cases] == ["0001-23-000001", "0001-23-000002"]
    assert {case.bucket for case in cases} == {"offering_terms_missing", "registration_capacity_missing"}


def test_real_cohort_benchmark_writes_artifact_and_reports_table_lift(tmp_path: Path) -> None:
    data_root = tmp_path / ".eqi-data"
    filings = data_root / "filings" / "000123"
    filings.mkdir(parents=True)
    primary = filings / "primary.txt"
    raw = filings / "submission.txt"
    primary.write_text("Plain document with Maximum Aggregate Offering Amount but no amount nearby.")
    raw.write_text(
        "<DOCUMENT><TYPE>S-3</TYPE><TEXT><html><body>"
        "<table><tr><th>Maximum Aggregate Offering Amount</th></tr>"
        "<tr><td>$125,000,000</td></tr></table>"
        "</body></html></TEXT></DOCUMENT>"
    )
    db = data_root / "eqi.sqlite"
    _create_document_db(
        db,
        [
            (
                "000123",
                "ready",
                ".eqi-data/filings/000123/primary.txt",
                ".eqi-data/filings/000123/submission.txt",
                "abc123",
            )
        ],
    )
    taxonomy = _write_taxonomy(tmp_path, ["000123"])
    output_dir = tmp_path / "artifacts"

    result = run_real_cohort_benchmark(
        taxonomy_path=taxonomy,
        db_path=db,
        data_root=data_root,
        output_dir=output_dir,
        run_id="test-run",
    )

    assert result["counts"] == {
        "cases": 1,
        "by_status": {"benchmarked": 1},
        "by_bucket": {"registration_capacity_missing": 1},
        "by_class": {"registration_capacity_missing:fee_table": 1},
    }
    variant_metrics = result["variant_metrics"]
    assert isinstance(variant_metrics, dict)
    span_window_metrics = variant_metrics["span_window"]
    table_section_metrics = variant_metrics["table_section"]
    assert isinstance(span_window_metrics, dict)
    assert isinstance(table_section_metrics, dict)
    assert span_window_metrics["accepted_cases"] == 0
    assert table_section_metrics["accepted_cases"] == 1
    assert table_section_metrics["provenance_validated_cases"] == 1
    metrics_by_bucket = result["variant_metrics_by_bucket"]
    assert isinstance(metrics_by_bucket, dict)
    registration_metrics = metrics_by_bucket["registration_capacity_missing"]
    assert isinstance(registration_metrics, dict)
    assert registration_metrics["table_section"]["accepted_cases"] == 1
    hybrid_decision = result["hybrid_decision"]
    assert isinstance(hybrid_decision, dict)
    decisions = hybrid_decision["decisions"]
    assert isinstance(decisions, dict)
    registration_decision = decisions["registration_capacity_missing"]
    assert isinstance(registration_decision, dict)
    assert registration_decision["status"] == "review_candidate"
    assert registration_decision["preferred_variant"] == "table_section"
    offering_decision = decisions["offering_terms_missing"]
    assert isinstance(offering_decision, dict)
    assert offering_decision["status"] == "unavailable"
    assert offering_decision["reason"] == "no benchmarked cases for bucket"
    recommendation = result["recommendation"]
    assert isinstance(recommendation, str)
    assert recommendation.startswith("Table-section extraction produced additional accepted cases")
    artifact_path_value = result["artifact_path"]
    assert isinstance(artifact_path_value, str)
    artifact_path = Path(artifact_path_value)
    assert artifact_path.exists()
    assert artifact_path.name == "real-cohort-extraction-benchmark-test-run.json"
    assert result["artifact_sha256"]


def test_real_cohort_benchmark_reports_missing_text_without_writes(tmp_path: Path) -> None:
    data_root = tmp_path / ".eqi-data"
    data_root.mkdir()
    db = data_root / "eqi.sqlite"
    _create_document_db(db, [("000999", "ready", None, None, "def456")])
    taxonomy = _write_taxonomy(tmp_path, ["000999"])

    result = run_real_cohort_benchmark(
        taxonomy_path=taxonomy,
        db_path=db,
        data_root=data_root,
        run_id="missing-text",
    )

    counts = result["counts"]
    variant_metrics = result["variant_metrics"]
    assert isinstance(counts, dict)
    assert isinstance(variant_metrics, dict)
    table_section_metrics = variant_metrics["table_section"]
    assert isinstance(table_section_metrics, dict)
    assert counts["by_status"] == {"missing_text": 1}
    assert table_section_metrics["benchmarked_cases"] == 0
    assert "artifact_path" not in result


def test_real_cohort_benchmark_keeps_span_window_for_offering_terms(tmp_path: Path) -> None:
    data_root = tmp_path / ".eqi-data"
    filings = data_root / "filings" / "000456"
    filings.mkdir(parents=True)
    primary = filings / "primary.txt"
    raw = filings / "submission.txt"
    offering_text = (
        "Public Offering Price (1) Underwriting Discount Offering Proceeds "
        "to Issuer, Before Expenses Per Note 100.000 % 0.200 % 99.800 % "
        "Notes Total $ 500,000,000 $ 1,000,000 $ 499,000,000"
    )
    primary.write_text(offering_text)
    raw.write_text("<DOCUMENT><TYPE>424B5</TYPE><TEXT>No structured offering table.</TEXT></DOCUMENT>")
    db = data_root / "eqi.sqlite"
    _create_document_db(
        db,
        [
            (
                "000456",
                "ready",
                ".eqi-data/filings/000456/primary.txt",
                ".eqi-data/filings/000456/submission.txt",
                "def456",
            )
        ],
    )
    taxonomy = _write_offering_taxonomy(tmp_path, ["000456"])

    result = run_real_cohort_benchmark(
        taxonomy_path=taxonomy,
        db_path=db,
        data_root=data_root,
        run_id="offering-run",
    )

    metrics_by_bucket = result["variant_metrics_by_bucket"]
    assert isinstance(metrics_by_bucket, dict)
    offering_metrics = metrics_by_bucket["offering_terms_missing"]
    assert isinstance(offering_metrics, dict)
    assert offering_metrics["span_window"]["accepted_cases"] == 1
    assert offering_metrics["table_section"]["accepted_cases"] == 0
    assert offering_metrics["full_text"]["accepted_cases"] == 1
    hybrid_decision = result["hybrid_decision"]
    assert isinstance(hybrid_decision, dict)
    decisions = hybrid_decision["decisions"]
    assert isinstance(decisions, dict)
    offering_decision = decisions["offering_terms_missing"]
    assert isinstance(offering_decision, dict)
    assert offering_decision["status"] == "keep_span_window"
    assert offering_decision["preferred_variant"] == "span_window"
    assert offering_decision["full_text_review_only_cases"] == 1
    registration_decision = decisions["registration_capacity_missing"]
    assert isinstance(registration_decision, dict)
    assert registration_decision["status"] == "unavailable"
    assert registration_decision["reason"] == "no benchmarked cases for bucket"


def test_real_cohort_benchmark_hybrid_recommendation_requires_both_buckets(tmp_path: Path) -> None:
    data_root = tmp_path / ".eqi-data"
    registration_filings = data_root / "filings" / "000123"
    offering_filings = data_root / "filings" / "000456"
    registration_filings.mkdir(parents=True)
    offering_filings.mkdir(parents=True)
    (registration_filings / "primary.txt").write_text(
        "Plain document with Maximum Aggregate Offering Amount but no amount nearby."
    )
    (registration_filings / "submission.txt").write_text(
        "<DOCUMENT><TYPE>S-3</TYPE><TEXT><html><body>"
        "<table><tr><th>Maximum Aggregate Offering Amount</th></tr>"
        "<tr><td>$125,000,000</td></tr></table>"
        "</body></html></TEXT></DOCUMENT>"
    )
    (offering_filings / "primary.txt").write_text(
        "Public Offering Price (1) Underwriting Discount Offering Proceeds "
        "to Issuer, Before Expenses Per Note 100.000 % 0.200 % 99.800 % "
        "Notes Total $ 500,000,000 $ 1,000,000 $ 499,000,000"
    )
    (offering_filings / "submission.txt").write_text(
        "<DOCUMENT><TYPE>424B5</TYPE><TEXT>No structured offering table.</TEXT></DOCUMENT>"
    )
    db = data_root / "eqi.sqlite"
    _create_document_db(
        db,
        [
            (
                "000123",
                "ready",
                ".eqi-data/filings/000123/primary.txt",
                ".eqi-data/filings/000123/submission.txt",
                "abc123",
            ),
            (
                "000456",
                "ready",
                ".eqi-data/filings/000456/primary.txt",
                ".eqi-data/filings/000456/submission.txt",
                "def456",
            ),
        ],
    )
    taxonomy = _write_hybrid_taxonomy(tmp_path, registration_accessions=["000123"], offering_accessions=["000456"])

    result = run_real_cohort_benchmark(
        taxonomy_path=taxonomy,
        db_path=db,
        data_root=data_root,
        run_id="hybrid-run",
    )

    recommendation = result["recommendation"]
    assert isinstance(recommendation, str)
    assert recommendation.startswith("Use a hybrid review path")
    hybrid_decision = result["hybrid_decision"]
    assert isinstance(hybrid_decision, dict)
    decisions = hybrid_decision["decisions"]
    assert isinstance(decisions, dict)
    assert decisions["registration_capacity_missing"]["preferred_variant"] == "table_section"
    assert decisions["offering_terms_missing"]["preferred_variant"] == "span_window"


def _write_taxonomy(tmp_path: Path, accessions: list[str]) -> Path:
    taxonomy = tmp_path / "taxonomy.json"
    taxonomy.write_text(
        json.dumps(
            {
                "samples": {
                    "registration_capacity_missing": {
                        "fee_table": [
                            {
                                "accession": accession,
                                "cik": "0000000001",
                                "filed_date": "2024-01-01",
                                "form_type": "S-3",
                                "snippets": [],
                            }
                            for accession in accessions
                        ]
                    }
                }
            }
        )
    )
    return taxonomy


def _write_offering_taxonomy(tmp_path: Path, accessions: list[str]) -> Path:
    taxonomy = tmp_path / "offering-taxonomy.json"
    taxonomy.write_text(
        json.dumps(
            {
                "samples": {
                    "offering_terms_missing": {
                        "offering_note_terms": [
                            {
                                "accession": accession,
                                "cik": "0000000002",
                                "filed_date": "2024-01-02",
                                "form_type": "424B5",
                                "snippets": [],
                            }
                            for accession in accessions
                        ]
                    }
                }
            }
        )
    )
    return taxonomy


def _write_hybrid_taxonomy(
    tmp_path: Path,
    *,
    registration_accessions: list[str],
    offering_accessions: list[str],
) -> Path:
    taxonomy = tmp_path / "hybrid-taxonomy.json"
    taxonomy.write_text(
        json.dumps(
            {
                "samples": {
                    "registration_capacity_missing": {
                        "fee_table": [
                            {
                                "accession": accession,
                                "cik": "0000000001",
                                "filed_date": "2024-01-01",
                                "form_type": "S-3",
                                "snippets": [],
                            }
                            for accession in registration_accessions
                        ]
                    },
                    "offering_terms_missing": {
                        "offering_note_terms": [
                            {
                                "accession": accession,
                                "cik": "0000000002",
                                "filed_date": "2024-01-02",
                                "form_type": "424B5",
                                "snippets": [],
                            }
                            for accession in offering_accessions
                        ]
                    },
                }
            }
        )
    )
    return taxonomy


def _create_document_db(db_path: Path, rows: list[tuple[str, str, str | None, str | None, str]]) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "create table filing_documents ("
            "accession text primary key, status text, text_path text, raw_path text, sha256 text)"
        )
        conn.executemany(
            "insert into filing_documents (accession, status, text_path, raw_path, sha256) values (?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()
