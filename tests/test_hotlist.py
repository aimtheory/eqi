from pathlib import Path

from eqi.cache import CacheStore


def test_hotlist_groups_by_ticker_and_returns_latest_event(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)

    # ACME has two dilution-relevant filings.
    cache.insert_filing_event(
        {
            "accession": "0000000000-25-000001",
            "cik": "0000123456",
            "ticker": "ACME",
            "form_type": "S-3",
            "filed_date": "2026-01-28",
            "updated_at": "2026-01-28T12:00:00Z",
            "index_url": "https://example.com/acme-s3",
            "company_name": "ACME CORP",
            "title": "S-3 Registration Statement",
        }
    )
    cache.insert_filing_event(
        {
            "accession": "0000000000-25-000002",
            "cik": "0000123456",
            "ticker": "ACME",
            "form_type": "8-K",
            "filed_date": "2026-01-29",
            "updated_at": "2026-01-29T12:00:00Z",
            "index_url": "https://example.com/acme-8k",
            "company_name": "ACME CORP",
            "title": "8-K Current Report",
        }
    )
    cache.update_filing_event_shares(
        "0000000000-25-000002",
        shares_outstanding=10.0,
        shares_authorized=100.0,
        as_of_date="2026-01-29",
        tag_used_outstanding="dei:EntityCommonStockSharesOutstanding",
        tag_used_authorized="us-gaap:CommonStockSharesAuthorized",
    )
    assert cache.get_latest_filing_event_by_accession("0000000000-25-000002")["version"] == 2

    # BETA has an amended S-1, which should match a "S-1" form family query.
    cache.insert_filing_event(
        {
            "accession": "0000000000-25-000003",
            "cik": "0000654321",
            "ticker": "BETA",
            "form_type": "S-1/A",
            "filed_date": "2026-01-29",
            "updated_at": "2026-01-29T13:00:00Z",
            "index_url": "https://example.com/beta-s1a",
            "company_name": "BETA INC",
            "title": "S-1/A Registration Statement",
        }
    )

    hotlist = cache.list_hotlist(since_epoch=0, limit=10, min_events=1)
    assert {row["ticker"] for row in hotlist} == {"ACME", "BETA"}

    acme = next(row for row in hotlist if row["ticker"] == "ACME")
    assert acme["event_count"] == 2
    assert acme["last_form_type"] == "8-K"
    assert acme["s3_count"] == 1
    assert acme["k8_count"] == 1
    assert acme["shares_outstanding"] == 10.0
    assert acme["shares_authorized"] == 100.0

    beta_only = cache.list_hotlist(since_epoch=0, limit=10, min_events=1, forms=["S-1"])
    assert [row["ticker"] for row in beta_only] == ["BETA"]

    # list_filing_events should treat "S-1" as a prefix match, so it includes S-1/A.
    filings = cache.list_filing_events(since_epoch=0, limit=10, forms=["S-1"])
    assert any(row["form_type"] == "S-1/A" for row in filings)
