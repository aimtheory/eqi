from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from eqi.cache import CacheStore
from eqi.dilution_schema import DilutionSchema
from eqi.extraction_canary import CanaryTableSnapshot, run_stage_b_backfill_shadow, validate_stage_b_shadow
from eqi.filing_docs import submission_txt_url


FIXTURES = Path(__file__).parent / "fixtures"


def _insert_event_and_ready_doc(
    cache: CacheStore,
    tmp_path: Path,
    *,
    accession: str,
    cik: str = "0000123456",
    ticker: str | None = "ACME",
    form_type: str = "S-1",
    filed_date: str = "2026-02-01",
    text: str,
) -> None:
    cache.insert_filing_event(
        {
            "accession": accession,
            "cik": cik,
            "ticker": ticker,
            "form_type": form_type,
            "filed_date": filed_date,
            "updated_at": f"{filed_date}T12:00:00Z",
            "index_url": "https://example.com/stage-b",
            "company_name": "ACME CORP",
            "title": f"{form_type} Stage B Filing",
        }
    )
    storage_dir = tmp_path / "filings" / accession
    storage_dir.mkdir(parents=True, exist_ok=True)
    text_path = storage_dir / "primary.txt"
    text_path.write_text(text, encoding="utf-8")
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    cache.upsert_filing_document_job(
        accession=accession,
        cik=cik,
        submission_url=submission_txt_url(cik=cik, accession=accession),
        storage_dir=str(storage_dir),
    )
    cache.mark_filing_document_ready(
        accession,
        raw_path=str(text_path),
        text_path=str(text_path),
        primary_doc_type=form_type,
        primary_doc_filename="primary.txt",
        fetched_at=1,
        size_bytes=len(text.encode("utf-8")),
        sha256=digest,
    )


def _insert_event_and_pending_doc(cache: CacheStore, tmp_path: Path, *, accession: str, cik: str = "0000123456") -> None:
    cache.insert_filing_event(
        {
            "accession": accession,
            "cik": cik,
            "ticker": "ACME",
            "form_type": "S-1",
            "filed_date": "2026-02-02",
            "updated_at": "2026-02-02T12:00:00Z",
            "index_url": "https://example.com/stage-b-pending",
            "company_name": "ACME CORP",
            "title": "S-1 Pending Filing",
        }
    )
    storage_dir = tmp_path / "filings" / accession
    storage_dir.mkdir(parents=True, exist_ok=True)
    cache.upsert_filing_document_job(
        accession=accession,
        cik=cik,
        submission_url=submission_txt_url(cik=cik, accession=accession),
        storage_dir=str(storage_dir),
    )


