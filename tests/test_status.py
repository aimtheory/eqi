import json
from pathlib import Path

from fastapi.testclient import TestClient

from eqi.cache import CacheStore
from eqi.config import Settings
from eqi.dilution_schema import DilutionSchema
from eqi.main import _refresh_status_summary_snapshot, create_app, get_cache, get_settings


def test_status_reports_watcher_state_and_store_count(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    filings_dir = tmp_path / "filings"
    filing_doc = filings_dir / "0000000000-25-000001" / "primary.txt"
    filing_doc.parent.mkdir(parents=True)
    filing_doc.write_bytes(b"x" * 1536)
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)

    cache.set_state("watcher.last_poll_at", 1700000000)
    cache.set_state("watcher.last_poll_seen", 50)
    cache.set_state("watcher.last_poll_relevant", 2)
    cache.set_state("watcher.last_poll_inserted", 1)
    cache.set_state("watcher.last_inserted_at", 1700000001)
    cache.set_state("watcher.last_poll_latest_updated_at", "2026-01-30T12:00:00Z")
    cache.set_state("historical_repair.in_progress", True)
    cache.set_state("historical_repair.current_month", "2021-01-01")
    cache.set_state("historical_repair.start_date", "2021-01-30")
    cache.set_state("historical_repair.end_date", "2021-02-28")
    cache.set_state("historical_repair.max_months_per_run", 2)
    cache.set_state("historical_repair.heartbeat_at", 1700000002)
    cache.set_state("historical_repair.lease_ttl_seconds", 60)

    settings = Settings(
        sec_user_agent="test",
        cache_ttl_seconds=60,
        tickers_cache_ttl_seconds=60,
        cache_db_path=db_path,
        sec_timeout_seconds=5.0,
        sec_rate_limit_rps=10.0,
        filing_doc_cache_dir=str(filings_dir),
        enable_filing_watcher=True,
        edgar_poll_interval_seconds=1.0,
        edgar_atom_count=10,
        backfill_on_start=True,
        backfill_days=1,
        backfill_max_events=100,
    )

    app = create_app()
    app.dependency_overrides[get_cache] = lambda: cache
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)

    resp = client.get("/api/v1/status?detail=full")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["backfill"]["configured_on_start"] is True
    assert payload["backfill"]["days"] == 1
    assert payload["backfill"]["max_events"] == 100
    assert payload["historical_repair"]["start_date"] == "2021-01-30"
    assert payload["historical_repair"]["end_date"] == "2021-02-28"
    assert payload["historical_repair"]["max_months_per_run"] == 2
    assert payload["historical_repair"]["in_progress"] is True
    assert payload["historical_repair"]["state"] == "running"
    assert payload["historical_repair"]["restart"]["safe_to_start"] is False
    assert payload["historical_repair"]["restart"]["mode"] == "cronjob"
    assert payload["historical_repair"]["heartbeat_at"] == 1700000002
    assert payload["historical_repair"]["lease_ttl_seconds"] == 60
    assert payload["historical_repair"]["current_month"] == "2021-01-01"
    assert payload["historical_repair"]["checkpoint"]["year"] is None
    assert payload["watcher"]["enabled"] is True
    assert payload["watcher"]["last_poll_at"] == 1700000000
    assert payload["watcher"]["last_poll_seen"] == 50
    assert payload["watcher"]["last_poll_relevant"] == 2
    assert payload["watcher"]["last_poll_inserted"] == 1
    assert payload["watcher"]["last_inserted_at"] == 1700000001
    assert payload["watcher"]["last_poll_latest_updated_at"] == "2026-01-30T12:00:00Z"
    assert payload["store"]["total_events"] == 0
    assert payload["storage"]["total_bytes"] >= 1536
    assert isinstance(payload["storage"]["total_human"], str)
    assert payload["storage"]["components"]["filing_docs"]["bytes"] == 1536
    assert payload["storage"]["components"]["filing_docs"]["human"] == "1.5 KiB"
    assert payload["storage"]["components"]["cache_db"]["bytes"] > 0
    assert payload["shares_enrichment"]["coverage"]["total_rows"] == 0
    assert payload["shares_enrichment"]["coverage"]["row_complete_ratio"] == 0.0
    assert payload["offering_facts"]["coverage"]["extracted_rows"] == 0
    assert payload["offering_facts"]["coverage"]["queryable_convertibles"] == 0
    assert payload["pit_manifest"]["quality_status"] == "STOP"
    assert payload["pit_manifest"]["stop_the_line"] is True
    assert payload["walk_forward_validation"]["validation_status"] == "REJECTED"
    assert payload["walk_forward_validation"]["stop_the_line"] is True
    assert payload["walk_forward_validation"]["paper_trading_eligibility"]["decision"] == "REJECTED"
    assert payload["signal_contract"]["contract_name"] == "eqi_dilution_signal_v1"
    assert payload["signal_contract"]["deterministic"] is True
    assert payload["signal_contract"]["execution_path"]["llm_allowed"] is False
    assert payload["signal_paper_gate"]["decision"] == "REJECTED"
    assert payload["signal_paper_gate"]["stop_the_line"] is True
    assert payload["risk_readiness"]["decision"] == "REJECTED"
    assert payload["risk_readiness"]["stop_the_line"] is True
    assert payload["risk_readiness"]["risk_control_state"]["state_present"] is False
    assert payload["risk_readiness"]["risk_control_state"]["disabled"] is True
    assert payload["risk_readiness"]["risk_control_state"]["risk_metadata"]["owner_role"] == "portfolio-risk-manager"
    assert payload["ticker_mapping"]["total_rows"] == 0
    assert payload["ticker_mapping"]["row_mapping_ratio"] == 0.0
    assert payload["reconciliation"]["daily_lag_days"] == 1
    assert payload["reconciliation"]["rolling_days"] == 30
    assert "S-1" in payload["reconciliation"]["canonical_form_scope"]
    assert payload["reconciliation"]["last_result"] is None
    assert payload["filing_docs"]["backlog"]["total"] == 0
    assert payload["filing_docs"]["backlog"]["ready_ratio"] == 0.0
    assert isinstance(payload.get("hint"), str)

    cache.insert_filing_event(
        {
            "accession": "0000000000-25-000001",
            "cik": "0000123456",
            "ticker": "ACME",
            "form_type": "8-K",
            "filed_date": "2026-01-29",
            "updated_at": "2026-01-29T12:00:00Z",
            "index_url": "https://example.com/acme-8k",
            "company_name": "ACME CORP",
            "title": "8-K Current Report",
        }
    )
    cache.update_missing_shares_for_cik(
        "0000123456",
        shares_outstanding=1_000_000,
        shares_authorized=2_000_000,
        as_of_date="2026-01-29",
        tag_used_outstanding="dei:EntityCommonStockSharesOutstanding",
        tag_used_authorized="us-gaap:CommonStockSharesAuthorized",
    )
    cache.update_filing_event_extracted_facts(
        "0000000000-25-000001",
        json.dumps(
            {
                "facts": [
                    {"field": "offering_shares", "value": 1000},
                    {"field": "warrant_exercise_price", "value": 7.5},
                    {"field": "convertible_principal", "value": 2_500_000},
                ]
            }
        ),
    )
    schema.insert_convertible("0000123456", "ACME", "0000000000-25-000001", "2026-01-29", principal_amount=2_500_000)
    schema.insert_issuer_state("0000123456", "ACME", {"shares_outstanding": 1_000_000, "shares_authorized": 2_000_000})
    schema.insert_dilution_score(
        "0000123456",
        "ACME",
        {"offering_ability": 1, "dilution_pct": 1, "offering_frequency": 1, "cash_need": 1, "warrant_exercise_risk": 1},
        "Low",
        "v1.0",
        '{"offering_ability":1,"dilution_pct":1,"offering_frequency":1,"cash_need":1,"warrant_exercise_risk":1}',
        None,
    )
    cache.insert_filing_event(
        {
            "accession": "0000000000-25-000002",
            "cik": "0000654321",
            "ticker": None,
            "form_type": "S-3",
            "filed_date": "2026-01-29",
            "updated_at": "2026-01-29T12:05:00Z",
            "index_url": "https://example.com/no-ticker-s3",
            "company_name": "NO TICKER CORP",
            "title": "S-3 Registration Statement",
        }
    )
    payload2 = client.get("/api/v1/status?detail=full").json()
    assert payload2["store"]["total_events"] == 2
    assert payload2["ticker_mapping"]["total_rows"] == 2
    assert payload2["ticker_mapping"]["mapped_rows"] == 1
    assert payload2["ticker_mapping"]["rows_without_ticker"] == 1
    assert payload2["ticker_mapping"]["row_mapping_ratio"] == 0.5
    assert payload2["ticker_mapping"]["distinct_ciks"] == 2
    assert payload2["ticker_mapping"]["mapped_ciks"] == 1
    assert payload2["ticker_mapping"]["unmapped_ciks"] == 1
    assert payload2["ticker_mapping"]["cik_mapping_ratio"] == 0.5
    assert payload2["ticker_mapping"]["distinct_tickers"] == 1
    assert payload2["ticker_mapping"]["remediation"]["source"] == "SEC company_tickers.json via SecClient.get_company_tickers"
    assert payload2["shares_enrichment"]["coverage"]["total_rows"] == 1
    assert payload2["shares_enrichment"]["coverage"]["rows_with_both"] == 1
    assert payload2["shares_enrichment"]["coverage"]["rows_missing_any"] == 0
    assert payload2["shares_enrichment"]["coverage"]["row_complete_ratio"] == 1.0
    assert payload2["offering_facts"]["coverage"]["extracted_rows"] == 1
    assert payload2["offering_facts"]["coverage"]["rows_with_offering_facts"] == 1
    assert payload2["offering_facts"]["coverage"]["rows_with_warrant_facts"] == 1
    assert payload2["offering_facts"]["coverage"]["rows_with_convertible_facts"] == 1
    assert payload2["offering_facts"]["coverage"]["queryable_convertibles"] == 1
    assert payload2["pit_manifest"]["counts"]["filing_events"] == 2
    assert payload2["pit_manifest"]["counts"]["dilution_scores"] == 1
    assert payload2["pit_manifest"]["quality_status"] == "WARN"
    assert payload2["pit_manifest"]["stop_the_line"] is False
    assert payload2["walk_forward_validation"]["validation_status"] == "REJECTED"
    assert payload2["walk_forward_validation"]["walk_forward_results"]["folds_available"] == 1
    assert payload2["signal_contract"]["contract_version"] == "1.0"
    assert len(payload2["signal_contract"]["sha256"]) == 64
    assert payload2["signal_paper_gate"]["contract_sha256"] == payload2["signal_contract"]["sha256"]
    assert payload2["risk_readiness"]["signal_gate_decision"] == "REJECTED"
    assert payload2.get("hint") is None

    schema.close()
    cache.close()


