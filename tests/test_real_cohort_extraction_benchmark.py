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
