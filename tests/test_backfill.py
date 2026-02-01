from pathlib import Path

from eqi.cache import CacheStore
from eqi.config import Settings
from eqi.filings_watcher import FilingsWatcher
from eqi.rate_limiter import TokenBucketRateLimiter


class FakeSecClient:
    def __init__(self, master_idx_text: str):
        self._master_idx_text = master_idx_text

    def fetch_text(self, url: str, *, accept: str) -> str:  # noqa: ARG002
        return self._master_idx_text

    def get_company_tickers(self):
        return [
            {"cik": "0001000275", "ticker": "RY", "name": "ROYAL BANK OF CANADA"},
            {"cik": "0001234567", "ticker": "ACME", "name": "ACME CORP"},
        ]


def test_backfill_inserts_only_dilution_relevant_forms(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    assert cache.count_filing_events() == 0

    master_idx = (
        (Path(__file__).parent / "fixtures" / "master_idx_sample.txt")
        .read_text()
        .strip()
    )
    sec = FakeSecClient(master_idx_text=master_idx)

    settings = Settings(
        sec_user_agent="test",
        cache_ttl_seconds=60,
        tickers_cache_ttl_seconds=60,
        cache_db_path=db_path,
        sec_timeout_seconds=5.0,
        sec_rate_limit_rps=10.0,
        enable_filing_watcher=False,
        edgar_poll_interval_seconds=1.0,
        edgar_atom_count=10,
        backfill_on_start=True,
        backfill_days=1,
        backfill_max_events=100,
    )

    watcher = FilingsWatcher(settings=settings, rate_limiter=TokenBucketRateLimiter(1000))
    inserted = watcher.backfill_if_empty(sec=sec, cache=cache)
    assert inserted == 2  # 424B2 + S-1; excludes Form 4.

    events = cache.list_filing_events(since_epoch=0, limit=10)
    assert {e["form_type"] for e in events} == {"424B2", "S-1"}

    # Subsequent runs should no-op when store is not empty.
    inserted2 = watcher.backfill_if_empty(sec=sec, cache=cache)
    assert inserted2 == 0

    cache.close()