def test_status_summary_skips_full_readiness_pack_and_reports_waiting_repair(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    cache.set_state("historical_repair.in_progress", False)
    cache.set_state("historical_repair.last_result", {"months_processed": 1, "remaining_months_estimate": 62})
    cache.set_state("historical_repair.current_month", "2021-02-01")
    cache.set_state("backfill_pipeline.last_year", 2021)
    cache.set_state("backfill_pipeline.last_month", 2)

    settings = Settings(
        sec_user_agent="test",
        cache_ttl_seconds=60,
        tickers_cache_ttl_seconds=60,
        cache_db_path=db_path,
        sec_timeout_seconds=5.0,
        sec_rate_limit_rps=10.0,
        enable_filing_watcher=True,
        edgar_poll_interval_seconds=1.0,
        edgar_atom_count=10,
        backfill_on_start=False,
        backfill_days=1,
        backfill_max_events=100,
    )

    app = create_app()
    app.dependency_overrides[get_cache] = lambda: cache
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)

    payload = client.get("/api/v1/status").json()

    assert payload["detail"] == "summary"
    assert payload["historical_repair"]["in_progress"] is False
    assert payload["historical_repair"]["state"] == "waiting_next_run"
    assert payload["historical_repair"]["restart"]["safe_to_start"] is True
    assert payload["historical_repair"]["restart"]["name"] == "eqi-historical-repair"
    assert payload["historical_repair"]["last_result"]["remaining_months_estimate"] == 62
    assert payload["historical_repair"]["checkpoint"]["year"] == 2021
    assert payload["offering_facts"]["coverage"]["extracted_rows"] == 0
    assert "pit_manifest" not in payload
    assert "walk_forward_validation" not in payload
    assert "signal_contract" not in payload
    assert "risk_readiness" not in payload

    schema.close()
    cache.close()


