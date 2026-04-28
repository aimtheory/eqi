from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from eqi.backfill_pipeline import BackfillPipeline
from eqi.cache import CacheStore
from eqi.config import Settings
from eqi.daily_index import master_idx_url
from eqi.dilution_schema import DilutionSchema
from eqi.main import create_app, get_cache, get_reconciliation_service, get_settings
from eqi.reconciliation import ReconciliationService, previous_business_day, rolling_window


class FakeSecClient:
    def __init__(self, responses: dict[str, str]) -> None:
        self.responses = responses
        self.fetches: list[tuple[str, str]] = []

    def fetch_text(self, url: str, *, accept: str) -> str:
        self.fetches.append((url, accept))
        value = self.responses.get(url)
        if value is None:
            raise RuntimeError(f"missing fixture for {url}")
        return value


class RaisingSecClient:
    def fetch_text(self, url: str, *, accept: str) -> str:
        raise RuntimeError("synthetic reconciliation failure")


class FakeLimiter:
    def __init__(self) -> None:
        self.calls = 0

    def acquire(self, tokens: float = 1.0) -> None:
        self.calls += int(tokens)


def _settings(db_path: str, filings_dir: str) -> Settings:
    return Settings(
        sec_user_agent="test-agent",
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
        backfill_batch_size=100,
        backfill_rate_limit_rps=5.0,
        backfill_start_date="2021-01-01",
        backfill_end_date="2021-12-31",
        filing_doc_cache_dir=filings_dir,
        reconciliation_daily_lag_days=1,
        reconciliation_rolling_days=7,
    )


def _service(tmp_path: Path, responses: dict[str, str]) -> tuple[CacheStore, DilutionSchema, ReconciliationService, FakeSecClient]:
    db_path = str(tmp_path / "eqi.sqlite")
    settings = _settings(db_path, str(tmp_path / "filings"))
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    pipeline = BackfillPipeline(cache=cache, schema=schema, settings=settings)
    fake_sec = FakeSecClient(responses)
    pipeline._sec = fake_sec
    pipeline._rate_limiter = FakeLimiter()
    return cache, schema, ReconciliationService(cache=cache, pipeline=pipeline), fake_sec


def test_business_day_helpers_skip_weekends() -> None:
    assert previous_business_day(date(2026, 1, 5), lag_days=1) == date(2026, 1, 2)
    assert rolling_window(date(2026, 1, 5), days=3) == (date(2025, 12, 31), date(2026, 1, 2))


def test_reconciliation_repairs_missing_filings_and_is_idempotent(tmp_path: Path) -> None:
    accn = "0000000000-21-000001"
    day_url = master_idx_url(date(2021, 1, 30))
    submission_url = f"https://www.sec.gov/Archives/edgar/data/1234567/{accn.replace('-', '')}/{accn}.txt"
    master = (
        "CIK|Company Name|Form Type|Date Filed|File Name\n"
        "----\n"
        f"1234567|ACME|S-1|20210130|edgar/data/1234567/{accn}.txt\n"
        "1234567|ACME|4|20210130|edgar/data/1234567/0000000000-21-000002.txt\n"
    )
    cache, schema, service, fake_sec = _service(
        tmp_path,
        {day_url: master, submission_url: "<DOCUMENT><TYPE>S-1\n<FILENAME>x.txt\n<TEXT>hello</TEXT></DOCUMENT>"},
    )

    first = service.reconcile_range(start_date="2021-01-30", end_date="2021-01-30", mode="range")
    second = service.reconcile_range(start_date="2021-01-30", end_date="2021-01-30", mode="range")

    assert first.filings_seen == 2
    assert first.filings_relevant == 1
    assert first.filings_existing == 0
    assert first.filings_inserted == 1
    assert second.filings_relevant == 1
    assert second.filings_existing == 1
    assert second.filings_inserted == 0
    assert cache.get_filing_event_by_accession(accn) is not None
    assert cache.get_state("reconciliation.range.filings_inserted") == 0
    assert cache.get_state("reconciliation.range.filings_existing") == 1
    last_result = cache.get_state("reconciliation.last_result")
    assert isinstance(last_result, dict)
    assert last_result["mode"] == "range"
    assert len([fetch for fetch in fake_sec.fetches if fetch[0] == submission_url]) == 1

    schema.close()
    cache.close()


def test_reconciliation_endpoint_records_status(tmp_path: Path) -> None:
    accn = "0000000000-21-000010"
    day_url = master_idx_url(date(2021, 1, 30))
    submission_url = f"https://www.sec.gov/Archives/edgar/data/1234567/{accn.replace('-', '')}/{accn}.txt"
    master = "CIK|Company Name|Form Type|Date Filed|File Name\n----\n" f"1234567|ACME|S-3|20210130|edgar/data/1234567/{accn}.txt\n"
    cache, schema, service, _ = _service(
        tmp_path,
        {day_url: master, submission_url: "<DOCUMENT><TYPE>S-3\n<FILENAME>x.txt\n<TEXT>hello</TEXT></DOCUMENT>"},
    )
    settings = _settings(str(tmp_path / "eqi.sqlite"), str(tmp_path / "filings"))
    app = create_app()
    app.dependency_overrides[get_cache] = lambda: cache
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_reconciliation_service] = lambda: service
    client = TestClient(app)

    resp = client.post("/api/v1/admin/reconcile", json={"mode": "range", "start_date": "2021-01-30", "end_date": "2021-01-30"})
    assert resp.status_code == 200
    assert resp.json()["result"]["filings_inserted"] == 1

    status = client.get("/api/v1/status").json()
    assert status["reconciliation"]["rolling_days"] == 7
    assert "424B*" in status["reconciliation"]["canonical_form_scope"]
    assert status["reconciliation"]["last_result"]["filings_inserted"] == 1

    schema.close()
    cache.close()


