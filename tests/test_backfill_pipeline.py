from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from eqi.backfill_pipeline import BackfillPipeline, HistoricalRepairAlreadyRunning
from eqi.cache import CacheStore
from eqi.config import Settings
from eqi.daily_index import master_idx_url
from eqi.dilution_schema import DilutionSchema
from eqi.main import create_app, get_backfill_pipeline, get_cache, get_settings


class FakeSecClient:
    def __init__(self, responses: dict[str, Any], errors: set[str] | None = None) -> None:
        self.responses = responses
        self.errors = errors or set()
        self.fetches: list[tuple[str, str]] = []

    def fetch_text(self, url: str, *, accept: str) -> str:
        self.fetches.append((url, accept))
        if url in self.errors:
            raise httpx.HTTPError("boom")
        value = self.responses.get(url)
        if value is None:
            raise httpx.HTTPError(f"missing fixture for {url}")
        return value


class FakeLimiter:
    def __init__(self) -> None:
        self.calls = 0

    def acquire(self, tokens: float = 1.0) -> None:  # noqa: ARG002
        self.calls += 1


class FakeBackfillSecClient:
    def __init__(self, responses: dict[str, Any], errors: set[str] | None = None) -> None:
        self.responses = responses
        self.errors = errors or set()
        self.fetches: list[tuple[str, str]] = []

    def fetch_text(self, url: str, *, accept: str) -> str:
        self.fetches.append((url, accept))
        if url in self.errors:
            raise httpx.HTTPError("boom")
        value = self.responses.get(url)
        if value is None:
            raise httpx.HTTPError(f"missing fixture for {url}")
        return value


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
    )


