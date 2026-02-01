from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path


DEFAULT_USER_AGENT = "EQI/0.1 (contact: customer.service@aimtheory.com)"


@dataclass(frozen=True)
class Settings:
    sec_user_agent: str
    cache_ttl_seconds: int
    tickers_cache_ttl_seconds: int
    cache_db_path: str
    sec_timeout_seconds: float
    sec_rate_limit_rps: float
    enable_filing_watcher: bool
    edgar_poll_interval_seconds: float
    edgar_atom_count: int
    backfill_on_start: bool
    backfill_days: int
    backfill_max_events: int
    enable_shares_enrichment: bool = False
    shares_enrichment_batch_ciks: int = 5
    shares_enrichment_interval_seconds: float = 60.0


def load_settings() -> Settings:
    sec_user_agent = os.getenv("EQI_SEC_USER_AGENT", DEFAULT_USER_AGENT)
    cache_ttl_seconds = int(os.getenv("EQI_CACHE_TTL_SECONDS", "21600"))
    tickers_cache_ttl_seconds = int(os.getenv("EQI_TICKERS_CACHE_TTL_SECONDS", "86400"))
    cache_db_path = os.getenv("EQI_CACHE_DB_PATH", ".eqi-data/eqi.sqlite")
    sec_timeout_seconds = float(os.getenv("EQI_SEC_TIMEOUT_SECONDS", "20"))
    sec_rate_limit_rps = float(os.getenv("EQI_SEC_RATE_LIMIT_RPS", "10"))
    enable_filing_watcher = os.getenv("EQI_ENABLE_FILING_WATCHER", "false").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    edgar_poll_interval_seconds = float(os.getenv("EQI_EDGAR_POLL_INTERVAL_SECONDS", "1"))
    edgar_atom_count = int(os.getenv("EQI_EDGAR_ATOM_COUNT", "100"))
    backfill_on_start = os.getenv("EQI_BACKFILL_ON_START", "false").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    backfill_days = int(os.getenv("EQI_BACKFILL_DAYS", "7"))
    backfill_max_events = int(os.getenv("EQI_BACKFILL_MAX_EVENTS", "2000"))
    enable_shares_enrichment = os.getenv("EQI_ENABLE_SHARES_ENRICHMENT", "false").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    shares_enrichment_batch_ciks = int(os.getenv("EQI_SHARES_ENRICH_BATCH_CIKS", "5"))
    shares_enrichment_interval_seconds = float(os.getenv("EQI_SHARES_ENRICH_INTERVAL_SECONDS", "60"))

    cache_dir = Path(cache_db_path).parent
    cache_dir.mkdir(parents=True, exist_ok=True)

    return Settings(
        sec_user_agent=sec_user_agent,
        cache_ttl_seconds=cache_ttl_seconds,
        tickers_cache_ttl_seconds=tickers_cache_ttl_seconds,
        cache_db_path=cache_db_path,
        sec_timeout_seconds=sec_timeout_seconds,
        sec_rate_limit_rps=sec_rate_limit_rps,
        enable_filing_watcher=enable_filing_watcher,
        edgar_poll_interval_seconds=edgar_poll_interval_seconds,
        edgar_atom_count=edgar_atom_count,
        backfill_on_start=backfill_on_start,
        backfill_days=backfill_days,
        backfill_max_events=backfill_max_events,
        enable_shares_enrichment=enable_shares_enrichment,
        shares_enrichment_batch_ciks=shares_enrichment_batch_ciks,
        shares_enrichment_interval_seconds=shares_enrichment_interval_seconds,
    )
