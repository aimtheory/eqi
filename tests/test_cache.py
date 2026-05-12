import json
import sqlite3
import threading
import time
from pathlib import Path

from eqi.cache import CacheStore
from eqi.dilution_schema import DilutionSchema
from eqi.filing_docs import submission_txt_url


def test_set_state_waits_for_short_lived_write_lock(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    locker = sqlite3.connect(db_path, timeout=1.0, check_same_thread=False)
    locker.execute("PRAGMA journal_mode=WAL")
    locker.execute("BEGIN IMMEDIATE")
    locker.execute(
        "INSERT OR REPLACE INTO app_state (state_key, state_value_json, updated_at) VALUES (?, ?, ?)",
        ("held", '"lock"', 1),
    )

    errors: list[Exception] = []

    def writer() -> None:
        try:
            cache.set_state("after_lock", {"ok": True})
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=writer)
    thread.start()
    time.sleep(0.2)
    locker.commit()
    thread.join(timeout=5)

    assert not errors
    assert cache.get_state("after_lock") == {"ok": True}

    locker.close()
    cache.close()


def test_schema_initialization_runs_once_per_db_path(tmp_path: Path, monkeypatch) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    init_calls = 0
    original = CacheStore._init_schema_on_conn

    def counted_init(conn: sqlite3.Connection) -> None:
        nonlocal init_calls
        init_calls += 1
        original(conn)

    monkeypatch.setattr(CacheStore, "_init_schema_on_conn", counted_init)

    first = CacheStore(db_path)
    second = CacheStore(db_path)
    third = CacheStore(db_path)
    try:
        assert init_calls == 1
    finally:
        first.close()
        second.close()
        third.close()


def test_dilution_schema_initialization_runs_once_per_db_path(tmp_path: Path, monkeypatch) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    init_calls = 0
    original = DilutionSchema._init_schema_on_conn

    def counted_init(conn: sqlite3.Connection) -> None:
        nonlocal init_calls
        init_calls += 1
        original(conn)

    monkeypatch.setattr(DilutionSchema, "_init_schema_on_conn", counted_init)

    DilutionSchema.ensure_schema_initialized(db_path)
    first = DilutionSchema(db_path)
    second = DilutionSchema(db_path)
    third = DilutionSchema(db_path)
    try:
        assert init_calls == 1
    finally:
        first.close()
        second.close()
        third.close()


