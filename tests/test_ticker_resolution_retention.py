"""Acceptance tests: CIK->ticker SEC resolution + dormant filing_events retention (Kata apzx wave 1)."""

import logging
import sqlite3
import time
from pathlib import Path

import pytest

from eqi.cache import CacheStore
from eqi.config import Settings
from eqi.retention import RetentionPolicy


def _event(accession: str, *, cik: str = "0000123456", ticker: str | None = None) -> dict:
    return {
        "accession": accession,
        "cik": cik,
        "ticker": ticker,
        "form_type": "8-K",
        "filed_date": "2026-01-29",
        "updated_at": "2026-01-29T12:00:00Z",
        "index_url": "https://example.com/acme-8k",
        "company_name": "ACME CORP",
        "title": "8-K Current Report",
    }


def _live_ticker(db_path: str, accession: str) -> str | None:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT ticker FROM filing_events WHERE accession = ? AND effective_until IS NULL",
            (accession,),
        ).fetchone()
        return None if row is None else row[0]
    finally:
        conn.close()


def test_ticker_resolution_known_cik_stores_resolved_ticker(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path, ticker_mapping={"0000123456": "ACME"})
    cache.insert_filing_event(_event("0000000000-26-000010"))

    cache.update_filing_event_extracted_facts("0000000000-26-000010", '{"facts": []}')

    assert _live_ticker(db_path, "0000000000-26-000010") == "ACME"
    cache.close()


def test_ticker_resolution_unknown_cik_stores_empty_string_not_null(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path, ticker_mapping={})
    cache.insert_filing_event(_event("0000000000-26-000011", cik="0000999999"))

    cache.update_filing_event_extracted_facts("0000000000-26-000011", '{"facts": []}')

    ticker = _live_ticker(db_path, "0000000000-26-000011")
    assert ticker == ""
    assert ticker is not None
    cache.close()


def test_ticker_resolution_unavailable_leaves_ticker_unchanged(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    cache.insert_filing_event(_event("0000000000-26-000012"))

    cache.update_filing_event_extracted_facts("0000000000-26-000012", '{"facts": []}')

    assert _live_ticker(db_path, "0000000000-26-000012") is None
    cache.close()


def test_ticker_resolution_daily_cache_reuses_fetched_mapping(tmp_path: Path) -> None:
    calls: list[int] = []

    def fetcher() -> dict[str, str]:
        calls.append(1)
        return {"0000123456": "ACME"}

    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path, ticker_map_fetcher=fetcher)
    cache.insert_filing_event(_event("0000000000-26-000013"))

    cache.update_filing_event_extracted_facts("0000000000-26-000013", '{"facts": []}')
    cache.update_filing_event_extracted_facts("0000000000-26-000013", '{"facts": ["x"]}')

    assert len(calls) == 1
    assert _live_ticker(db_path, "0000000000-26-000013") == "ACME"
    assert (tmp_path / "sec_company_tickers.json").exists()
    cache.close()


def _seed_superseded_rows(cache: CacheStore, db_path: str, *, superseded_at: int, live_at: int) -> None:
    cache.insert_filing_event_version(_event("0000000000-26-000020", ticker="OLD"))
    cache.insert_filing_event_version(_event("0000000000-26-000020", ticker="NEW"))
    cache.insert_filing_event_version(_event("0000000000-26-000021", ticker="LIVE"))
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE filing_events SET effective_until = ? WHERE ticker = 'OLD'",
            (superseded_at,),
        )
        conn.execute(
            "UPDATE filing_events SET effective_from = ? WHERE ticker = 'LIVE'",
            (live_at,),
        )
        conn.commit()
    finally:
        conn.close()