def test_status_summary_reads_snapshot_without_live_scans(tmp_path: Path, monkeypatch) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    cache.set_status_summary_snapshot(
        {
            "generated_at": "2026-05-04T21:00:00+00:00",
            "source": "test",
            "store": {"total_events": 7},
            "ticker_mapping": {
                "total_rows": 7,
                "mapped_rows": 6,
                "rows_without_ticker": 1,
                "row_mapping_ratio": 6 / 7,
                "distinct_ciks": 7,
                "mapped_ciks": 6,
                "unmapped_ciks": 1,
                "cik_mapping_ratio": 6 / 7,
                "distinct_tickers": 6,
                "remediation": {
                    "source": "SEC company_tickers.json via SecClient.get_company_tickers",
                    "method": "normalize CIK to 10 digits, map exact CIK to ticker, preserve null ticker when SEC has no public ticker",
                },
            },
            "shares_enrichment_coverage": {
                "total_rows": 6,
                "rows_with_outstanding": 5,
                "rows_with_authorized": 4,
                "rows_with_both": 4,
                "rows_missing_any": 2,
                "row_complete_ratio": 4 / 6,
                "distinct_ciks": 6,
                "ciks_with_both": 4,
                "ciks_missing_any": 2,
                "cik_complete_ratio": 4 / 6,
            },
            "offering_fact_counts": {
                "extracted_rows": 3,
                "queryable_offerings": 1,
                "queryable_registrations": 2,
                "queryable_warrants": 3,
                "queryable_convertibles": 4,
            },
            "filing_docs": {
                "total": 5,
                "by_status": {"ready": 4, "pending": 1},
                "backlog": {
                    "total": 5,
                    "ready": 4,
                    "pending": 1,
                    "retryable_pending": 1,
                    "deferred_pending": 0,
                    "fetching": 0,
                    "stale_fetching": 0,
                    "error": 0,
                    "backlog": 1,
                    "ready_ratio": 0.8,
                },
            },
            "storage": {
                "total_bytes": 2048,
                "total_human": "2.0 KiB",
                "components": {
                    "cache_db": {"path": db_path, "bytes": 1024, "human": "1.0 KiB"},
                    "filing_docs": {"path": str(tmp_path / "filings"), "bytes": 1024, "human": "1.0 KiB"},
                },
            },
        }
    )

    def fail_scan(*_args, **_kwargs):
        raise AssertionError("summary status must not call live aggregate scans")

    for name in [
        "count_filing_events",
        "ticker_mapping_quality_summary",
        "count_filing_documents",
        "count_filing_documents_by_status",
        "filing_document_backlog_summary",
        "shares_enrichment_coverage_summary",
        "offering_fact_counts_summary",
        "offering_fact_coverage_summary",
        "pit_dataset_manifest",
        "walk_forward_validation_evidence_pack",
        "deterministic_signal_contract",
        "paper_shadow_gate",
        "risk_readiness_gate",
    ]:
        monkeypatch.setattr(cache, name, fail_scan)

    settings = Settings(
        sec_user_agent="test",
        cache_ttl_seconds=60,
        tickers_cache_ttl_seconds=60,
        cache_db_path=db_path,
        sec_timeout_seconds=5.0,
        sec_rate_limit_rps=10.0,
        enable_filing_watcher=True,
        edgar_poll_interval_seconds=1.0,
        edgar_atom_count=10,
        backfill_on_start=False,
        backfill_days=1,
        backfill_max_events=100,
    )

    app = create_app()
    app.dependency_overrides[get_cache] = lambda: cache
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)

    payload = client.get("/api/v1/status").json()

    assert payload["detail"] == "summary"
    assert payload["store"]["total_events"] == 7
    assert payload["ticker_mapping"]["mapped_rows"] == 6
    assert payload["shares_enrichment"]["coverage"]["rows_with_both"] == 4
    assert payload["offering_facts"]["coverage"]["queryable_convertibles"] == 4
    assert payload["filing_docs"]["total"] == 5
    assert payload["filing_docs"]["by_status"] == {"ready": 4, "pending": 1}
    assert payload["storage"]["total_human"] == "2.0 KiB"

    cache.close()


