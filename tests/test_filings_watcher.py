import json
from pathlib import Path

from eqi.cache import CacheStore
from eqi.config import Settings
from eqi.filings_watcher import FilingsWatcher
from eqi.rate_limiter import TokenBucketRateLimiter


FIXTURES = Path(__file__).parent / "fixtures"


class FakeSecClient:
    def __init__(self, atom_xml: str, companyfacts: dict):
        self._atom_xml = atom_xml
        self._companyfacts = companyfacts

    def fetch_text(self, url: str, *, accept: str) -> str:  # noqa: ARG002
        return self._atom_xml

    def get_company_tickers(self):
        return [{"cik": "0000123456", "ticker": "ACME", "name": "ACME CORP"}]

    def fetch_companyfacts(self, cik: str):  # noqa: ARG002
        return self._companyfacts


def test_filings_watcher_poll_once_inserts_relevant_events(tmp_path: Path):
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)

    atom_xml = (FIXTURES / "latest_filings_atom_sample.xml").read_text()
    companyfacts = json.loads((FIXTURES / "companyfacts_sample.json").read_text())
    sec = FakeSecClient(atom_xml=atom_xml, companyfacts=companyfacts)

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
        backfill_on_start=False,
        backfill_days=1,
        backfill_max_events=100,
    )

    watcher = FilingsWatcher(settings=settings, rate_limiter=TokenBucketRateLimiter(1000))
    inserted = watcher.poll_once(sec=sec, cache=cache)
    assert inserted == 2  # S-3 + 8-K; excludes Form 4

    events = cache.list_filing_events(since_epoch=0, limit=10)
    assert {e["form_type"] for e in events} == {"S-3", "8-K"}
    assert all(e["shares_authorized"] is not None for e in events if e["ticker"] == "ACME")
    history = cache.fact_history(generation="sec-companyfacts-v1")
    assert history.checkpoint().sequence == 5