def test_filing_events_retention_dry_run_deletes_zero_rows(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    now = int(time.time())
    _seed_superseded_rows(cache, db_path, superseded_at=now - 200 * 86400, live_at=now)
    conn = sqlite3.connect(db_path)
    before = int(conn.execute("SELECT COUNT(*) FROM filing_events").fetchone()[0])
    conn.close()

    with caplog.at_level(logging.INFO, logger="eqi.retention"):
        result = RetentionPolicy.from_settings(Settings(**_settings_kwargs())).cleanup_filing_events(cache, Settings(**_settings_kwargs()))

    assert result["mode"] == "dry_run"
    assert result["deleted"] == 0
    assert result["would_delete"] >= 1
    assert result["oldest_eligible"] is not None

    conn = sqlite3.connect(db_path)
    after = int(conn.execute("SELECT COUNT(*) FROM filing_events").fetchone()[0])
    conn.close()
    assert after == before

    assert "would_delete" in caplog.text
    cache.close()


def test_filing_events_retention_active_mode_deletes_only_eligible(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    now = int(time.time())
    _seed_superseded_rows(cache, db_path, superseded_at=now - 200 * 86400, live_at=now)

    settings = Settings(**_settings_kwargs(filing_events_retention_enabled=True))
    result = RetentionPolicy.from_settings(settings).cleanup_filing_events(cache, settings)

    assert result["mode"] == "active"
    assert result["deleted"] >= 1

    conn = sqlite3.connect(db_path)
    remaining = conn.execute("SELECT COUNT(*) FROM filing_events WHERE effective_until IS NULL").fetchone()[0]
    eligible_left = conn.execute(
        "SELECT COUNT(*) FROM filing_events WHERE effective_until IS NOT NULL AND effective_until < ?",
        (now - 90 * 86400,),
    ).fetchone()[0]
    conn.close()
    assert remaining == 2
    assert eligible_left == 0
    cache.close()


def _settings_kwargs(**overrides: object) -> dict:
    kwargs: dict = {
        "sec_user_agent": "test",
        "cache_ttl_seconds": 60,
        "tickers_cache_ttl_seconds": 86400,
        "cache_db_path": "unused.sqlite",
        "sec_timeout_seconds": 5.0,
        "sec_rate_limit_rps": 1.0,
        "enable_filing_watcher": False,
        "edgar_poll_interval_seconds": 60.0,
        "edgar_atom_count": 10,
        "backfill_on_start": False,
        "backfill_days": 1,
        "backfill_max_events": 10,
        "backfill_batch_size": 10,
    }
    kwargs.update(overrides)
    return kwargs


def test_filing_events_retention_config_defaults_to_dry_run() -> None:
    settings = Settings(**_settings_kwargs())
    assert settings.filing_events_retention_enabled is False
    assert settings.filing_events_retention_days == 90


def test_filing_events_retention_config_parses_env(monkeypatch) -> None:
    monkeypatch.setenv("EQI_FILING_EVENTS_RETENTION_ENABLED", "true")
    monkeypatch.setenv("EQI_FILING_EVENTS_RETENTION_DAYS", "60")
    import eqi.config as config

    settings = config.load_settings()
    assert settings.filing_events_retention_enabled is True
    assert settings.filing_events_retention_days == 60


def test_ticker_resolution_config_flag_exists_and_defaults_off(monkeypatch) -> None:
    monkeypatch.delenv("EQI_TICKER_RESOLUTION_ENABLED", raising=False)
    import eqi.config as config

    settings = config.load_settings()
    assert settings.ticker_resolution_enabled is False

    monkeypatch.setenv("EQI_TICKER_RESOLUTION_ENABLED", "true")
    settings = config.load_settings()
    assert settings.ticker_resolution_enabled is True


def test_ticker_resolution_hash_uses_resolved_ticker(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path, ticker_mapping={"0000123456": "ACME"})
    cache.insert_filing_event(_event("0000000000-26-000030", ticker=None))

    cache.update_filing_event_extracted_facts("0000000000-26-000030", '{"facts": []}')
    first = cache.get_latest_filing_event_by_accession("0000000000-26-000030")
    assert first is not None and first["ticker"] == "ACME"
    first_hash = first["content_hash"]
    assert first_hash

    cache.update_filing_event_extracted_facts("0000000000-26-000030", '{"facts": []}')
    second = cache.get_latest_filing_event_by_accession("0000000000-26-000030")
    assert second is not None
    assert second["id"] == first["id"]
    assert second["content_hash"] == first_hash
    cache.close()