def test_stage_b_shadow_refuses_unbounded_selection(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    try:
        with pytest.raises(ValueError, match="positive max_accessions"):
            run_stage_b_backfill_shadow(cache=cache, schema=schema)
    finally:
        schema.close()
        cache.close()


def test_stage_b_shadow_selects_ready_cached_docs_and_rerun_is_idempotent(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    ready_accession = "0000000000-26-200001"
    pending_accession = "0000000000-26-200002"
    try:
        _insert_event_and_ready_doc(
            cache,
            tmp_path,
            accession=ready_accession,
            text=(FIXTURES / "sample_s1.txt").read_text(encoding="utf-8"),
        )
        _insert_event_and_pending_doc(cache, tmp_path, accession=pending_accession)

        report = run_stage_b_backfill_shadow(
            cache=cache,
            schema=schema,
            run_id="stage-b-shadow-test",
            max_accessions=2,
            form_types=["S-1"],
        )

        assert report.mode == "stage_b_bounded_cached_backfill_shadow"
        assert report.selected_accessions == [ready_accession]
        assert report.compute_scores is False
        assert report.selection["run_id"] == "stage-b-shadow-test"
        assert report.first_run.results[0].status == "applied"
        assert report.first_run.after.counts["dilution_scores"] == 0
        assert report.rerun is not None
        assert report.rerun.results[0].status == "skipped_existing"
        assert report.stop_the_line is False
        assert report.findings == []
        assert report.status_snapshot_delta == {
            "extracted_rows": 1,
            "queryable_offerings": 1,
            "queryable_warrants": 1,
        }
        assert report.status_snapshot_counts["extracted_rows"] == 1
        assert report.status_snapshot_counts["queryable_offerings"] == 1
        assert report.status_snapshot_counts["queryable_warrants"] == 1
        snapshot = cache.get_status_summary_snapshot()
        assert snapshot["offering_fact_counts"] == report.status_snapshot_counts
        assert snapshot["offering_fact_counts_source"] == "stage_b_bounded_cached_backfill_shadow"
        assert snapshot["offering_fact_counts_metadata"]["run_id"] == "stage-b-shadow-test"
        assert snapshot["offering_fact_counts_applied_keys"] == ["stage-b-shadow-test"]
    finally:
        schema.close()
        cache.close()


def test_stage_b_shadow_explicit_accession_count_cannot_exceed_bound(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    try:
        with pytest.raises(ValueError, match="explicit accessions exceed max_accessions"):
            run_stage_b_backfill_shadow(
                cache=cache,
                schema=schema,
                accessions=["0000000000-26-200003", "0000000000-26-200004"],
                max_accessions=1,
            )
    finally:
        schema.close()
        cache.close()


def test_stage_b_shadow_explicit_accessions_still_require_bound(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    try:
        with pytest.raises(ValueError, match="positive max_accessions"):
            run_stage_b_backfill_shadow(
                cache=cache,
                schema=schema,
                accessions=["0000000000-26-200005"],
            )
    finally:
        schema.close()
        cache.close()


def test_stage_b_shadow_selection_order_filters_and_extracted_exclusion(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    extracted_accession = "0000000000-26-200006"
    selected_accession = "0000000000-26-200007"
    other_cik_accession = "0000000000-26-200008"
    try:
        _insert_event_and_ready_doc(
            cache,
            tmp_path,
            accession=extracted_accession,
            filed_date="2026-01-01",
            text="No tracked facts in this already extracted filing.",
        )
        cache.update_filing_event_extracted_facts(extracted_accession, '{"facts":[]}')
        _insert_event_and_ready_doc(
            cache,
            tmp_path,
            accession=selected_accession,
            filed_date="2026-01-02",
            text="No tracked facts in this selected filing.",
        )
        _insert_event_and_ready_doc(
            cache,
            tmp_path,
            accession=other_cik_accession,
            cik="0000999999",
            filed_date="2026-01-03",
            text="No tracked facts in another issuer filing.",
        )

        report = run_stage_b_backfill_shadow(
            cache=cache,
            schema=schema,
            max_accessions=1,
            ciks=["0000123456"],
            filed_date_start="2026-01-01",
            filed_date_end="2026-01-31",
            form_types=["S-1"],
        )

        assert report.selected_accessions == [selected_accession]
        assert report.first_run.results[0].status == "skipped_no_tracked_facts"
    finally:
        schema.close()
        cache.close()


def test_stage_b_shadow_reports_effective_range_and_duplicate_current_findings(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    accession = "0000000000-26-200009"
    try:
        _insert_event_and_ready_doc(
            cache,
            tmp_path,
            accession=accession,
            text="No tracked facts in this duplicate-current filing.",
        )
        current = cache.get_latest_filing_event_by_accession(accession)
        assert current is not None
        cache._conn.execute(
            """
            INSERT INTO filing_events (
                accession, cik, ticker, form_type, filed_date, updated_at, index_url,
                company_name, title, discovered_at, version, effective_from, effective_until, superseded_by
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 2, ?, NULL, NULL)
            """,
            (
                current["accession"],
                current["cik"],
                current["ticker"],
                current["form_type"],
                current["filed_date"],
                current["updated_at"],
                current["index_url"],
                current["company_name"],
                current["title"],
                current["discovered_at"],
                current["effective_from"],
            ),
        )
        cache._conn.commit()

        report = run_stage_b_backfill_shadow(
            cache=cache,
            schema=schema,
            accessions=[accession],
            max_accessions=1,
        )

        codes = {finding.code for finding in report.findings}
        assert report.stop_the_line is True
        assert "effective_range_overlap" in codes
        assert "duplicate_current_filing_event" in codes
    finally:
        schema.close()
        cache.close()


def test_stage_b_shadow_validation_stops_on_score_churn_without_compute() -> None:
    before = CanaryTableSnapshot(counts={"dilution_scores": 1}, fingerprints={"dilution_scores": "before"})
    after = CanaryTableSnapshot(counts={"dilution_scores": 1}, fingerprints={"dilution_scores": "after"})

    findings = validate_stage_b_shadow(
        before=before,
        after=after,
        before_scores={},
        after_scores={},
        compute_scores=False,
    )

    assert [finding.code for finding in findings] == ["score_churn_without_compute_scores"]
    assert findings[0].severity == "stop"


def test_stage_b_shadow_validation_stops_on_unknown_to_low_transition() -> None:
    snapshot = CanaryTableSnapshot(counts={"dilution_scores": 0}, fingerprints={"dilution_scores": "same"})

    findings = validate_stage_b_shadow(
        before=snapshot,
        after=snapshot,
        before_scores={"0000123456": None},
        after_scores={
            "0000123456": {
                "rating": "Low",
                "functional_fingerprint": "after",
                "weights_sha256": "weights",
                "raw_inputs_sha256": "raw-inputs",
            }
        },
        compute_scores=False,
    )

    assert [finding.code for finding in findings] == ["unknown_to_low_transition"]
    assert findings[0].severity == "stop"
    assert findings[0].cik == "0000123456"


def test_stage_b_shadow_validation_stops_on_non_idempotent_rerun() -> None:
    before = CanaryTableSnapshot(counts={"dilution_scores": 0}, fingerprints={"dilution_scores": "same"})
    after = CanaryTableSnapshot(counts={"dilution_scores": 0}, fingerprints={"dilution_scores": "same"})
    rerun = type(
        "SyntheticRerun",
        (),
        {"after": CanaryTableSnapshot(counts={"dilution_scores": 1}, fingerprints={"dilution_scores": "changed"})},
    )()

    findings = validate_stage_b_shadow(
        before=before,
        after=after,
        before_scores={},
        after_scores={},
        rerun=rerun,
        compute_scores=False,
    )

    assert [finding.code for finding in findings] == ["rerun_not_idempotent"]
    assert findings[0].severity == "stop"
