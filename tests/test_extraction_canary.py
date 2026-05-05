from __future__ import annotations

import hashlib
from pathlib import Path

from eqi.cache import CacheStore
from eqi.dilution_schema import DilutionSchema
from eqi.extraction_canary import run_cached_extraction_canary, snapshot_canary_tables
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
    text: str,
) -> None:
    cache.insert_filing_event(
        {
            "accession": accession,
            "cik": cik,
            "ticker": ticker,
            "form_type": form_type,
            "filed_date": "2026-02-01",
            "updated_at": "2026-02-01T12:00:00Z",
            "index_url": "https://example.com/canary",
            "company_name": "ACME CORP",
            "title": f"{form_type} Canary Filing",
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


def test_cached_extraction_canary_applies_once_and_rerun_is_idempotent(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    accession = "0000000000-26-100001"
    try:
        _insert_event_and_ready_doc(
            cache,
            tmp_path,
            accession=accession,
            text=(FIXTURES / "sample_s1.txt").read_text(encoding="utf-8"),
        )

        first = run_cached_extraction_canary(cache=cache, schema=schema, accessions=[accession])
        first_result = first.results[0]

        assert first_result.status == "applied"
        assert first_result.extraction_method == "deterministic"
        assert first_result.overall_confidence is not None
        assert first_result.overall_confidence >= 0.7
        assert first_result.tracked_fields == [
            "gross_proceeds",
            "offering_price",
            "offering_shares",
            "warrant_exercise_price",
            "warrant_expiration",
        ]
        assert first.after.counts["current_extracted_filing_events"] == 1
        assert first.after.counts["offerings"] == 1
        assert first.after.counts["warrants"] == 1
        assert first.after.counts["dilution_scores"] == 1

        after_first = snapshot_canary_tables(cache)
        second = run_cached_extraction_canary(cache=cache, schema=schema, accessions=[accession])

        assert second.results[0].status == "skipped_existing"
        assert second.after.fingerprints == after_first.fingerprints
        assert second.after.counts == after_first.counts
    finally:
        schema.close()
        cache.close()


def test_cached_extraction_canary_keeps_no_fact_filings_unknown(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    accession = "0000000000-26-100002"
    try:
        _insert_event_and_ready_doc(
            cache,
            tmp_path,
            accession=accession,
            text="This filing contains no extractable offering, warrant, or convertible facts.",
        )

        report = run_cached_extraction_canary(cache=cache, schema=schema, accessions=[accession])
        result = report.results[0]
        event = cache.get_latest_filing_event_by_accession(accession)

        assert result.status == "skipped_no_tracked_facts"
        assert result.score_id is None
        assert event is not None
        assert event["extracted_facts_json"] is None
        assert report.after.counts["current_extracted_filing_events"] == 0
        assert report.after.counts["offerings"] == 0
        assert report.after.counts["registrations"] == 0
        assert report.after.counts["warrants"] == 0
        assert report.after.counts["convertibles"] == 0
        assert report.after.counts["dilution_scores"] == 0
    finally:
        schema.close()
        cache.close()