def test_status_snapshot_refresh_updates_filing_doc_readiness_outside_request_path(tmp_path: Path, monkeypatch) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    filings_dir = tmp_path / "filings"
    filings_dir.mkdir()
    (filings_dir / "doc.txt").write_bytes(b"x" * 512)

    cache = CacheStore(db_path)
    cache.set_status_summary_snapshot({"store": {"total_events": 11}, "storage": {"total_bytes": 0}})
    cache.set_offering_fact_counts_snapshot(
        counts={
            "extracted_rows": 3,
            "queryable_offerings": 26,
            "queryable_registrations": 26,
            "queryable_warrants": 4,
            "queryable_convertibles": 1,
        },
        source="stage_b_shadow_report_seed",
        metadata={"run_id": "stage-b-shadow-20260511-001"},
        idempotency_key="stage-b-shadow-20260511-001",
    )
    cache.upsert_filing_document_job(
        accession="0000000000-26-000001",
        cik="0000000001",
        submission_url="https://example.com/ready.txt",
        storage_dir=str(filings_dir / "ready"),
    )
    cache.mark_filing_document_ready(
        "0000000000-26-000001",
        raw_path=str(filings_dir / "ready" / "submission.txt"),
        text_path=str(filings_dir / "ready" / "primary.txt"),
        fetched_at=1700000000,
        size_bytes=256,
        sha256="a" * 64,
        primary_doc_type="8-K",
        primary_doc_filename="primary.htm",
    )
    cache.upsert_filing_document_job(
        accession="0000000000-26-000002",
        cik="0000000002",
        submission_url="https://example.com/pending.txt",
        storage_dir=str(filings_dir / "pending"),
    )
    cache.close()

    def fail_scan(*_args, **_kwargs):
        raise AssertionError("snapshot refresh must not rebuild unrelated live aggregate scans")

    for name in [
        "count_filing_events",
        "ticker_mapping_quality_summary",
        "shares_enrichment_coverage_summary",
        "offering_fact_counts_summary",
    ]:
        monkeypatch.setattr(CacheStore, name, fail_scan)

    settings = Settings(
        sec_user_agent="test",
        cache_ttl_seconds=60,
        tickers_cache_ttl_seconds=60,
        cache_db_path=db_path,
        sec_timeout_seconds=5.0,
        sec_rate_limit_rps=10.0,
        enable_filing_watcher=False,
        edgar_poll_interval_seconds=1.0,
        edgar_atom_count=10,
        backfill_on_start=False,
        backfill_days=1,
        backfill_max_events=100,
        filing_doc_cache_dir=str(filings_dir),
    )

    snapshot = _refresh_status_summary_snapshot(settings)

    assert snapshot["source"] == "bounded-refresh"
    assert snapshot["store"] == {"total_events": 11}
    assert snapshot["offering_fact_counts"] == {
        "extracted_rows": 3,
        "queryable_offerings": 26,
        "queryable_registrations": 26,
        "queryable_warrants": 4,
        "queryable_convertibles": 1,
    }
    assert snapshot["offering_fact_counts_metadata"] == {"run_id": "stage-b-shadow-20260511-001"}
    assert snapshot["filing_docs"]["total"] == 2
    assert snapshot["filing_docs"]["by_status"] == {"ready": 1, "pending": 1}
    assert snapshot["filing_docs"]["backlog"]["ready_ratio"] == 0.5
    assert snapshot["storage"]["total_bytes"] >= 512
