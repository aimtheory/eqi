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


def load_settings() -> Settings:
    sec_user_agent = os.getenv("EQI_SEC_USER_AGENT", DEFAULT_USER_AGENT)
    cache_ttl_seconds = int(os.getenv("EQI_CACHE_TTL_SECONDS", "21600"))
    tickers_cache_ttl_seconds = int(os.getenv("EQI_TICKERS_CACHE_TTL_SECONDS", "86400"))
    cache_db_path = os.getenv("EQI_CACHE_DB_PATH", ".eqi-data/eqi.sqlite")
    sec_timeout_seconds = float(os.getenv("EQI_SEC_TIMEOUT_SECONDS", "20"))

    cache_dir = Path(cache_db_path).parent
    cache_dir.mkdir(parents=True, exist_ok=True)

    return Settings(
        sec_user_agent=sec_user_agent,
        cache_ttl_seconds=cache_ttl_seconds,
        tickers_cache_ttl_seconds=tickers_cache_ttl_seconds,
        cache_db_path=cache_db_path,
        sec_timeout_seconds=sec_timeout_seconds,
    )
