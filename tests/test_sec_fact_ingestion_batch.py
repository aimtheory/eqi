import json
from decimal import Decimal
from pathlib import Path

import pytest

from eqi.cache import CacheStore
from eqi.config import Settings
from eqi.filings_watcher import FilingsWatcher
from eqi.rate_limiter import TokenBucketRateLimiter
from eqi.sec_fact_ingestion import RawJson

CIK = "0000123456"


def _entry(value: Decimal, *, filed: RawJson = "2026-01-31") -> dict[str, RawJson]:
    return {
        "val": value,
        "start": "2025-01-01",
        "end": "2025-12-31",
        "filed": filed,
        "accn": "0000123456-26-000001",
    }


@pytest.mark.parametrize(
    "malformed",
    [
        {"cik": 999999, "facts": {}},
        json.JSONDecodeError("invalid JSON", "", 0),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid byte"),
        {"cik": "²", "facts": {}},
        {"cik": CIK, "facts": {"us-gaap": {"": {"units": {"USD": []}}}}},
        {
            "cik": CIK,
            "facts": {"us-gaap": {"": {"units": {"USD": [_entry(Decimal(10))]}}}},
        },
        {
            "cik": CIK,
            "facts": {
                "us-gaap": {
                    "Assets": {
                        "units": {"USD": [_entry(Decimal(10), filed=2026)]},
                    },
                },
            },
        },
    ],
    ids=[
        "wrong-cik", "invalid-json", "invalid-bytes", "unicode-cik",
        "empty-coordinate", "populated-invalid-coordinate", "numeric-filed-date",
    ],
)
def test_malformed_issuer_does_not_abort_remaining_enrichment_batch(
    tmp_path: Path,
    malformed: dict[str, RawJson] | json.JSONDecodeError | UnicodeDecodeError,
) -> None:
    database = tmp_path / "eqi.sqlite"
    cache = CacheStore(str(database))
    other_cik = "0000654321"
    for cik, accession in [(CIK, "0000123456-26-000001"), (other_cik, "0000654321-26-000001")]:
        cache.insert_filing_event({
            "accession": accession,
            "cik": cik,
            "ticker": f"T{cik[-2:]}",
            "form_type": "S-1",
            "filed_date": "2026-01-30",
            "updated_at": "2026-01-30",
            "index_url": f"https://example.com/{accession}",
            "company_name": cik,
            "title": "S-1",
        })
    good_payload = {
        "cik": other_cik,
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {"shares": [_entry(Decimal(100))]},
                },
            },
        },
    }

    class FakeSecClient:
        def fetch_companyfacts(self, cik: str) -> RawJson:
            if cik != CIK:
                return good_payload
            if isinstance(malformed, (json.JSONDecodeError, UnicodeDecodeError)):
                raise malformed
            return malformed

    watcher = FilingsWatcher(
        settings=Settings(
            sec_user_agent="test",
            cache_ttl_seconds=60,
            tickers_cache_ttl_seconds=60,
            cache_db_path=str(database),
            sec_timeout_seconds=5.0,
            sec_rate_limit_rps=10.0,
            enable_filing_watcher=False,
            edgar_poll_interval_seconds=1.0,
            edgar_atom_count=10,
            backfill_on_start=False,
            backfill_days=1,
            backfill_max_events=100,
            enable_shares_enrichment=True,
            shares_enrichment_batch_ciks=10,
            shares_enrichment_interval_seconds=1.0,
        ),
        rate_limiter=TokenBucketRateLimiter(1000),
    )
    history = cache.fact_history(generation="sec-companyfacts-v1")
    origin = history.checkpoint()

    updated = watcher.enrich_missing_shares(sec=FakeSecClient(), cache=cache)

    events = history.changes_after(origin)
    assert updated == 1
    assert [event.scope for event in events] == [f"companyfacts:{other_cik}"]
    good_event = next(
        event for event in cache.list_filing_events(since_epoch=0, limit=10)
        if event["cik"] == other_cik
    )
    assert good_event["shares_outstanding"] == 100
    assert cache.get_state("enrich.shares.in_progress") is False
    assert cache.get_state("enrich.shares.last_processed_ciks") == 1
    cache.close()
