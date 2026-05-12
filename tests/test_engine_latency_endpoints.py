import time
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from eqi.cache import CacheStore
from eqi.dilution_schema import DilutionSchema
from eqi.main import create_app, get_cache


def _seed_data(cache: CacheStore, schema: DilutionSchema) -> None:
    cache.insert_filing_event(
        {
            "accession": "0000000000-26-000001",
            "cik": "0000123456",
            "ticker": "ACME",
            "form_type": "S-1",
            "filed_date": "2026-05-10",
            "updated_at": "2026-05-10T12:00:00Z",
            "index_url": "https://example.com/acme-s1",
            "company_name": "ACME CORP",
            "title": "S-1 Registration Statement",
        }
    )
    inserted = schema.insert_dilution_score(
        "0000123456",
        "ACME",
        {"offering_ability": 20, "dilution_pct": 30, "offering_frequency": 40, "cash_need": 50, "warrant_exercise_risk": 60},
        "High",
        "v1",
        '{"offering_ability":1,"dilution_pct":1,"offering_frequency":1,"cash_need":1,"warrant_exercise_risk":1}',
        None,
    )
    assert inserted is not None


def _seed_ticker_without_dilution_score(cache: CacheStore) -> None:
    cache.insert_filing_event(
        {
            "accession": "0000000000-26-000002",
            "cik": "0000654321",
            "ticker": "NOSCORE",
            "form_type": "S-1",
            "filed_date": "2026-05-10",
            "updated_at": "2026-05-10T12:30:00Z",
            "index_url": "https://example.com/noscore-s1",
            "company_name": "NOSCORE CORP",
            "title": "S-1 Registration Statement",
        }
    )


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    idx = max(0, min(len(ordered) - 1, int(len(ordered) * 0.95) - 1))
    return ordered[idx]


def test_engine_facing_endpoints_meet_local_smoke_budget(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    try:
        _seed_data(cache, schema)
        app = create_app()
        app.dependency_overrides[get_cache] = lambda: cache
        app.dependency_overrides[create_app.__globals__["get_dilution_schema"]] = lambda: schema
        client = TestClient(app)

        filings_times: list[float] = []
        dilution_times: list[float] = []
        for _ in range(40):
            started = time.perf_counter()
            filings = client.get("/api/v1/filings/recent?limit=50&window=26h")
            filings_times.append(time.perf_counter() - started)
            assert filings.status_code == 200

            started = time.perf_counter()
            dilution = client.get("/api/v1/dilution/ACME/current")
            dilution_times.append(time.perf_counter() - started)
            assert dilution.status_code == 200

        assert _p95(filings_times) <= 1.0
        assert _p95(dilution_times) <= 1.0
    finally:
        cache.close()
        schema.close()


def test_engine_facing_endpoint_errors_are_explicit_and_bounded(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    try:
        _seed_ticker_without_dilution_score(cache)
        app = create_app()
        app.dependency_overrides[get_cache] = lambda: cache
        app.dependency_overrides[create_app.__globals__["get_dilution_schema"]] = lambda: schema
        client = TestClient(app)

        started = time.perf_counter()
        missing = client.get("/api/v1/dilution/UNKNOWN/current")
        elapsed = time.perf_counter() - started
        assert missing.status_code == 404
        assert elapsed <= 2.0

        started = time.perf_counter()
        no_score = client.get("/api/v1/dilution/NOSCORE/current")
        elapsed = time.perf_counter() - started
        assert no_score.status_code == 404
        assert no_score.json()["detail"] == "No dilution score found"
        assert elapsed <= 2.0

        started = time.perf_counter()
        bad_window = client.get("/api/v1/filings/recent?limit=50&window=26x")
        elapsed = time.perf_counter() - started
        assert bad_window.status_code == 400
        assert elapsed <= 2.0
    finally:
        cache.close()
        schema.close()


def test_engine_facing_observability_is_low_cardinality(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    try:
        _seed_data(cache, schema)
        app = create_app()
        app.dependency_overrides[get_cache] = lambda: cache
        app.dependency_overrides[create_app.__globals__["get_dilution_schema"]] = lambda: schema
        client = TestClient(app)

        assert client.get("/api/v1/filings/recent?limit=50&window=26h").status_code == 200
        assert client.get("/api/v1/dilution/ACME/current").status_code == 200
        assert client.get("/api/v1/dilution/UNKNOWN/current").status_code == 404

        status = client.get("/api/v1/status").json()
        obs = status["engine_endpoint_observability"]
        assert obs["route_enum"] == ["dilution_current", "filings_recent"]
        assert obs["result_enum"] == ["bad_request", "db_busy", "error", "not_found", "success", "timeout"]
        assert obs["routes"]["filings_recent"]["counts"]["success"] >= 1
        assert obs["routes"]["dilution_current"]["counts"]["success"] >= 1
        assert obs["routes"]["dilution_current"]["counts"]["not_found"] >= 1
        assert "ACME" not in str(obs)
        assert "UNKNOWN" not in str(obs)
        assert "ticker" not in str(obs).lower()
    finally:
        cache.close()
        schema.close()


def test_engine_facing_db_busy_is_classified_and_observed(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    try:
        app = create_app()
        app.dependency_overrides[get_cache] = lambda: cache
        app.dependency_overrides[create_app.__globals__["get_dilution_schema"]] = lambda: schema
        client = TestClient(app)

        def _raise_busy(_: str) -> str | None:
            raise sqlite3.OperationalError("database is locked")

        cache.get_latest_cik_by_ticker = _raise_busy

        response = client.get("/api/v1/dilution/ACME/current")
        assert response.status_code == 503
        assert response.json()["detail"] == "Database busy"

        status = client.get("/api/v1/status").json()
        obs = status["engine_endpoint_observability"]
        assert obs["routes"]["dilution_current"]["counts"]["db_busy"] >= 1
    finally:
        cache.close()
        schema.close()
