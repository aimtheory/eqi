from pathlib import Path

from fastapi.testclient import TestClient

from eqi.cache import CacheStore
from eqi.main import create_app, get_cache


def test_filings_after_supports_prefix_form_filter(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)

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

    app = create_app()
    app.dependency_overrides[get_cache] = lambda: cache
    client = TestClient(app)

    response = client.get("/api/v1/filings/after?after_id=0&limit=50&forms=S-1")
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    assert payload["events"][0]["form_type"] == "S-1/A"

    cache.close()


def test_hotlist_returns_grouped_tickers_with_headroom(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)

    cache.insert_filing_event(
        {
            "accession": "0000000000-25-000001",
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
        "0000000000-25-000001",
        shares_outstanding=10.0,
        shares_authorized=100.0,
        as_of_date="2026-01-29",
        tag_used_outstanding="dei:EntityCommonStockSharesOutstanding",
        tag_used_authorized="us-gaap:CommonStockSharesAuthorized",
    )
    assert cache.get_latest_filing_event_by_accession("0000000000-25-000001")["version"] == 2
    cache.insert_filing_event(
        {
            "accession": "0000000000-25-000002",
            "cik": "0000999999",
            "ticker": "WAVE",
            "form_type": "S-3",
            "filed_date": "2026-01-29",
            "updated_at": "2026-01-29T14:00:00Z",
            "index_url": "https://example.com/wave-s3",
            "company_name": "WAVE LTD",
            "title": "S-3 Registration Statement",
        }
    )

    app = create_app()
    app.dependency_overrides[get_cache] = lambda: cache
    client = TestClient(app)

    response = client.get("/api/v1/hotlist?window=24h&limit=10&min_events=1")
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 2
    tickers = {row["ticker"] for row in payload["items"]}
    assert tickers == {"ACME", "WAVE"}

    acme = next(row for row in payload["items"] if row["ticker"] == "ACME")
    assert acme["shares_outstanding"] == 10.0
    assert acme["shares_authorized"] == 100.0
    assert acme["headroom_shares"] == 90.0
    assert acme["last_updated_at"] == "2026-01-29T12:00:00Z"
    assert isinstance(acme["last_discovered_at"], int)

    cache.close()


def test_filings_recent_supports_sort_by_score(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)

    cache.insert_filing_event(
        {
            "accession": "0000000000-25-000010",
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
    cache.insert_filing_event(
        {
            "accession": "0000000000-25-000011",
            "cik": "0000654321",
            "ticker": "BETA",
            "form_type": "S-1",
            "filed_date": "2026-01-29",
            "updated_at": "2026-01-29T13:00:00Z",
            "index_url": "https://example.com/beta-s1",
            "company_name": "BETA INC",
            "title": "S-1 Registration Statement",
        }
    )

    app = create_app()
    app.dependency_overrides[get_cache] = lambda: cache
    client = TestClient(app)

    response = client.get("/api/v1/filings/recent?window=24h&limit=10&sort=score")
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 2
    assert payload["events"][0]["form_type"] == "S-1"
    assert "score" in payload["events"][0]
    assert "score_components" in payload["events"][0]

    cache.close()
 

def test_hotlist_supports_sort_by_score(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)

    cache.insert_filing_event(
        {
            "accession": "0000000000-25-000020",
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
    cache.insert_filing_event(
        {
            "accession": "0000000000-25-000021",
            "cik": "0000999999",
            "ticker": "WAVE",
            "form_type": "S-3",
            "filed_date": "2026-01-29",
            "updated_at": "2026-01-29T14:00:00Z",
            "index_url": "https://example.com/wave-s3",
            "company_name": "WAVE LTD",
            "title": "S-3 Registration Statement",
        }
    )

    app = create_app()
    app.dependency_overrides[get_cache] = lambda: cache
    client = TestClient(app)

    response = client.get("/api/v1/hotlist?window=24h&limit=10&min_events=1&sort=score")
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 2
    assert payload["items"][0]["ticker"] == "WAVE"
    assert "score" in payload["items"][0]
    assert "score_components" in payload["items"][0]

    cache.close()