def test_claim_next_filing_document_job_is_single_winner_under_concurrency(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    seed = CacheStore(db_path)
    accession = "0000000000-26-000001"
    cik = "0000123456"
    seed.upsert_filing_document_job(
        accession=accession,
        cik=cik,
        submission_url=submission_txt_url(cik=cik, accession=accession),
        storage_dir=str(tmp_path / "filings"),
    )
    seed.close()

    barrier = threading.Barrier(3)
    results: list[dict | None] = []
    errors: list[Exception] = []

    def claimer() -> None:
        store = CacheStore(db_path)
        try:
            barrier.wait(timeout=5)
            results.append(store.claim_next_filing_document_job(max_attempts=3))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            store.close()

    t1 = threading.Thread(target=claimer)
    t2 = threading.Thread(target=claimer)
    t1.start()
    t2.start()
    barrier.wait(timeout=5)
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert not errors
    claimed = [row for row in results if row is not None]
    assert len(claimed) == 1
    assert claimed[0]["accession"] == accession
    assert claimed[0]["status"] == "fetching"

    final_store = CacheStore(db_path)
    try:
        doc = final_store.get_filing_document(accession)
        assert doc is not None
        assert doc["status"] == "fetching"
        assert int(doc["attempts"] or 0) == 1
    finally:
        final_store.close()


def test_claim_filing_document_job_claims_specific_pending_accession(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    accession = "0000000000-26-000002"
    cik = "0000123456"

    cache.upsert_filing_document_job(
        accession=accession,
        cik=cik,
        submission_url=submission_txt_url(cik=cik, accession=accession),
        storage_dir=str(tmp_path / "filings"),
    )

    claimed = cache.claim_filing_document_job(accession=accession, max_attempts=3)
    assert claimed is not None
    assert claimed["accession"] == accession
    assert claimed["status"] == "fetching"
    assert int(claimed["attempts"] or 0) == 1
    assert cache.claim_filing_document_job(accession=accession, max_attempts=3) is None

    doc = cache.get_filing_document(accession)
    assert doc is not None
    assert doc["status"] == "fetching"
    assert int(doc["attempts"] or 0) == 1

    cache.close()


def test_ticker_mapping_quality_summary_counts_mapped_and_unmapped_rows(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    cache.insert_filing_event(
        {
            "accession": "0000000000-26-000003",
            "cik": "0000123456",
            "ticker": "ACME",
            "form_type": "S-3",
            "filed_date": "2026-02-01",
            "updated_at": "2026-02-01T12:00:00Z",
            "index_url": "https://example.com/acme-s3",
            "company_name": "ACME CORP",
            "title": "S-3 Registration Statement",
        }
    )
    cache.insert_filing_event(
        {
            "accession": "0000000000-26-000004",
            "cik": "0000654321",
            "ticker": None,
            "form_type": "424B5",
            "filed_date": "2026-02-01",
            "updated_at": "2026-02-01T12:05:00Z",
            "index_url": "https://example.com/unmapped-424b5",
            "company_name": "UNMAPPED CORP",
            "title": "424B5 Prospectus Supplement",
        }
    )

    summary = cache.ticker_mapping_quality_summary()

    assert summary["total_rows"] == 2
    assert summary["mapped_rows"] == 1
    assert summary["rows_without_ticker"] == 1
    assert summary["row_mapping_ratio"] == 0.5
    assert summary["distinct_ciks"] == 2
    assert summary["mapped_ciks"] == 1
    assert summary["unmapped_ciks"] == 1
    assert summary["cik_mapping_ratio"] == 0.5
    assert summary["distinct_tickers"] == 1
    remediation = summary["remediation"]
    assert isinstance(remediation, dict)
    assert remediation["method"] == (
        "normalize CIK to 10 digits, map exact CIK to ticker, preserve null ticker when SEC has no public ticker"
    )
    cache.close()


def test_offering_fact_coverage_summary_counts_extracted_and_queryable_facts(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    try:
        cache.insert_filing_event(
            {
                "accession": "0000000000-26-000005",
                "cik": "0000123456",
                "ticker": "ACME",
                "form_type": "S-1",
                "filed_date": "2026-02-01",
                "updated_at": "2026-02-01T12:00:00Z",
                "index_url": "https://example.com/acme-s1",
                "company_name": "ACME CORP",
                "title": "S-1 Registration Statement",
            }
        )
        cache.insert_filing_event(
            {
                "accession": "0000000000-26-000006",
                "cik": "0000654321",
                "ticker": "NOTE",
                "form_type": "8-K",
                "filed_date": "2026-02-02",
                "updated_at": "2026-02-02T12:00:00Z",
                "index_url": "https://example.com/note-8k",
                "company_name": "NOTE CORP",
                "title": "8-K Current Report",
            }
        )
        cache.update_filing_event_extracted_facts(
            "0000000000-26-000005",
            json.dumps(
                {
                    "facts": [
                        {"field": "offering_shares", "value": 1000},
                        {"field": "warrant_exercise_price", "value": 7.5},
                    ]
                }
            ),
        )
        cache.update_filing_event_extracted_facts(
            "0000000000-26-000006",
            json.dumps({"facts": [{"field": "convertible_principal", "value": 2_500_000}]}),
        )
        schema.insert_offering("0000123456", "ACME", "0000000000-26-000005", "S-1", "2026-02-01", "FILED")
        schema.insert_warrant("0000123456", "ACME", "0000000000-26-000005", "2026-02-01", "OUTSTANDING")
        schema.insert_convertible("0000654321", "NOTE", "0000000000-26-000006", "2026-02-02", principal_amount=2_500_000)

        summary = cache.offering_fact_coverage_summary()

        assert summary["extracted_rows"] == 2
        assert summary["rows_with_offering_facts"] == 1
        assert summary["rows_with_warrant_facts"] == 1
        assert summary["rows_with_convertible_facts"] == 1
        assert summary["rows_with_any_tracked_fact"] == 2
        assert summary["queryable_offerings"] == 1
        assert summary["queryable_warrants"] == 1
        assert summary["queryable_convertibles"] == 1
        assert summary["convertible_fact_ratio"] == 0.5
    finally:
        schema.close()
        cache.close()


def test_status_snapshot_offering_fact_count_delta_updates_bounded_read_model(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    try:
        cache.set_status_summary_snapshot(
            {
                "source": "test",
                "offering_fact_counts": {
                    "extracted_rows": 2,
                    "queryable_offerings": 1,
                    "queryable_registrations": 0,
                    "queryable_warrants": 1,
                    "queryable_convertibles": 0,
                },
            }
        )

        updated = cache.apply_offering_fact_count_delta(
            delta={"extracted_rows": 3, "queryable_warrants": 2},
            source="stage_b_test",
            metadata={"selected_accessions": ["0000000000-26-000099"]},
        )
        snapshot = cache.get_status_summary_snapshot()

        assert updated == {
            "extracted_rows": 5,
            "queryable_offerings": 1,
            "queryable_registrations": 0,
            "queryable_warrants": 3,
            "queryable_convertibles": 0,
        }
        assert snapshot["offering_fact_counts"] == updated
        assert snapshot["offering_fact_counts_source"] == "stage_b_test"
        assert snapshot["offering_fact_counts_last_delta"] == {"extracted_rows": 3, "queryable_warrants": 2}
        assert snapshot["offering_fact_counts_metadata"] == {"selected_accessions": ["0000000000-26-000099"]}
    finally:
        cache.close()


def test_status_snapshot_offering_fact_count_delta_ignores_duplicate_idempotency_key(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    try:
        first = cache.apply_offering_fact_count_delta(
            delta={"extracted_rows": 3, "queryable_warrants": 2},
            source="stage_b_seed",
            idempotency_key="stage-b-shadow-20260511-001",
        )
        second = cache.apply_offering_fact_count_delta(
            delta={"extracted_rows": 3, "queryable_warrants": 2},
            source="stage_b_seed",
            idempotency_key="stage-b-shadow-20260511-001",
        )
        snapshot = cache.get_status_summary_snapshot()

        assert second == first
        assert snapshot["offering_fact_counts"] == {
            "extracted_rows": 3,
            "queryable_offerings": 0,
            "queryable_registrations": 0,
            "queryable_warrants": 2,
            "queryable_convertibles": 0,
        }
        assert snapshot["offering_fact_counts_applied_keys"] == ["stage-b-shadow-20260511-001"]
    finally:
        cache.close()


def test_status_snapshot_offering_fact_count_delta_serializes_concurrent_publishers(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    seed = CacheStore(db_path)
    seed.close()
    barrier = threading.Barrier(3)
    errors: list[Exception] = []

    def publish(delta: dict[str, int], key: str) -> None:
        store = CacheStore(db_path)
        try:
            barrier.wait(timeout=5)
            store.apply_offering_fact_count_delta(delta=delta, source="stage_b_test", idempotency_key=key)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            store.close()

    t1 = threading.Thread(target=publish, args=({"extracted_rows": 1, "queryable_offerings": 1}, "run-a"))
    t2 = threading.Thread(target=publish, args=({"extracted_rows": 2, "queryable_warrants": 1}, "run-b"))
    t1.start()
    t2.start()
    barrier.wait(timeout=5)
    t1.join(timeout=5)
    t2.join(timeout=5)

    final = CacheStore(db_path)
    try:
        snapshot = final.get_status_summary_snapshot()
        assert not errors
        assert snapshot["offering_fact_counts"] == {
            "extracted_rows": 3,
            "queryable_offerings": 1,
            "queryable_registrations": 0,
            "queryable_warrants": 1,
            "queryable_convertibles": 0,
        }
        assert set(snapshot["offering_fact_counts_applied_keys"]) == {"run-a", "run-b"}
    finally:
        final.close()


def test_status_snapshot_offering_fact_counts_exact_seed_is_idempotent(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    try:
        report_counts = {
            "extracted_rows": 3,
            "queryable_offerings": 26,
            "queryable_registrations": 26,
            "queryable_warrants": 4,
            "queryable_convertibles": 1,
        }
        first = cache.set_offering_fact_counts_snapshot(
            counts=report_counts,
            source="stage_b_shadow_report_seed",
            metadata={"run_id": "stage-b-shadow-20260511-001"},
            idempotency_key="stage-b-shadow-20260511-001",
        )
        second = cache.set_offering_fact_counts_snapshot(
            counts={"extracted_rows": 99, "queryable_warrants": 99},
            source="stage_b_shadow_report_seed",
            metadata={"run_id": "stage-b-shadow-20260511-001"},
            idempotency_key="stage-b-shadow-20260511-001",
        )
        snapshot = cache.get_status_summary_snapshot()

        assert first == report_counts
        assert second == report_counts
        assert snapshot["offering_fact_counts"] == report_counts
        assert snapshot["offering_fact_counts_last_exact_counts"] == report_counts
        assert snapshot["offering_fact_counts_applied_keys"] == ["stage-b-shadow-20260511-001"]
    finally:
        cache.close()


def test_status_summary_atomic_update_starts_from_latest_snapshot(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    refresher = CacheStore(db_path)
    publisher = CacheStore(db_path)
    try:
        refresher.set_status_summary_snapshot({"source": "before-refresh", "store": {"total_events": 11}})
        publisher.apply_offering_fact_count_delta(
            delta={"extracted_rows": 3, "queryable_warrants": 2},
            source="stage_b_test",
            idempotency_key="stage-b-shadow-20260511-001",
        )

        def update(snapshot: dict) -> dict:
            snapshot["source"] = "bounded-refresh"
            snapshot["filing_docs"] = {"total": 2}
            return snapshot

        updated = refresher.update_status_summary_snapshot(update)

        assert updated["source"] == "bounded-refresh"
        assert updated["filing_docs"] == {"total": 2}
        assert updated["offering_fact_counts"] == {
            "extracted_rows": 3,
            "queryable_offerings": 0,
            "queryable_registrations": 0,
            "queryable_warrants": 2,
            "queryable_convertibles": 0,
        }
        assert updated["offering_fact_counts_applied_keys"] == ["stage-b-shadow-20260511-001"]
    finally:
        publisher.close()
        refresher.close()


def test_pit_dataset_manifest_reports_counts_missingness_and_quality(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    try:
        cache.insert_filing_event(
            {
                "accession": "0000000000-26-000007",
                "cik": "0000123456",
                "ticker": "ACME",
                "form_type": "S-1",
                "filed_date": "2026-02-03",
                "updated_at": "2026-02-03T12:00:00Z",
                "index_url": "https://example.com/acme-s1",
                "company_name": "ACME CORP",
                "title": "S-1 Registration Statement",
            }
        )
        cache.update_missing_shares_for_cik(
            "0000123456",
            shares_outstanding=1_000_000,
            shares_authorized=2_000_000,
            as_of_date="2026-02-03",
            tag_used_outstanding="dei:EntityCommonStockSharesOutstanding",
            tag_used_authorized="us-gaap:CommonStockSharesAuthorized",
        )
        cache.update_filing_event_extracted_facts(
            "0000000000-26-000007",
            json.dumps({"facts": [{"field": "offering_shares", "value": 1000}], "extraction_method": "deterministic"}),
        )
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

        manifest = cache.pit_dataset_manifest(source_start="2026-02-01", source_end="2026-02-28", extraction_version="deterministic")

        assert manifest["dataset"] == "eqi_pit_dilution"
        assert manifest["source_window"] == {"start": "2026-02-01", "end": "2026-02-28"}
        assert manifest["extraction_version"] == "deterministic"
        assert manifest["counts"]["filing_events"] == 1
        assert manifest["counts"]["mapped_rows"] == 1
        assert manifest["counts"]["dilution_scores"] == 1
        assert manifest["counts"]["issuer_states"] == 1
        assert manifest["missingness"]["rows_without_ticker"] == 0
        assert manifest["missingness"]["rows_missing_shares"] == 0
        assert manifest["missingness"]["rows_missing_extracted_facts"] == 0
        assert manifest["quality_status"] == "PASS"
        assert manifest["stop_the_line"] is False
    finally:
        schema.close()
        cache.close()


def test_pit_dataset_manifest_flags_stop_the_line_quality_gates(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    try:
        manifest = cache.pit_dataset_manifest()

        assert manifest["counts"]["filing_events"] == 0
        assert manifest["quality_status"] == "STOP"
        assert manifest["stop_the_line"] is True
        stop_gates = {gate["name"] for gate in manifest["quality_gates"] if gate["status"] == "STOP"}
        assert "source_rows_present" in stop_gates
        assert "pit_scores_present" in stop_gates
    finally:
        cache.close()


def test_pit_dataset_manifest_scopes_pit_counts_to_source_window_ciks(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    try:
        cache.insert_filing_event(
            {
                "accession": "0000000000-26-000010",
                "cik": "0000123456",
                "ticker": "ACME",
                "form_type": "S-1",
                "filed_date": "2026-02-03",
                "updated_at": "2026-02-03T12:00:00Z",
                "index_url": "https://example.com/acme-s1",
                "company_name": "ACME CORP",
                "title": "S-1 Registration Statement",
            }
        )
        schema.insert_issuer_state("0000654321", "OTHER", {"shares_outstanding": 10, "shares_authorized": 20})
        schema.insert_dilution_score(
            "0000654321",
            "OTHER",
            {"offering_ability": 1, "dilution_pct": 1, "offering_frequency": 1, "cash_need": 1, "warrant_exercise_risk": 1},
            "Low",
            "v1.0",
            '{"offering_ability":1,"dilution_pct":1,"offering_frequency":1,"cash_need":1,"warrant_exercise_risk":1}',
            None,
        )

        manifest = cache.pit_dataset_manifest(source_start="2026-02-01", source_end="2026-02-28")

        assert manifest["counts"]["filing_events"] == 1
        assert manifest["counts"]["dilution_scores"] == 0
        assert manifest["counts"]["issuer_states"] == 0
        stop_gates = {gate["name"] for gate in manifest["quality_gates"] if gate["status"] == "STOP"}
        assert "pit_scores_present" in stop_gates
        assert "issuer_state_present" in stop_gates
    finally:
        schema.close()
        cache.close()


def test_walk_forward_validation_pack_rejects_without_labels_and_controls(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    try:
        for year in (2024, 2025, 2026):
            accession = f"0000000000-{year % 100:02d}-000001"
            cache.insert_filing_event(
                {
                    "accession": accession,
                    "cik": "0000123456",
                    "ticker": "ACME",
                    "form_type": "S-1",
                    "filed_date": f"{year}-02-03",
                    "updated_at": f"{year}-02-03T12:00:00Z",
                    "index_url": f"https://example.com/acme-{year}",
                    "company_name": "ACME CORP",
                    "title": "S-1 Registration Statement",
                }
            )
            cache.update_missing_shares_for_cik(
                "0000123456",
                shares_outstanding=1_000_000,
                shares_authorized=2_000_000,
                as_of_date=f"{year}-02-03",
                tag_used_outstanding="dei:EntityCommonStockSharesOutstanding",
                tag_used_authorized="us-gaap:CommonStockSharesAuthorized",
            )
            cache.update_filing_event_extracted_facts(
                accession,
                json.dumps({"facts": [{"field": "offering_shares", "value": 1000}], "extraction_method": "deterministic"}),
            )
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

        pack = cache.walk_forward_validation_evidence_pack(source_start="2024-01-01", source_end="2026-12-31")

        assert pack["validation_status"] == "REJECTED"
        assert pack["paper_trading_eligibility"]["decision"] == "REJECTED"
        assert pack["walk_forward_results"]["folds_available"] == 3
        assert pack["walk_forward_results"]["folds"][0]["result_status"] == "NOT_RUN_LABELS_UNAVAILABLE"
        assert pack["walk_forward_results"]["folds"][0]["validation_window"] == {
            "start": "2024-02-03",
            "end": "2024-02-03",
        }
        assert pack["walk_forward_results"]["folds"][1]["train_window"] == {
            "start": "2024-01-01",
            "end": "2024-02-03",
        }
        stop_gates = {gate["name"] for gate in pack["quality_gates"] if gate["status"] == "STOP"}
        assert "return_labels_present" in stop_gates
        assert "negative_controls_run" in stop_gates
        assert "cost_slippage_applied" in stop_gates
    finally:
        schema.close()
        cache.close()


def test_deterministic_signal_contract_serializes_with_no_llm_execution_path(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    try:
        cache.insert_filing_event(
            {
                "accession": "0000000000-26-000020",
                "cik": "0000123456",
                "ticker": "ACME",
                "form_type": "S-1",
                "filed_date": "2026-02-03",
                "updated_at": "2026-02-03T12:00:00Z",
                "index_url": "https://example.com/acme-s1",
                "company_name": "ACME CORP",
                "title": "S-1 Registration Statement",
            }
        )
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

        contract = cache.deterministic_signal_contract(source_start="2026-02-01", source_end="2026-02-28")
        contract2 = cache.deterministic_signal_contract(source_start="2026-02-01", source_end="2026-02-28")

        assert contract["contract_name"] == "eqi_dilution_signal_v1"
        assert contract["deterministic"] is True
        assert contract["execution_path"]["llm_allowed"] is False
        assert contract["execution_path"]["agent_allowed"] is False
        assert contract["serialization"]["format"] == "canonical_json"
        assert len(contract["serialization"]["sha256"]) == 64
        assert contract["serialization"]["sha256"] == contract2["serialization"]["sha256"]
        assert contract["inputs"]["manifest_lock"] == "quality_snapshot_ref_v1"
        assert contract["inputs"]["required_tables"] == ["filing_events", "dilution_scores", "issuer_state"]
    finally:
        schema.close()
        cache.close()


def test_paper_shadow_gate_rejects_and_accepts_by_manifest_and_evidence(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    try:
        cache.insert_filing_event(
            {
                "accession": "0000000000-26-000021",
                "cik": "0000123456",
                "ticker": "ACME",
                "form_type": "S-1",
                "filed_date": "2026-02-03",
                "updated_at": "2026-02-03T12:00:00Z",
                "index_url": "https://example.com/acme-s1",
                "company_name": "ACME CORP",
                "title": "S-1 Registration Statement",
            }
        )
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

        rejected = cache.paper_shadow_gate(source_start="2026-02-01", source_end="2026-02-28")
        approved_evidence = {
            "dataset": "eqi_pit_dilution",
            "pack_version": "1.0",
            "extraction_version": "deterministic",
            "source_window": {"start": "2026-02-01", "end": "2026-02-28"},
            "validation_status": "APPROVED",
            "paper_trading_eligibility": {"decision": "APPROVED", "blockers": []},
            "walk_forward_results": {"status": "APPROVED", "folds_available": 3, "folds": []},
            "stop_the_line": False,
        }
        accepted = cache.paper_shadow_gate(
            source_start="2026-02-01",
            source_end="2026-02-28",
            validation_evidence=approved_evidence,
        )

        assert rejected["decision"] == "REJECTED"
        rejected_stop_gates = {gate["name"] for gate in rejected["quality_gates"] if gate["status"] == "STOP"}
        assert "validation_evidence_ref_present" in rejected_stop_gates
        assert "validation_evidence_ref_bound" in rejected_stop_gates
        assert "validation_evidence_approved" in rejected_stop_gates
        assert accepted["decision"] == "ACCEPTED"
        assert accepted["stop_the_line"] is False
        assert accepted["validation_evidence_ref"] == accepted["computed_validation_evidence_ref"]
    finally:
        schema.close()
        cache.close()


def test_risk_readiness_rejects_when_disabled(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    try:
        cache.set_signal_risk_disabled(disabled=True, reason="operator stop")

        gate = cache.risk_readiness_gate(target_stage="paper")

        assert gate["decision"] == "REJECTED"
        assert gate["risk_control_state"]["disabled"] is True
        assert gate["risk_control_state"]["disable_reason"] == "operator stop"
        stop_gates = {g["name"] for g in gate["quality_gates"] if g["status"] == "STOP"}
        assert "eqi_signal_not_disabled" in stop_gates
    finally:
        cache.close()


def test_risk_readiness_rejects_when_disable_state_missing(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    try:
        gate = cache.risk_readiness_gate(target_stage="paper")

        assert gate["decision"] == "REJECTED"
        assert gate["risk_control_state"]["state_present"] is False
        assert gate["risk_control_state"]["disabled"] is True
        stop_gates = {g["name"] for g in gate["quality_gates"] if g["status"] == "STOP"}
        assert "eqi_signal_disable_state_observable" in stop_gates
    finally:
        cache.close()


def test_risk_readiness_rejects_live_without_risk_signoff(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    try:
        gate = cache.risk_readiness_gate(target_stage="live")

        assert gate["decision"] == "REJECTED"
        stop_gates = {g["name"] for g in gate["quality_gates"] if g["status"] == "STOP"}
        assert "risk_signoff_ref_present" in stop_gates
        assert "risk_signoff_approved" in stop_gates
        assert "risk_owner_role_valid" in stop_gates
    finally:
        cache.close()


def test_risk_readiness_accepts_approved_paper_state(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    try:
        cache.insert_filing_event(
            {
                "accession": "0000000000-26-000030",
                "cik": "0000123456",
                "ticker": "ACME",
                "form_type": "S-1",
                "filed_date": "2026-02-03",
                "updated_at": "2026-02-03T12:00:00Z",
                "index_url": "https://example.com/acme-s1",
                "company_name": "ACME CORP",
                "title": "S-1 Registration Statement",
            }
        )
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
        cache.set_signal_risk_disabled(disabled=False, reason="paper approved test")
        approved_evidence = {
            "dataset": "eqi_pit_dilution",
            "pack_version": "1.0",
            "extraction_version": "deterministic",
            "source_window": {"start": "2026-02-01", "end": "2026-02-28"},
            "validation_status": "APPROVED",
            "paper_trading_eligibility": {"decision": "APPROVED", "blockers": []},
            "walk_forward_results": {"status": "APPROVED", "folds_available": 3, "folds": []},
            "stop_the_line": False,
        }

        gate = cache.risk_readiness_gate(
            target_stage="paper",
            source_start="2026-02-01",
            source_end="2026-02-28",
            validation_evidence=approved_evidence,
        )

        assert gate["decision"] == "ACCEPTED"
        assert gate["stop_the_line"] is False
        assert gate["risk_control_state"]["disabled"] is False
        pass_gates = {g["name"] for g in gate["quality_gates"] if g["status"] == "PASS"}
        assert "capital_at_risk_signoff_not_required" in pass_gates
    finally:
        schema.close()
        cache.close()


def test_risk_readiness_accepts_approved_live_with_bound_risk_signoff(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    try:
        cache.insert_filing_event(
            {
                "accession": "0000000000-26-000031",
                "cik": "0000123456",
                "ticker": "ACME",
                "form_type": "S-1",
                "filed_date": "2026-02-03",
                "updated_at": "2026-02-03T12:00:00Z",
                "index_url": "https://example.com/acme-s1",
                "company_name": "ACME CORP",
                "title": "S-1 Registration Statement",
            }
        )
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
        cache.set_signal_risk_disabled(disabled=False, reason="live approved test")
        approved_evidence = {
            "dataset": "eqi_pit_dilution",
            "pack_version": "1.0",
            "extraction_version": "deterministic",
            "source_window": {"start": "2026-02-01", "end": "2026-02-28"},
            "validation_status": "APPROVED",
            "paper_trading_eligibility": {"decision": "APPROVED", "blockers": []},
            "walk_forward_results": {"status": "APPROVED", "folds_available": 3, "folds": []},
            "stop_the_line": False,
        }
        contract = cache.deterministic_signal_contract(source_start="2026-02-01", source_end="2026-02-28")
        risk_signoff = {
            "contract_sha256": contract["serialization"]["sha256"],
            "risk_status": "APPROVED",
            "owner_role": "portfolio-risk-manager",
            "target_stage": "live",
            "max_notional_usd": 0,
            "kill_criteria_acknowledged": True,
        }

        gate = cache.risk_readiness_gate(
            target_stage="live",
            source_start="2026-02-01",
            source_end="2026-02-28",
            validation_evidence=approved_evidence,
            risk_signoff=risk_signoff,
        )

        assert gate["decision"] == "ACCEPTED"
        assert gate["stop_the_line"] is False
        assert gate["risk_signoff_ref"] == gate["computed_risk_signoff_ref"]
        pass_gates = {g["name"] for g in gate["quality_gates"] if g["status"] == "PASS"}
        assert "risk_signoff_approved" in pass_gates
        assert "no_order_generation_execution_path" in pass_gates
    finally:
        schema.close()
        cache.close()


def test_risk_readiness_rejects_live_with_wrong_risk_signoff_details(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    try:
        cache.set_signal_risk_disabled(disabled=False, reason="bad signoff test")
        gate = cache.risk_readiness_gate(
            target_stage="live",
            risk_signoff={
                "contract_sha256": "wrong",
                "risk_status": "APPROVED",
                "owner_role": "not-risk",
                "target_stage": "paper",
                "max_notional_usd": 0,
                "kill_criteria_acknowledged": False,
            },
        )

        stop_gates = {g["name"] for g in gate["quality_gates"] if g["status"] == "STOP"}
        assert "risk_owner_role_valid" in stop_gates
        assert "risk_target_stage_matches" in stop_gates
        assert "risk_contract_matches" in stop_gates
        assert "kill_criteria_acknowledged" in stop_gates
    finally:
        cache.close()