def test_resumability_checkpoint_is_saved_and_loaded(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    schema = DilutionSchema(str(tmp_path / "eqi.sqlite"))
    settings = _settings(str(tmp_path / "eqi.sqlite"), str(tmp_path / "filings"))
    pipeline = BackfillPipeline(cache=cache, schema=schema, settings=settings)

    day_url = master_idx_url(date(2021, 1, 30))
    pipeline._sec = FakeBackfillSecClient({day_url: "CIK|Company Name|Form Type|Date Filed|File Name\n----\n"})  # type: ignore[assignment]
    pipeline._rate_limiter = FakeLimiter()  # type: ignore[attr-defined]

    result = pipeline.backfill_range("2021-01-30", "2021-01-30")
    assert result.months_processed == 1
    assert cache.get_state("backfill_pipeline.last_year") == 2021
    assert cache.get_state("backfill_pipeline.last_month") == 1
    assert pipeline._load_checkpoint()[:2] == (2021, 1)  # type: ignore[attr-defined]

    cache.close()
    schema.close()


def test_filtering_processes_only_relevant_forms(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    filings_dir = str(tmp_path / "filings")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    settings = _settings(db_path, filings_dir)
    pipeline = BackfillPipeline(cache=cache, schema=schema, settings=settings)

    day_url = master_idx_url(date(2021, 1, 30))
    accn_s1 = "0000000000-21-000001"
    accn_s3 = "0000000000-21-000002"
    accn_4 = "0000000000-21-000003"
    submission_url_s1 = f"https://www.sec.gov/Archives/edgar/data/1234567/{accn_s1.replace('-', '')}/{accn_s1}.txt"
    submission_url_s3 = f"https://www.sec.gov/Archives/edgar/data/1234567/{accn_s3.replace('-', '')}/{accn_s3}.txt"
    master = (
        "CIK|Company Name|Form Type|Date Filed|File Name\n"
        "----\n"
        f"1234567|ACME|S-1|20210130|edgar/data/1234567/{accn_s1}.txt\n"
        f"1234567|ACME|S-3|20210130|edgar/data/1234567/{accn_s3}.txt\n"
        f"1234567|ACME|4|20210130|edgar/data/1234567/{accn_4}.txt\n"
    )
    pipeline._sec = FakeBackfillSecClient(
        {
            day_url: master,
            submission_url_s1: "<DOCUMENT><TYPE>S-1\n<FILENAME>x.txt\n<TEXT>hello</TEXT></DOCUMENT>",
            submission_url_s3: "<DOCUMENT><TYPE>S-3\n<FILENAME>x.txt\n<TEXT>world</TEXT></DOCUMENT>",
        }
    )
    pipeline._rate_limiter = FakeLimiter()

    result = pipeline.backfill_range("2021-01-30", "2021-01-30")
    assert result.filings_relevant == 2
    assert cache.get_filing_event_by_accession(accn_4) is None
    assert cache.get_filing_event_by_accession(accn_s1) is not None
    assert cache.get_filing_event_by_accession(accn_s3) is not None

    cache.close()
    schema.close()


def test_deduplication_skips_existing_filings(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    filings_dir = str(tmp_path / "filings")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    settings = _settings(db_path, filings_dir)
    pipeline = BackfillPipeline(cache=cache, schema=schema, settings=settings)

    day_url = master_idx_url(date(2021, 1, 30))
    accn = "0000000000-21-000001"
    submission_url = f"https://www.sec.gov/Archives/edgar/data/1234567/{accn.replace('-', '')}/{accn}.txt"
    master = (
        "CIK|Company Name|Form Type|Date Filed|File Name\n----\n"
        f"1234567|ACME|S-1|20210130|edgar/data/1234567/{accn}.txt\n"
    )
    sec = FakeBackfillSecClient({day_url: master, submission_url: "<DOCUMENT><TYPE>S-1\n<TEXT>hello</TEXT></DOCUMENT>"})
    pipeline._sec = sec  # type: ignore[assignment]
    pipeline._rate_limiter = FakeLimiter()  # type: ignore[attr-defined]

    first = pipeline.backfill_range("2021-01-30", "2021-01-30")
    second = pipeline.backfill_range("2021-01-30", "2021-01-30")
    assert first.filings_inserted == 1
    assert second.filings_inserted == 0
    assert len([item for item in sec.fetches if item[0] == submission_url]) == 1

    cache.close()
    schema.close()


def test_error_handling_continues_on_failure(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    filings_dir = str(tmp_path / "filings")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    settings = _settings(db_path, filings_dir)
    pipeline = BackfillPipeline(cache=cache, schema=schema, settings=settings)

    day_url = master_idx_url(date(2021, 1, 30))
    bad_accn = "0000000000-21-000001"
    good_accn = "0000000000-21-000002"
    bad_url = f"https://www.sec.gov/Archives/edgar/data/1234567/{bad_accn.replace('-', '')}/{bad_accn}.txt"
    good_url = f"https://www.sec.gov/Archives/edgar/data/1234567/{good_accn.replace('-', '')}/{good_accn}.txt"
    master = (
        "CIK|Company Name|Form Type|Date Filed|File Name\n----\n"
        f"1234567|ACME|S-1|20210130|edgar/data/1234567/{bad_accn}.txt\n"
        f"1234567|ACME|S-3|20210130|edgar/data/1234567/{good_accn}.txt\n"
    )
    sec = FakeBackfillSecClient({day_url: master, good_url: "<DOCUMENT><TYPE>S-3\n<TEXT>good</TEXT></DOCUMENT>"}, errors={bad_url})
    pipeline._sec = sec  # type: ignore[assignment]
    pipeline._rate_limiter = FakeLimiter()  # type: ignore[attr-defined]

    result = pipeline.backfill_range("2021-01-30", "2021-01-30")
    assert result.documents_failed == 1
    assert cache.get_filing_event_by_accession(good_accn) is not None

    cache.close()
    schema.close()


def test_rate_limiting_calls_acquire_for_each_request(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    filings_dir = str(tmp_path / "filings")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    settings = _settings(db_path, filings_dir)
    pipeline = BackfillPipeline(cache=cache, schema=schema, settings=settings)

    day_url = master_idx_url(date(2021, 1, 30))
    accn = "0000000000-21-000001"
    submission_url = f"https://www.sec.gov/Archives/edgar/data/1234567/{accn.replace('-', '')}/{accn}.txt"
    master = (
        "CIK|Company Name|Form Type|Date Filed|File Name\n----\n"
        f"1234567|ACME|S-1|20210130|edgar/data/1234567/{accn}.txt\n"
    )
    sec = FakeBackfillSecClient({day_url: master, submission_url: "<DOCUMENT><TYPE>S-1\n<TEXT>hello</TEXT></DOCUMENT>"})
    limiter = FakeLimiter()
    pipeline._sec = sec  # type: ignore[assignment]
    pipeline._rate_limiter = limiter  # type: ignore[attr-defined]

    pipeline.backfill_range("2021-01-30", "2021-01-30")
    assert limiter.calls == 2

    cache.close()
    schema.close()


def test_backfill_range_honors_max_months_and_records_historical_repair_status(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    filings_dir = str(tmp_path / "filings")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    settings = _settings(db_path, filings_dir)
    pipeline = BackfillPipeline(cache=cache, schema=schema, settings=settings)

    jan_url = master_idx_url(date(2021, 1, 30))
    jan_31_url = master_idx_url(date(2021, 1, 31))
    jan_31_url = master_idx_url(date(2021, 1, 31))
    feb_url = master_idx_url(date(2021, 2, 1))
    pipeline._sec = FakeBackfillSecClient(
        {
            jan_url: "CIK|Company Name|Form Type|Date Filed|File Name\n----\n",
            jan_31_url: "CIK|Company Name|Form Type|Date Filed|File Name\n----\n",
            feb_url: "CIK|Company Name|Form Type|Date Filed|File Name\n----\n",
        }
    )
    pipeline._rate_limiter = FakeLimiter()

    result = pipeline.backfill_range("2021-01-30", "2021-02-01", max_months=1)

    assert result.months_processed == 1
    assert result.max_months_per_run == 1
    assert result.stopped_after_max_months is True
    assert result.remaining_months_estimate == 1
    assert cache.get_state("historical_repair.in_progress") is False
    assert cache.get_state("historical_repair.current_month") == "2021-01-01"
    last_result = cache.get_state("historical_repair.last_result")
    assert isinstance(last_result, dict)
    assert last_result["stopped_after_max_months"] is True
    assert cache.get_state("backfill_pipeline.last_year") == 2021
    assert cache.get_state("backfill_pipeline.last_month") == 1

    cache.close()
    schema.close()


def test_backfill_range_ignores_checkpoint_without_resume(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    filings_dir = str(tmp_path / "filings")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    settings = _settings(db_path, filings_dir)
    pipeline = BackfillPipeline(cache=cache, schema=schema, settings=settings)

    jan_url = master_idx_url(date(2021, 1, 30))
    jan_31_url = master_idx_url(date(2021, 1, 31))
    cache.set_state("backfill_pipeline.last_year", 2021)
    cache.set_state("backfill_pipeline.last_month", 1)
    pipeline._sec = FakeBackfillSecClient(
        {
            jan_url: "CIK|Company Name|Form Type|Date Filed|File Name\n----\n",
            jan_31_url: "CIK|Company Name|Form Type|Date Filed|File Name\n----\n",
        }
    )
    pipeline._rate_limiter = FakeLimiter()

    result = pipeline.backfill_range("2021-01-30", "2021-02-01", max_months=1)

    assert result.resumed_from_year is None
    assert result.resumed_from_month is None
    assert result.months_processed == 1
    assert cache.get_state("historical_repair.current_month") == "2021-01-01"

    cache.close()
    schema.close()


def test_historical_repair_rejects_overlapping_run_and_clears_stale_error(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    filings_dir = str(tmp_path / "filings")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    settings = _settings(db_path, filings_dir)
    pipeline = BackfillPipeline(cache=cache, schema=schema, settings=settings)

    day_url = master_idx_url(date(2021, 1, 30))
    cache.set_state("historical_repair.last_error", "old failure")
    cache.set_state("historical_repair.in_progress", True)
    pipeline._sec = FakeBackfillSecClient({day_url: "CIK|Company Name|Form Type|Date Filed|File Name\n----\n"})
    pipeline._rate_limiter = FakeLimiter()

    try:
        pipeline.backfill_range("2021-01-30", "2021-01-30", max_months=1)
    except HistoricalRepairAlreadyRunning:
        pass
    else:
        raise AssertionError("expected overlapping repair to be rejected")

    cache.set_state("historical_repair.in_progress", False)
    result = pipeline.backfill_range("2021-01-30", "2021-01-30", max_months=1)

    assert result.months_processed == 1
    assert cache.get_state("historical_repair.last_error") is None

    cache.close()
    schema.close()


def test_historical_repair_recovers_stale_lease(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    filings_dir = str(tmp_path / "filings")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    settings = _settings(db_path, filings_dir)
    settings = Settings(**{**settings.__dict__, "backfill_repair_lease_ttl_seconds": 1})
    pipeline = BackfillPipeline(cache=cache, schema=schema, settings=settings)

    day_url = master_idx_url(date(2021, 1, 30))
    cache.set_state("historical_repair.in_progress", True)
    cache.set_state("historical_repair.started_at", 1)
    cache.set_state("historical_repair.heartbeat_at", 1)
    pipeline._sec = FakeBackfillSecClient({day_url: "CIK|Company Name|Form Type|Date Filed|File Name\n----\n"})
    pipeline._rate_limiter = FakeLimiter()

    result = pipeline.backfill_range("2021-01-30", "2021-01-30", max_months=1)

    assert result.months_processed == 1
    assert cache.get_state("historical_repair.in_progress") is False
    heartbeat_at = cache.get_state("historical_repair.heartbeat_at")
    assert heartbeat_at is not None
    assert int(heartbeat_at) > 1
    assert cache.get_state("historical_repair.lease_ttl_seconds") == 1

    cache.close()
    schema.close()


def test_backfill_job_posts_bounded_repair_payload(monkeypatch: Any, capsys: Any) -> None:
    from eqi import backfill_job

    captured: list[dict[str, object]] = []

    class FakeResponse:
        def __enter__(self) -> "FakeResponse":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def read(self) -> bytes:
            return b'{"ok": true, "result": {"months_processed": 1}}'

    def fake_urlopen(req: object, timeout: int) -> FakeResponse:
        data = getattr(req, "data")
        captured.append(
            {
                "timeout": timeout,
                "url": getattr(req, "full_url"),
                "body": data.decode("utf-8") if data is not None else None,
            }
        )
        return FakeResponse()

    monkeypatch.setattr(backfill_job.request, "urlopen", fake_urlopen)
    exit_code = backfill_job.main(["--base-url", "http://eqi:8000", "--start-date", "2021-01-01", "--max-months", "1"])
    out = capsys.readouterr().out

    assert exit_code == 0
    assert captured[0]["timeout"] == 3600
    assert captured[0]["url"] == "http://eqi:8000/api/v1/status"
    assert captured[0]["body"] is None
    assert captured[1]["timeout"] == 3600
    assert captured[1]["url"] == "http://eqi:8000/api/v1/admin/backfill"
    assert captured[1]["body"] == '{"resume": true, "max_months": 1, "start_date": "2021-01-01"}'
    assert "months_processed" in out


def test_backfill_endpoint_rejects_overlapping_historical_repair(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    settings = _settings(db_path, str(tmp_path / "filings"))

    class BusyPipeline:
        def backfill_range(self, start_date: str, end_date: str, *, max_months: int | None = None, resume: bool = False) -> None:
            raise HistoricalRepairAlreadyRunning("historical repair is already running")

        def resume_backfill(self, *, max_months: int | None = None) -> None:
            raise HistoricalRepairAlreadyRunning("historical repair is already running")

    app = create_app()
    app.dependency_overrides[get_cache] = lambda: cache
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_backfill_pipeline] = lambda: BusyPipeline()
    client = TestClient(app)

    resp = client.post("/api/v1/admin/backfill", json={"start_date": "2021-01-30", "end_date": "2021-01-30"})

    assert resp.status_code == 409
    assert resp.json()["detail"] == "historical repair is already running"

    cache.close()
