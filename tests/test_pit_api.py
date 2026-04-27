import json
from pathlib import Path
import time
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from eqi.cache import CacheStore
from eqi.dilution_schema import DilutionSchema
from eqi.main import create_app, get_cache


def _seed_cache(cache: CacheStore) -> None:
    cache.insert_filing_event(
        {
            "accession": "0000000000-25-000100",
            "cik": "0000123456",
            "ticker": "ACME",
            "form_type": "S-1",
            "filed_date": "2026-01-10",
            "updated_at": "2026-01-10T12:00:00Z",
            "index_url": "https://example.com/acme-s1",
            "company_name": "ACME CORP",
            "title": "S-1 Registration Statement",
        }
    )


def _seed_schema(schema: DilutionSchema) -> tuple[int, int]:
    first_id = schema.insert_dilution_score(
        "0000123456",
        "ACME",
        {"offering_ability": 10, "dilution_pct": 20, "offering_frequency": 30, "cash_need": 40, "warrant_exercise_risk": 50},
        "High",
        "v1",
        '{"offering_ability":1,"dilution_pct":1,"offering_frequency":1,"cash_need":1,"warrant_exercise_risk":1}',
        None,
    )
    assert first_id is not None
    time.sleep(1.1)
    second_id = schema.insert_dilution_score(
        "0000123456",
        "ACME",
        {"offering_ability": 11, "dilution_pct": 21, "offering_frequency": 31, "cash_need": 41, "warrant_exercise_risk": 51},
        "Medium",
        "v2",
        '{"offering_ability":1,"dilution_pct":1,"offering_frequency":1,"cash_need":1,"warrant_exercise_risk":1}',
        None,
    )
    assert second_id is not None
    return first_id, second_id


