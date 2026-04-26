from __future__ import annotations

import time
from pathlib import Path

from fastapi.testclient import TestClient

from eqi.cache import CacheStore
from eqi.config import Settings
from eqi.main import create_app, get_cache, get_dilution_schema, get_settings
from eqi.dilution_schema import DilutionSchema
from eqi.retention import audit_deletion, cleanup_old_documents, compress_documents


def _settings(
    db_path: str,
    filings_dir: str,
    *,
    auth_enabled: bool = False,
    api_auth_enabled: bool = False,
    retention_hot_days: int = 30,
    retention_warm_days: int = 365,
    retention_grace_days: int = 30,
    compression_enabled: bool = True,
    storage_budget_gb: float | None = None,
) -> Settings:
    return Settings(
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
        filing_doc_cache_dir=filings_dir,
        retention_hot_days=retention_hot_days,
        retention_warm_days=retention_warm_days,
        retention_grace_days=retention_grace_days,
        compression_enabled=compression_enabled,
        storage_budget_gb=storage_budget_gb,
        auth_enabled=auth_enabled,
        api_auth_enabled=api_auth_enabled,
        auth_allow_signup=False,
        auth_secret="test-secret",
        auth_cookie_name="eqi_session",
        auth_session_ttl_seconds=3600,
        auth_default_ui_access=True,
        auth_default_api_access=False,
        enable_shares_enrichment=False,
        shares_enrichment_batch_ciks=1,
        shares_enrichment_interval_seconds=60.0,
        filing_doc_worker_interval_seconds=1.0,
        filing_doc_rate_limit_rps=1.0,
        filing_doc_max_attempts=3,
        filing_doc_initial_backfill_events=0,
        api_key_header="X-EQI-API-Key",
        enable_extraction=False,
        extraction_confidence_threshold=0.7,
    )


def _seed_doc(cache: CacheStore, accession: str, cik: str, path: Path, *, fetched_at: int, status: str = "ready") -> None:
    path.mkdir(parents=True, exist_ok=True)
    raw = path / f"{accession}.txt"
    raw.write_text(("hello world " * 2000).strip(), encoding="utf-8")
    cache.upsert_filing_document_job(
        accession=accession,
        cik=cik,
        submission_url="https://example.com/doc.txt",
        storage_dir=str(path),
    )
    cache.mark_filing_document_ready(
        accession,
        raw_path=str(raw),
        text_path=None,
        primary_doc_type="S-1",
        primary_doc_filename="doc.txt",
        fetched_at=fetched_at,
        size_bytes=raw.stat().st_size,
        sha256="abc123",
    )
    if status != "ready":
        cache.update_filing_document_status(accession, status)


def _set_updated_at(cache: CacheStore, accession: str, updated_at: int) -> None:
    cache._conn.execute("UPDATE filing_documents SET updated_at = ? WHERE accession = ?", (updated_at, accession))
    cache._conn.commit()


def test_cleanup_removes_old_documents(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    filings_dir = tmp_path / "filings"
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    settings = _settings(db_path, str(filings_dir), retention_hot_days=30, retention_warm_days=365, retention_grace_days=30)
    accession = "0000000000-20-000001"
    _seed_doc(cache, accession, "0000123456", filings_dir / accession, fetched_at=1)
    cache.update_filing_document_status(accession, "pending_deletion")
    _set_updated_at(cache, accession, int(time.time()) - 70 * 86400)

    result = cleanup_old_documents(cache=cache, schema=schema, settings=settings)

    assert result["deleted"] == 1
    assert cache.get_filing_document(accession) is None

    cache.close()
    schema.close()


def test_grace_period_preserves_recently_deleted(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    filings_dir = tmp_path / "filings"
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    settings = _settings(db_path, str(filings_dir), retention_hot_days=30, retention_grace_days=30)
    accession = "0000000000-25-000001"
    _seed_doc(cache, accession, "0000123456", filings_dir / accession, fetched_at=int(time.time()) - 40 * 86400)
    cache.update_filing_document_status(accession, "pending_deletion")
    _set_updated_at(cache, accession, int(time.time()) - 5 * 86400)

    result = cleanup_old_documents(cache=cache, schema=schema, settings=settings)

    assert result["soft_deleted"] == 0
    assert cache.get_filing_document(accession) is not None

    cache.close()
    schema.close()


def test_compression_reduces_size(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    filings_dir = tmp_path / "filings"
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    settings = _settings(db_path, str(filings_dir), retention_hot_days=0, retention_warm_days=365, compression_enabled=True)
    accession = "0000000000-24-000001"
    _seed_doc(cache, accession, "0000123456", filings_dir / accession, fetched_at=int(time.time()) - 60 * 86400, status="ready")

    result = compress_documents(cache=cache, schema=schema, settings=settings)

    doc = cache.get_filing_document(accession)
    assert result["compressed"] >= 1
    assert doc is not None
    assert doc["raw_path"].endswith(".gz")

    cache.close()
    schema.close()


def test_audit_trail_logs_deletions(caplog) -> None:
    with caplog.at_level("INFO"):
        audit_deletion("0000000000-99-000001", "test reason")
    assert "test reason" in caplog.text


def test_storage_budget_enforcement(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    filings_dir = tmp_path / "filings"
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    settings = _settings(db_path, str(filings_dir), storage_budget_gb=0.00000001)
    accession = "0000000000-23-000001"
    _seed_doc(cache, accession, "0000123456", filings_dir / accession, fetched_at=1)
    cache.update_filing_document_status(accession, "pending_deletion")
    _set_updated_at(cache, accession, int(time.time()) - 40 * 86400)

    result = cleanup_old_documents(cache=cache, schema=schema, settings=settings)

    assert result["deleted"] >= 0
    doc = cache.get_filing_document(accession)
    assert doc is None or doc["status"] == "deleted"

    cache.close()
    schema.close()


def test_admin_endpoint_triggers_cleanup(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    filings_dir = tmp_path / "filings"
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    settings = _settings(db_path, str(filings_dir))
    accession = "0000000000-22-000001"
    _seed_doc(cache, accession, "0000123456", filings_dir / accession, fetched_at=1)
    cache.update_filing_document_status(accession, "pending_deletion")
    _set_updated_at(cache, accession, int(time.time()) - 40 * 86400)
    app = create_app()
    app.dependency_overrides[get_cache] = lambda: cache
    app.dependency_overrides[get_dilution_schema] = lambda: schema
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)

    resp = client.post("/api/v1/admin/retention/cleanup")
    assert resp.status_code == 200
    assert resp.json()["ok"] is True

    cache.close()
    schema.close()
