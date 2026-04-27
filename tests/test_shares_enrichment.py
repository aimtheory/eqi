import re
from pathlib import Path

from eqi.cache import CacheStore
from eqi.config import Settings
from eqi.filings_watcher import FilingsWatcher
from eqi.rate_limiter import TokenBucketRateLimiter


def _companyfacts(*, outstanding: float, authorized: float, end: str = "2025-12-31") -> dict:
    return {
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {
                        "shares": [
                            {
                                "val": outstanding,
                                "end": end,
                                "filed": "2026-01-01",
                                "accn": "0000000000-26-000001",
                            }
                        ]
                    }
                }
            },
            "us-gaap": {
                "CommonStockSharesAuthorized": {
                    "units": {
                        "shares": [
                            {
                                "val": authorized,
                                "end": end,
                                "filed": "2026-01-01",
                                "accn": "0000000000-26-000001",
                            }
                        ]
                    }
                }
            },
        }
    }


def _companyfacts_without_share_facts() -> dict:
    return {"facts": {}}


def _companyfacts_outstanding_only(*, outstanding: float, end: str = "2025-12-31") -> dict:
    return {
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {
                        "shares": [
                            {
                                "val": outstanding,
                                "end": end,
                                "filed": "2026-01-01",
                                "accn": "0000000000-26-000001",
                            }
                        ]
                    }
                }
            }
        }
    }


def _companyfacts_authorized_only(*, authorized: float, end: str = "2025-12-31") -> dict:
    return {
        "facts": {
            "us-gaap": {
                "CommonStockSharesAuthorized": {
                    "units": {
                        "shares": [
                            {
                                "val": authorized,
                                "end": end,
                                "filed": "2026-01-01",
                                "accn": "0000000000-26-000001",
                            }
                        ]
                    }
                }
            }
        }
    }


class FakeSecClient:
    def __init__(self, facts_by_cik: dict[str, dict]):
        self._facts_by_cik = facts_by_cik
        self.fetch_json_calls: list[str] = []

    def fetch_json(self, url: str) -> dict:
        self.fetch_json_calls.append(url)
        m = re.search(r"CIK(\d+)\.json$", url)
        assert m, f"unexpected url: {url}"
        cik = m.group(1)
        return self._facts_by_cik[cik]


def test_shares_enrichment_fills_missing_shares(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    cache.insert_filing_event(
        {
            "accession": "0000000000-26-000001",
            "cik": "0000123456",
            "ticker": "ACME",
            "form_type": "S-1",
            "filed_date": "2026-01-30",
            "updated_at": "2026-01-30",
            "index_url": "https://example.com/acme-s1",
            "company_name": "ACME CORP",
            "title": "S-1",
        }
    )
    cache.insert_filing_event(
        {
            "accession": "0000000000-26-000002",
            "cik": "0000654321",
            "ticker": "BETA",
            "form_type": "424B5",
            "filed_date": "2026-01-30",
            "updated_at": "2026-01-30",
            "index_url": "https://example.com/beta-424b5",
            "company_name": "BETA INC",
            "title": "424B5",
        }
    )
    assert cache.count_ciks_needing_shares_enrichment() == 2

    sec = FakeSecClient(
        facts_by_cik={
            "0000123456": _companyfacts(outstanding=1_000_000, authorized=2_000_000),
            "0000654321": _companyfacts(outstanding=10_000_000, authorized=25_000_000),
        }
    )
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
        enable_shares_enrichment=True,
        shares_enrichment_batch_ciks=10,
        shares_enrichment_interval_seconds=1.0,
    )
    watcher = FilingsWatcher(settings=settings, rate_limiter=TokenBucketRateLimiter(1000))

    updated_rows = watcher.enrich_missing_shares(sec=sec, cache=cache)
    assert updated_rows == 2
    assert cache.count_ciks_needing_shares_enrichment() == 0
    assert len(sec.fetch_json_calls) == 2  # one companyfacts call per CIK