def test_reconciliation_repairs_existing_event_missing_extracted_facts(tmp_path: Path) -> None:
    accn = "0000000000-21-000020"
    day_url = master_idx_url(date(2021, 1, 30))
    master = "CIK|Company Name|Form Type|Date Filed|File Name\n----\n" f"1234567|ACME|S-1|20210130|edgar/data/1234567/{accn}.txt\n"
    cache, schema, service, _ = _service(tmp_path, {day_url: master})
    cache.insert_filing_event(
        {
            "accession": accn,
            "cik": "0001234567",
            "ticker": "ACME",
            "form_type": "S-1",
            "filed_date": "2021-01-30",
            "updated_at": "2021-01-30",
            "index_url": "https://example.com/s1",
            "company_name": "ACME",
            "title": None,
        }
    )
    doc_dir = tmp_path / "filings" / accn.replace("-", "")
    doc_dir.mkdir(parents=True)
    raw_path = doc_dir / "submission.txt"
    text_path = doc_dir / "primary.txt"
    raw_path.write_text("raw", encoding="utf-8")
    text_path.write_text("ACME may sell common stock and warrants.", encoding="utf-8")
    cache.upsert_filing_document_job(
        accession=accn,
        cik="0001234567",
        submission_url="https://example.com/submission.txt",
        storage_dir=str(doc_dir),
    )
    cache.mark_filing_document_ready(
        accn,
        raw_path=str(raw_path),
        text_path=str(text_path),
        primary_doc_type="S-1",
        primary_doc_filename="primary.txt",
        fetched_at=1_700_000_000,
        size_bytes=3,
        sha256="abc",
    )

    result = service.reconcile_range(start_date="2021-01-30", end_date="2021-01-30", mode="range")
    repaired = cache.get_filing_event_by_accession(accn)

    assert result.filings_existing == 1
    assert result.filings_inserted == 0
    assert result.documents_fetched == 0
    assert repaired is not None
    assert repaired.get("extracted_facts_json") is not None

    schema.close()
    cache.close()


def test_reconciliation_repairs_existing_event_missing_document(tmp_path: Path) -> None:
    accn = "0000000000-21-000030"
    day_url = master_idx_url(date(2021, 1, 30))
    submission_url = f"https://www.sec.gov/Archives/edgar/data/1234567/{accn.replace('-', '')}/{accn}.txt"
    master = "CIK|Company Name|Form Type|Date Filed|File Name\n----\n" f"1234567|ACME|S-3|20210130|edgar/data/1234567/{accn}.txt\n"
    raw = """
<DOCUMENT>
<TYPE>S-3
<FILENAME>primary.htm
<TEXT>
<html><body><p>ACME may sell common stock and warrants.</p></body></html>
</TEXT>
</DOCUMENT>
"""
    cache, schema, service, fake_sec = _service(tmp_path, {day_url: master, submission_url: raw})
    cache.insert_filing_event(
        {
            "accession": accn,
            "cik": "0001234567",
            "ticker": "ACME",
            "form_type": "S-3",
            "filed_date": "2021-01-30",
            "updated_at": "2021-01-30",
            "index_url": "https://example.com/s3",
            "company_name": "ACME",
            "title": None,
        }
    )

    result = service.reconcile_range(start_date="2021-01-30", end_date="2021-01-30", mode="range")
    repaired = cache.get_filing_event_by_accession(accn)
    doc = cache.get_filing_document(accn)

    assert result.filings_existing == 1
    assert result.filings_inserted == 0
    assert result.documents_fetched == 1
    assert doc is not None
    assert doc["status"] == "ready"
    assert repaired is not None
    assert repaired.get("extracted_facts_json") is not None
    assert len([fetch for fetch in fake_sec.fetches if fetch[0] == submission_url]) == 1

    schema.close()
    cache.close()


def test_reconciliation_failure_preserves_prior_success_timestamp(tmp_path: Path) -> None:
    day_url = master_idx_url(date(2021, 1, 30))
    cache, schema, service, _ = _service(tmp_path, {day_url: "CIK|Company Name|Form Type|Date Filed|File Name\n----\n"})
    cache.set_state("reconciliation.last_successful_repair_at", 1_700_000_000)
    service._pipeline._sec = RaisingSecClient()

    try:
        service.reconcile_range(start_date="2021-01-30", end_date="2021-01-30", mode="range")
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected synthetic reconciliation failure")

    last_result = cache.get_state("reconciliation.last_result")
    assert cache.get_state("reconciliation.in_progress") is False
    assert cache.get_state("reconciliation.last_successful_repair_at") == 1_700_000_000
    assert isinstance(last_result, dict)
    assert last_result["stop_the_line"] is True


def test_reconcile_job_posts_json(monkeypatch: Any, capsys: Any) -> None:
    from eqi import reconcile_job

    captured: dict[str, object] = {}

    class FakeResponse:
        def __enter__(self) -> "FakeResponse":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def read(self) -> bytes:
            return b'{"ok": true, "result": {"mode": "daily_and_rolling"}}'

    def fake_urlopen(req: object, timeout: int) -> FakeResponse:
        captured["timeout"] = timeout
        captured["url"] = getattr(req, "full_url")
        return FakeResponse()

    monkeypatch.setattr(reconcile_job.request, "urlopen", fake_urlopen)
    exit_code = reconcile_job.main(["--base-url", "http://eqi:8000", "--mode", "daily_and_rolling"])
    out = capsys.readouterr().out
    assert exit_code == 0
    assert captured["timeout"] == 3600
    assert captured["url"] == "http://eqi:8000/api/v1/admin/reconcile"
    assert "daily_and_rolling" in out
