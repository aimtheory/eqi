from __future__ import annotations

from dataclasses import dataclass, field
import math
import os
from pathlib import Path


DEFAULT_USER_AGENT = "EQI/0.1 (contact: customer.service@aimtheory.com)"


def is_bearer_token_safe(value: str) -> bool:
    """Whether a value can serve as a bearer token: non-empty printable ASCII, no spaces."""
    return bool(value) and value.isascii() and value.isprintable() and " " not in value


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
    backfill_batch_size: int = 100
    backfill_rate_limit_rps: float = 5.0
    backfill_start_date: str = "2021-01-01"
    backfill_end_date: str | None = None
    backfill_max_months_per_run: int = 1
    backfill_repair_lease_ttl_seconds: int = 6 * 60 * 60
    enable_shares_enrichment: bool = False
    shares_enrichment_batch_ciks: int = 5
    shares_enrichment_interval_seconds: float = 60.0
    enable_filing_doc_cache: bool = False
    filing_doc_cache_dir: str = ".eqi-data/filings"
    filing_doc_worker_interval_seconds: float = 1.0
    filing_doc_rate_limit_rps: float = 1.0
    filing_doc_max_attempts: int = 3
    filing_doc_initial_backfill_events: int = 0
    filing_doc_fetching_stale_seconds: int = 15 * 60
    retention_hot_days: int = 30
    retention_warm_days: int = 365
    retention_grace_days: int = 30
    compression_enabled: bool = True
    storage_budget_gb: float | None = None
    auth_enabled: bool = False
    auth_allow_signup: bool = False
    auth_secret: str = ""
    auth_cookie_name: str = "eqi_session"
    auth_session_ttl_seconds: int = 60 * 60 * 24 * 7
    auth_default_ui_access: bool = True
    auth_default_api_access: bool = False
    api_auth_enabled: bool = False
    api_key_header: str = "X-EQI-API-Key"
    enable_extraction: bool = False
    extraction_confidence_threshold: float = 0.7
    price_feed_provider: str = "none"
    polygon_api_key: str = ""
    polygon_base_url: str = "https://api.polygon.io"
    price_feed_timeout_seconds: float = 10.0
    reconciliation_daily_lag_days: int = 1
    reconciliation_rolling_days: int = 30
    enable_trading_suspensions_watcher: bool = False
    trading_suspensions_poll_interval_seconds: float = 300.0
    trading_suspensions_window_days: int = 14
    trading_suspensions_rss_url: str = "https://www.sec.gov/enforcement-litigation/trading-suspensions/rss"
    ticker_resolution_enabled: bool = False
    filing_events_retention_enabled: bool = False
    filing_events_retention_days: int = 90
    extraction_llm_enabled: bool = False
    extraction_llm_api_key: str = field(repr=False, default="")
    extraction_llm_base_url: str = "https://api.deepinfra.com/v1/openai"
    extraction_llm_model: str = "meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo"
    extraction_llm_verify_model: str = "deepseek-ai/DeepSeek-V3.2"
    extraction_llm_timeout_seconds: float = 30.0
    extraction_llm_max_attempts: int = 3
    extraction_llm_max_input_chars: int = 12_000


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
    backfill_batch_size = int(os.getenv("EQI_BACKFILL_BATCH_SIZE", "100"))
    backfill_rate_limit_rps = float(os.getenv("EQI_BACKFILL_RATE_LIMIT_RPS", "5"))
    backfill_start_date = os.getenv("EQI_BACKFILL_START_DATE", "2021-01-01")
    backfill_end_date = os.getenv("EQI_BACKFILL_END_DATE", "") or None
    backfill_max_months_per_run = int(os.getenv("EQI_BACKFILL_MAX_MONTHS_PER_RUN", "1"))
    backfill_repair_lease_ttl_seconds = int(os.getenv("EQI_BACKFILL_REPAIR_LEASE_TTL_SECONDS", str(6 * 60 * 60)))
    enable_shares_enrichment = os.getenv("EQI_ENABLE_SHARES_ENRICHMENT", "false").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    shares_enrichment_batch_ciks = int(os.getenv("EQI_SHARES_ENRICH_BATCH_CIKS", "5"))
    shares_enrichment_interval_seconds = float(os.getenv("EQI_SHARES_ENRICH_INTERVAL_SECONDS", "60"))
    enable_filing_doc_cache = os.getenv("EQI_ENABLE_FILING_DOC_CACHE", "false").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    filing_doc_cache_dir = os.getenv("EQI_FILING_DOC_CACHE_DIR", ".eqi-data/filings")
    filing_doc_worker_interval_seconds = float(os.getenv("EQI_FILING_DOC_WORKER_INTERVAL_SECONDS", "1"))
    filing_doc_rate_limit_rps = float(os.getenv("EQI_FILING_DOC_RATE_LIMIT_RPS", "1"))
    filing_doc_max_attempts = int(os.getenv("EQI_FILING_DOC_MAX_ATTEMPTS", "3"))
    filing_doc_initial_backfill_events = int(os.getenv("EQI_FILING_DOC_INITIAL_BACKFILL_EVENTS", "0"))
    filing_doc_fetching_stale_seconds = int(os.getenv("EQI_FILING_DOC_FETCHING_STALE_SECONDS", str(15 * 60)))
    retention_hot_days = int(os.getenv("EQI_RETENTION_HOT_DAYS", "30"))
    retention_warm_days = int(os.getenv("EQI_RETENTION_WARM_DAYS", "365"))
    retention_grace_days = int(os.getenv("EQI_RETENTION_GRACE_DAYS", "30"))
    compression_enabled = os.getenv("EQI_COMPRESSION_ENABLED", "true").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    storage_budget_gb_raw = os.getenv("EQI_STORAGE_BUDGET_GB", "").strip()
    storage_budget_gb = float(storage_budget_gb_raw) if storage_budget_gb_raw else None
    auth_enabled = os.getenv("EQI_AUTH_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
    auth_allow_signup = os.getenv("EQI_AUTH_ALLOW_SIGNUP", "false").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    auth_secret = os.getenv("EQI_AUTH_SECRET", "")
    auth_cookie_name = os.getenv("EQI_AUTH_COOKIE_NAME", "eqi_session")
    auth_session_ttl_seconds = int(os.getenv("EQI_AUTH_SESSION_TTL_SECONDS", str(60 * 60 * 24 * 7)))
    auth_default_ui_access = os.getenv("EQI_AUTH_DEFAULT_UI_ACCESS", "true").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    auth_default_api_access = os.getenv("EQI_AUTH_DEFAULT_API_ACCESS", "false").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    api_auth_enabled = os.getenv("EQI_API_AUTH_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
    api_key_header = os.getenv("EQI_API_KEY_HEADER", "X-EQI-API-Key")
    enable_extraction = os.getenv("EQI_ENABLE_EXTRACTION", "false").strip().lower() in ("1", "true", "yes", "on")
    extraction_confidence_threshold = float(os.getenv("EQI_EXTRACTION_CONFIDENCE_THRESHOLD", "0.7"))
    price_feed_provider = os.getenv("EQI_PRICE_FEED_PROVIDER", "none").strip().lower() or "none"
    polygon_api_key = os.getenv("EQI_POLYGON_API_KEY", "")
    polygon_base_url = os.getenv("EQI_POLYGON_BASE_URL", "https://api.polygon.io")
    price_feed_timeout_seconds = float(os.getenv("EQI_PRICE_FEED_TIMEOUT_SECONDS", "10"))
    reconciliation_daily_lag_days = int(os.getenv("EQI_RECONCILIATION_DAILY_LAG_DAYS", "1"))
    reconciliation_rolling_days = int(os.getenv("EQI_RECONCILIATION_ROLLING_DAYS", "30"))
    enable_trading_suspensions_watcher = os.getenv(
        "EQI_ENABLE_TRADING_SUSPENSIONS_WATCHER",
        "false",
    ).strip().lower() in ("1", "true", "yes", "on")
    trading_suspensions_poll_interval_seconds = float(
        os.getenv("EQI_TRADING_SUSPENSIONS_POLL_INTERVAL_SECONDS", "300")
    )
    trading_suspensions_window_days = int(os.getenv("EQI_TRADING_SUSPENSIONS_WINDOW_DAYS", "14"))
    trading_suspensions_rss_url = os.getenv(
        "EQI_TRADING_SUSPENSIONS_RSS_URL",
        "https://www.sec.gov/enforcement-litigation/trading-suspensions/rss",
    )
    extraction_llm_enabled = os.getenv("EQI_EXTRACTION_LLM_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
    extraction_llm_api_key = os.getenv("EQI_EXTRACTION_LLM_API_KEY", "").strip()
    extraction_llm_base_url = os.getenv("EQI_EXTRACTION_LLM_BASE_URL", "https://api.deepinfra.com/v1/openai").strip().rstrip("/")
    extraction_llm_model = os.getenv("EQI_EXTRACTION_LLM_MODEL", "meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo").strip()
    extraction_llm_verify_model = os.getenv("EQI_EXTRACTION_LLM_VERIFY_MODEL", "deepseek-ai/DeepSeek-V3.2").strip()
    extraction_llm_timeout_seconds = float(os.getenv("EQI_EXTRACTION_LLM_TIMEOUT_SECONDS", "30"))
    extraction_llm_max_attempts = int(os.getenv("EQI_EXTRACTION_LLM_MAX_ATTEMPTS", "3"))
    extraction_llm_max_input_chars = int(os.getenv("EQI_EXTRACTION_LLM_MAX_INPUT_CHARS", "12000"))

    if (auth_enabled or api_auth_enabled) and not auth_secret:
        raise ValueError("EQI_AUTH_SECRET is required when EQI_AUTH_ENABLED or EQI_API_AUTH_ENABLED is true")
    if price_feed_provider == "polygon" and not polygon_api_key:
        raise ValueError("EQI_POLYGON_API_KEY is required when EQI_PRICE_FEED_PROVIDER=polygon")
    if extraction_llm_enabled:
        if not enable_extraction:
            raise ValueError("EQI_ENABLE_EXTRACTION must be true when EQI_EXTRACTION_LLM_ENABLED is true")
        if not extraction_llm_api_key:
            raise ValueError("EQI_EXTRACTION_LLM_API_KEY is required when EQI_EXTRACTION_LLM_ENABLED is true")
        if not is_bearer_token_safe(extraction_llm_api_key):
            raise ValueError("EQI_EXTRACTION_LLM_API_KEY must be printable ASCII without spaces when EQI_EXTRACTION_LLM_ENABLED is true")
        if not extraction_llm_model:
            raise ValueError("EQI_EXTRACTION_LLM_MODEL is required when EQI_EXTRACTION_LLM_ENABLED is true")
        if not math.isfinite(extraction_llm_timeout_seconds) or extraction_llm_timeout_seconds <= 0:
            raise ValueError("EQI_EXTRACTION_LLM_TIMEOUT_SECONDS must be a finite number greater than 0 when EQI_EXTRACTION_LLM_ENABLED is true")
        if extraction_llm_max_attempts < 1:
            raise ValueError("EQI_EXTRACTION_LLM_MAX_ATTEMPTS must be at least 1 when EQI_EXTRACTION_LLM_ENABLED is true")
        if extraction_llm_max_input_chars <= 0:
            raise ValueError("EQI_EXTRACTION_LLM_MAX_INPUT_CHARS must be greater than 0 when EQI_EXTRACTION_LLM_ENABLED is true")

    cache_dir = Path(cache_db_path).parent
    cache_dir.mkdir(parents=True, exist_ok=True)
    Path(filing_doc_cache_dir).mkdir(parents=True, exist_ok=True)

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
        backfill_batch_size=backfill_batch_size,
        backfill_rate_limit_rps=backfill_rate_limit_rps,
        backfill_start_date=backfill_start_date,
        backfill_end_date=backfill_end_date,
        backfill_max_months_per_run=backfill_max_months_per_run,
        backfill_repair_lease_ttl_seconds=backfill_repair_lease_ttl_seconds,
        enable_shares_enrichment=enable_shares_enrichment,
        shares_enrichment_batch_ciks=shares_enrichment_batch_ciks,
        shares_enrichment_interval_seconds=shares_enrichment_interval_seconds,
        enable_filing_doc_cache=enable_filing_doc_cache,
        filing_doc_cache_dir=filing_doc_cache_dir,
        filing_doc_worker_interval_seconds=filing_doc_worker_interval_seconds,
        filing_doc_rate_limit_rps=filing_doc_rate_limit_rps,
        filing_doc_max_attempts=filing_doc_max_attempts,
        filing_doc_initial_backfill_events=filing_doc_initial_backfill_events,
        filing_doc_fetching_stale_seconds=filing_doc_fetching_stale_seconds,
        retention_hot_days=retention_hot_days,
        retention_warm_days=retention_warm_days,
        retention_grace_days=retention_grace_days,
        compression_enabled=compression_enabled,
        storage_budget_gb=storage_budget_gb,
        auth_enabled=auth_enabled,
        auth_allow_signup=auth_allow_signup,
        auth_secret=auth_secret,
        auth_cookie_name=auth_cookie_name,
        auth_session_ttl_seconds=auth_session_ttl_seconds,
        auth_default_ui_access=auth_default_ui_access,
        auth_default_api_access=auth_default_api_access,
        api_auth_enabled=api_auth_enabled,
        api_key_header=api_key_header,
        enable_extraction=enable_extraction,
        extraction_confidence_threshold=extraction_confidence_threshold,
        price_feed_provider=price_feed_provider,
        polygon_api_key=polygon_api_key,
        polygon_base_url=polygon_base_url,
        price_feed_timeout_seconds=price_feed_timeout_seconds,
        reconciliation_daily_lag_days=reconciliation_daily_lag_days,
        reconciliation_rolling_days=reconciliation_rolling_days,
        enable_trading_suspensions_watcher=enable_trading_suspensions_watcher,
        trading_suspensions_poll_interval_seconds=trading_suspensions_poll_interval_seconds,
        trading_suspensions_window_days=trading_suspensions_window_days,
        trading_suspensions_rss_url=trading_suspensions_rss_url,
        ticker_resolution_enabled=os.getenv("EQI_TICKER_RESOLUTION_ENABLED", "false").strip().lower()
        in ("1", "true", "yes", "on"),
        filing_events_retention_enabled=os.getenv("EQI_FILING_EVENTS_RETENTION_ENABLED", "false").strip().lower()
        in ("1", "true", "yes", "on"),
        filing_events_retention_days=int(os.getenv("EQI_FILING_EVENTS_RETENTION_DAYS", "90")),
        extraction_llm_enabled=extraction_llm_enabled,
        extraction_llm_api_key=extraction_llm_api_key,
        extraction_llm_base_url=extraction_llm_base_url,
        extraction_llm_model=extraction_llm_model,
        extraction_llm_verify_model=extraction_llm_verify_model,
        extraction_llm_timeout_seconds=extraction_llm_timeout_seconds,
        extraction_llm_max_attempts=extraction_llm_max_attempts,
        extraction_llm_max_input_chars=extraction_llm_max_input_chars,
    )