def test_shares_enrichment_respects_batch_limit(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    cache.insert_filing_event(
        {
            "accession": "0000000000-26-000001",
            "cik": "0000123456",
            "ticker": "ACME",
            "form_type": "S-1",
            "filed_date": "2026-01-30",
            "updated_at": "2026-01-30",
            "index_url": "https://example.com/acme-s1",
            "company_name": "ACME CORP",
            "title": "S-1",
        }
    )
    cache.insert_filing_event(
        {
            "accession": "0000000000-26-000002",
            "cik": "0000654321",
            "ticker": "BETA",
            "form_type": "424B5",
            "filed_date": "2026-01-30",
            "updated_at": "2026-01-30",
            "index_url": "https://example.com/beta-424b5",
            "company_name": "BETA INC",
            "title": "424B5",
        }
    )
    assert cache.count_ciks_needing_shares_enrichment() == 2

    sec = FakeSecClient(
        facts_by_cik={
            "0000123456": _companyfacts(outstanding=1_000_000, authorized=2_000_000),
            "0000654321": _companyfacts(outstanding=10_000_000, authorized=25_000_000),
        }
    )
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
        enable_shares_enrichment=True,
        shares_enrichment_batch_ciks=1,
        shares_enrichment_interval_seconds=1.0,
    )
    watcher = FilingsWatcher(settings=settings, rate_limiter=TokenBucketRateLimiter(1000))

    updated_rows = watcher.enrich_missing_shares(sec=sec, cache=cache)
    assert updated_rows == 1
    assert cache.count_ciks_needing_shares_enrichment() == 1
    assert len(sec.fetch_json_calls) == 1


def test_shares_enrichment_keeps_missing_fact_rows_in_gap_summary(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    cache.insert_filing_event(
        {
            "accession": "0000000000-26-000003",
            "cik": "0000777777",
            "ticker": "MISS",
            "form_type": "S-1",
            "filed_date": "2026-01-30",
            "updated_at": "2026-01-30",
            "index_url": "https://example.com/miss-s1",
            "company_name": "MISSING FACTS CORP",
            "title": "S-1",
        }
    )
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
        enable_shares_enrichment=True,
        shares_enrichment_batch_ciks=10,
        shares_enrichment_interval_seconds=1.0,
    )
    sec = FakeSecClient(facts_by_cik={"0000777777": _companyfacts_without_share_facts()})
    watcher = FilingsWatcher(settings=settings, rate_limiter=TokenBucketRateLimiter(1000))

    updated_rows = watcher.enrich_missing_shares(sec=sec, cache=cache)
    coverage = cache.shares_enrichment_coverage_summary()

    assert updated_rows == 0
    assert cache.count_ciks_needing_shares_enrichment() == 1
    assert coverage["total_rows"] == 1
    assert coverage["rows_missing_any"] == 1
    assert coverage["ciks_missing_any"] == 1
    assert coverage["row_complete_ratio"] == 0.0
    assert cache.get_state("enrich.shares.last_processed_ciks") == 1
    assert cache.get_state("enrich.shares.last_updated_rows") == 0
    cache.close()


def test_shares_enrichment_preserves_partial_fact_gaps(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    cache.insert_filing_event(
        {
            "accession": "0000000000-26-000004",
            "cik": "0000888888",
            "ticker": "OUTS",
            "form_type": "S-1",
            "filed_date": "2026-01-30",
            "updated_at": "2026-01-30",
            "index_url": "https://example.com/outs-s1",
            "company_name": "OUTSTANDING ONLY CORP",
            "title": "S-1",
        }
    )
    cache.insert_filing_event(
        {
            "accession": "0000000000-26-000005",
            "cik": "0000999999",
            "ticker": "AUTH",
            "form_type": "S-3",
            "filed_date": "2026-01-30",
            "updated_at": "2026-01-30",
            "index_url": "https://example.com/auth-s3",
            "company_name": "AUTHORIZED ONLY CORP",
            "title": "S-3",
        }
    )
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
        enable_shares_enrichment=True,
        shares_enrichment_batch_ciks=10,
        shares_enrichment_interval_seconds=1.0,
    )
    sec = FakeSecClient(
        facts_by_cik={
            "0000888888": _companyfacts_outstanding_only(outstanding=3_000_000),
            "0000999999": _companyfacts_authorized_only(authorized=9_000_000),
        }
    )
    watcher = FilingsWatcher(settings=settings, rate_limiter=TokenBucketRateLimiter(1000))

    updated_rows = watcher.enrich_missing_shares(sec=sec, cache=cache)
    coverage = cache.shares_enrichment_coverage_summary()

    assert updated_rows == 2
    assert coverage["total_rows"] == 2
    assert coverage["rows_with_outstanding"] == 1
    assert coverage["rows_with_authorized"] == 1
    assert coverage["rows_with_both"] == 0
    assert coverage["rows_missing_any"] == 2
    assert coverage["ciks_missing_any"] == 2
    assert coverage["row_complete_ratio"] == 0.0
    assert cache.count_ciks_needing_shares_enrichment() == 2
    cache.close()
