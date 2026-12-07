from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from eqi.cache import CacheStore
from eqi.config import Settings
from eqi.filings_watcher import FilingsWatcher
from eqi.rate_limiter import TokenBucketRateLimiter
from eqi.sec_client import SEC_FACTS_URL, SecClient
from eqi.sec_fact_ingestion import RawJson, ingest_companyfacts

CIK = "0000123456"
OTHER_CIK = "0000654321"
GOOD_BODY = (
    b'{"cik":654321,"facts":{"dei":{"EntityCommonStockSharesOutstanding":'
    b'{"units":{"shares":[{"val":100,"end":"2025-12-31","filed":"2026-01-31",'
    b'"accn":"0000654321-26-000001"}]}}}}}'
)


def _seed_bad_issuer(cache: CacheStore) -> None:
    history = cache.fact_history(generation="sec-companyfacts-v1")
    ingest_companyfacts(
        history=history,
        cik=CIK,
        payload={
            "cik": CIK,
            "facts": {
                "us-gaap": {
                    "Assets": {
                        "units": {
                            "USD": [{
                                "val": Decimal(100),
                                "end": "2025-12-31",
                                "filed": "2026-01-31",
                                "accn": "0000123456-26-000001",
                            }],
                        },
                    },
                },
            },
        },
        observed_at=datetime(2026, 2, 1, tzinfo=timezone.utc),
    )


@pytest.mark.parametrize(
    "bad_body",
    [
        b'{"cik":654321,"cik":123456,"facts":{}}',
        b'{"cik":123456,"facts":{},"facts":{}}',
        b'{"cik":1e4300,"facts":{}}',
        b'{"cik":1e1000000000000000000,"facts":{}}',
    ],
    ids=["duplicate-cik", "duplicate-facts", "out-of-domain-cik", "decimal-conversion-failure"],
)
def test_invalid_wire_body_preserves_bad_issuer_and_continues_to_good(
    tmp_path: Path, bad_body: bytes,
) -> None:
    database = tmp_path / "eqi.sqlite"
    cache = CacheStore(str(database))
    for cik, accession in [(CIK, "0000123456-26-000001"), (OTHER_CIK, "0000654321-26-000001")]:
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
    _seed_bad_issuer(cache)
    history = cache.fact_history(generation="sec-companyfacts-v1")
    seeded = history.checkpoint()

    def fetcher(url: str, **kwargs: RawJson) -> httpx.Response:
        body = bad_body if url == SEC_FACTS_URL.format(cik=CIK) else GOOD_BODY
        return httpx.Response(200, request=httpx.Request("GET", url), content=body)

    settings = Settings(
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
    )
    client = SecClient(
        settings=settings,
        cache=cache,
        fetcher=fetcher,
    )
    watcher = FilingsWatcher(
        settings=settings,
        rate_limiter=TokenBucketRateLimiter(1000),
    )

    updated = watcher.enrich_missing_shares(sec=client, cache=cache)

    events = history.changes_after(seeded)
    assert updated == 1
    assert [event.scope for event in events] == [f"companyfacts:{OTHER_CIK}"]
    good_event = next(
        event for event in cache.list_filing_events(since_epoch=0, limit=10)
        if event["cik"] == OTHER_CIK
    )
    assert good_event["shares_outstanding"] == 100
    assert cache.get_state("enrich.shares.in_progress") is False
    assert cache.get_state("enrich.shares.last_processed_ciks") == 1
    cache.close()