def test_pit_history_returns_correct_version(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    schema = DilutionSchema(str(tmp_path / "eqi.sqlite"))
    try:
        _seed_cache(cache)
        first_id, _second_id = _seed_schema(schema)
        first = schema.get_dilution_score_by_id(first_id)
        assert first is not None
        first_as_of = datetime.fromtimestamp(int(first["effective_from"]) + 0.5, tz=timezone.utc).isoformat().replace("+00:00", "Z")

        time.sleep(1.1)
        schema.insert_dilution_score(
            "0000123456",
            "ACME",
            {"offering_ability": 12, "dilution_pct": 22, "offering_frequency": 32, "cash_need": 42, "warrant_exercise_risk": 52},
            "Low",
            "v3",
            '{"offering_ability":1,"dilution_pct":1,"offering_frequency":1,"cash_need":1,"warrant_exercise_risk":1}',
            None,
        )

        app = create_app()
        app.dependency_overrides[get_cache] = lambda: cache
        app.dependency_overrides[create_app.__globals__["get_dilution_schema"]] = lambda: schema
        client = TestClient(app)

        response = client.get(f"/api/v1/dilution/ACME/history?as_of={first_as_of}")
        assert response.status_code == 200
        assert response.json()["score_id"] == first_id
    finally:
        cache.close()
        schema.close()


def test_pit_missing_data_returns_404(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    schema = DilutionSchema(str(tmp_path / "eqi.sqlite"))
    try:
        _seed_cache(cache)
        app = create_app()
        app.dependency_overrides[get_cache] = lambda: cache
        app.dependency_overrides[create_app.__globals__["get_dilution_schema"]] = lambda: schema
        client = TestClient(app)

        response = client.get("/api/v1/dilution/ACME/history?as_of=2020-01-01")
        assert response.status_code == 404
    finally:
        cache.close()
        schema.close()


def test_invalid_as_of_returns_400(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    schema = DilutionSchema(str(tmp_path / "eqi.sqlite"))
    try:
        _seed_cache(cache)
        app = create_app()
        app.dependency_overrides[get_cache] = lambda: cache
        app.dependency_overrides[create_app.__globals__["get_dilution_schema"]] = lambda: schema
        client = TestClient(app)

        response = client.get("/api/v1/dilution/ACME/history?as_of=not-a-date")
        assert response.status_code == 400
    finally:
        cache.close()
        schema.close()


def test_current_endpoint_returns_latest_version(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    schema = DilutionSchema(str(tmp_path / "eqi.sqlite"))
    try:
        _seed_cache(cache)
        _first_id, second_id = _seed_schema(schema)
        app = create_app()
        app.dependency_overrides[get_cache] = lambda: cache
        app.dependency_overrides[create_app.__globals__["get_dilution_schema"]] = lambda: schema
        client = TestClient(app)

        response = client.get("/api/v1/dilution/ACME/current")
        assert response.status_code == 200
        assert response.json()["score_id"] == second_id
    finally:
        cache.close()
        schema.close()


def test_inventory_pit_queries(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    try:
        _seed_cache(cache)
        schema.insert_offering("0000123456", "ACME", "0001", "S-1", "2026-01-05", "FILED")
        schema.insert_offering("0000123456", "ACME", "0002", "S-1/A", "2026-02-05", "WITHDRAWN")
        schema.insert_registration("0000123456", "ACME", "0003", "S-3", "2026-01-06", "ACTIVE")
        schema.insert_warrant("0000123456", "ACME", "0004", "2026-01-07", "ACTIVE")
        schema.insert_convertible("0000123456", "ACME", "0005", "2026-01-08", principal_amount=5.0)

        app = create_app()
        app.dependency_overrides[get_cache] = lambda: cache
        app.dependency_overrides[create_app.__globals__["get_dilution_schema"]] = lambda: schema
        client = TestClient(app)

        offerings = client.get("/api/v1/offerings/ACME?as_of=2026-01-31")
        registrations = client.get("/api/v1/registrations/ACME?as_of=2026-01-31")
        warrants = client.get("/api/v1/warrants/ACME?as_of=2026-01-31")
        convertibles = client.get("/api/v1/convertibles/ACME?as_of=2026-01-31")

        assert offerings.status_code == registrations.status_code == warrants.status_code == convertibles.status_code == 200
        assert len(offerings.json()["offerings"]) == 1
        assert len(registrations.json()["registrations"]) == 1
        assert len(warrants.json()["warrants"]) == 1
        assert len(convertibles.json()["convertibles"]) == 1
    finally:
        cache.close()
        schema.close()


def test_pit_manifest_endpoint_returns_manifest_and_quality_gates(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    try:
        _seed_cache(cache)
        cache.update_missing_shares_for_cik(
            "0000123456",
            shares_outstanding=1_000_000,
            shares_authorized=2_000_000,
            as_of_date="2026-01-10",
            tag_used_outstanding="dei:EntityCommonStockSharesOutstanding",
            tag_used_authorized="us-gaap:CommonStockSharesAuthorized",
        )
        cache.update_filing_event_extracted_facts(
            "0000000000-25-000100",
            json.dumps({"facts": [{"field": "offering_shares", "value": 1000}], "extraction_method": "deterministic"}),
        )
        schema.insert_issuer_state("0000123456", "ACME", {"shares_outstanding": 1_000_000, "shares_authorized": 2_000_000})
        _seed_schema(schema)

        app = create_app()
        app.dependency_overrides[get_cache] = lambda: cache
        app.dependency_overrides[create_app.__globals__["get_dilution_schema"]] = lambda: schema
        client = TestClient(app)

        response = client.get("/api/v1/pit/manifest?source_start=2026-01-01&source_end=2026-01-31&extraction_version=deterministic-v1")

        assert response.status_code == 200
        payload = response.json()
        assert payload["dataset"] == "eqi_pit_dilution"
        assert payload["source_window"] == {"start": "2026-01-01", "end": "2026-01-31"}
        assert payload["extraction_version"] == "deterministic-v1"
        assert payload["counts"]["filing_events"] == 1
        assert payload["counts"]["dilution_scores"] >= 1
        assert payload["quality_status"] == "PASS"
        assert payload["stop_the_line"] is False
    finally:
        cache.close()
        schema.close()


def test_pit_manifest_endpoint_rejects_inverted_source_window(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    schema = DilutionSchema(str(tmp_path / "eqi.sqlite"))
    try:
        app = create_app()
        app.dependency_overrides[get_cache] = lambda: cache
        app.dependency_overrides[create_app.__globals__["get_dilution_schema"]] = lambda: schema
        client = TestClient(app)

        response = client.get("/api/v1/pit/manifest?source_start=2026-02-01&source_end=2026-01-01")

        assert response.status_code == 400
    finally:
        cache.close()
        schema.close()


def test_walk_forward_endpoint_returns_research_evidence_pack(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    try:
        _seed_cache(cache)
        _seed_schema(schema)
        schema.insert_issuer_state("0000123456", "ACME", {"shares_outstanding": 1_000_000, "shares_authorized": 2_000_000})

        app = create_app()
        app.dependency_overrides[get_cache] = lambda: cache
        app.dependency_overrides[create_app.__globals__["get_dilution_schema"]] = lambda: schema
        client = TestClient(app)

        response = client.get("/api/v1/research/walk-forward?source_start=2026-01-01&source_end=2026-01-31")

        assert response.status_code == 200
        payload = response.json()
        assert payload["dataset"] == "eqi_pit_dilution"
        assert payload["hypotheses"][0]["id"] == "eqi-dilution-risk-forward-underperformance"
        assert payload["paper_trading_eligibility"]["decision"] == "REJECTED"
        assert payload["validation_status"] == "REJECTED"
        assert payload["stop_the_line"] is True
    finally:
        cache.close()
        schema.close()


def test_walk_forward_endpoint_rejects_inverted_source_window(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    schema = DilutionSchema(str(tmp_path / "eqi.sqlite"))
    try:
        app = create_app()
        app.dependency_overrides[get_cache] = lambda: cache
        app.dependency_overrides[create_app.__globals__["get_dilution_schema"]] = lambda: schema
        client = TestClient(app)

        response = client.get("/api/v1/research/walk-forward?source_start=2026-02-01&source_end=2026-01-01")

        assert response.status_code == 400
    finally:
        cache.close()
        schema.close()


def test_signal_contract_and_paper_gate_endpoints(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    try:
        _seed_cache(cache)
        _seed_schema(schema)
        schema.insert_issuer_state("0000123456", "ACME", {"shares_outstanding": 1_000_000, "shares_authorized": 2_000_000})

        app = create_app()
        app.dependency_overrides[get_cache] = lambda: cache
        app.dependency_overrides[create_app.__globals__["get_dilution_schema"]] = lambda: schema
        client = TestClient(app)

        contract_response = client.get("/api/v1/signals/contract?source_start=2026-01-01&source_end=2026-01-31")
        gate_response = client.get("/api/v1/signals/paper-gate?source_start=2026-01-01&source_end=2026-01-31")

        assert contract_response.status_code == 200
        contract = contract_response.json()
        assert contract["contract_name"] == "eqi_dilution_signal_v1"
        assert contract["execution_path"]["llm_allowed"] is False
        assert contract["execution_path"]["agent_allowed"] is False
        assert gate_response.status_code == 200
        gate = gate_response.json()
        assert gate["decision"] == "REJECTED"
        assert gate["stop_the_line"] is True
        assert gate["contract_sha256"] == contract["serialization"]["sha256"]
    finally:
        cache.close()
        schema.close()


def test_risk_readiness_endpoint_reports_fail_closed_live_gate(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    schema = DilutionSchema(str(tmp_path / "eqi.sqlite"))
    try:
        app = create_app()
        app.dependency_overrides[get_cache] = lambda: cache
        app.dependency_overrides[create_app.__globals__["get_dilution_schema"]] = lambda: schema
        client = TestClient(app)

        response = client.get("/api/v1/risk/readiness?target_stage=live")

        assert response.status_code == 200
        payload = response.json()
        assert payload["target_stage"] == "live"
        assert payload["decision"] == "REJECTED"
        assert payload["stop_the_line"] is True
        assert payload["risk_control_state"]["risk_metadata"]["owner_role"] == "portfolio-risk-manager"
        stop_gates = {g["name"] for g in payload["quality_gates"] if g["status"] == "STOP"}
        assert "risk_signoff_ref_present" in stop_gates
    finally:
        cache.close()
        schema.close()
