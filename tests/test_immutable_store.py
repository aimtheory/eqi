import sqlite3
import threading
from pathlib import Path

from eqi.cache import CacheStore


def _event(accession: str, *, cik: str = "0000123456", ticker: str = "ACME", discovered_at: int | None = None) -> dict:
    payload: dict[str, object] = {
        "accession": accession,
        "cik": cik,
        "ticker": ticker,
        "form_type": "8-K",
        "filed_date": "2026-01-29",
        "updated_at": "2026-01-29T12:00:00Z",
        "index_url": "https://example.com/acme-8k",
        "company_name": "ACME CORP",
        "title": "8-K Current Report",
    }
    if discovered_at is not None:
        payload["discovered_at"] = discovered_at
    return payload


def _with_discovered_at(event: dict, discovered_at: int) -> dict:
    updated = dict(event)
    updated["discovered_at"] = discovered_at
    return updated


def test_versioned_insert_creates_new_version(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    first_id = cache.insert_filing_event_version(_event("0000000000-26-000001", ticker="ACME"))
    second_id = cache.insert_filing_event_version(_event("0000000000-26-000001", ticker="ACME2"))

    assert first_id is not None
    assert second_id is not None and second_id != first_id

    current = cache.get_latest_filing_event_by_accession("0000000000-26-000001")
    assert current is not None
    assert current["version"] == 2
    assert current["ticker"] == "ACME2"

    old = cache.get_filing_event_by_id(first_id)
    new = cache.get_filing_event_by_id(second_id)
    assert old is not None and new is not None
    assert old["effective_until"] is not None
    assert old["superseded_by"] == second_id
    assert new["effective_until"] is None

    cache.close()


def test_pit_query_returns_expected_version(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    base = _with_discovered_at(_event("0000000000-26-000002"), 100)
    first_id = cache.insert_filing_event_version(base)
    assert first_id is not None

    updated = dict(base)
    updated["ticker"] = "ACMEX"
    second_id = cache.insert_filing_event_version(updated)
    assert second_id is not None

    first = cache.get_filing_event_by_id(first_id)
    second = cache.get_filing_event_by_id(second_id)
    assert first is not None and second is not None
    assert cache.get_filing_event_by_accession_pit("0000000000-26-000002", 100)["id"] == first_id
    assert cache.get_filing_event_by_accession_pit("0000000000-26-000002", int(second["effective_from"]))["id"] == second_id

    cache.close()


def test_shares_update_creates_version(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    first_id = cache.insert_filing_event(_event("0000000000-26-000003"))
    assert first_id is not None

    cache.update_filing_event_shares(
        "0000000000-26-000003",
        shares_outstanding=10.0,
        shares_authorized=20.0,
        as_of_date="2026-01-29",
        tag_used_outstanding="dei:EntityCommonStockSharesOutstanding",
        tag_used_authorized="us-gaap:CommonStockSharesAuthorized",
    )

    current = cache.get_latest_filing_event_by_accession("0000000000-26-000003")
    assert current is not None
    assert current["version"] == 2
    assert current["shares_outstanding"] == 10.0
    assert cache.get_filing_event_by_id(first_id)["effective_until"] is not None

    cache.close()


def test_concurrent_writes_produce_valid_version_chain(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    seed = CacheStore(db_path)
    seed.insert_filing_event_version(_event("0000000000-26-000004"))
    seed.close()

    barrier = threading.Barrier(3)
    ids: list[int] = []
    errors: list[Exception] = []

    def writer(ticker: str) -> None:
        store = CacheStore(db_path)
        try:
            barrier.wait(timeout=5)
            row_id = store.insert_filing_event_version(_event("0000000000-26-000004", ticker=ticker))
            if row_id is not None:
                ids.append(row_id)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            store.close()

    t1 = threading.Thread(target=writer, args=("ACME1",))
    t2 = threading.Thread(target=writer, args=("ACME2",))
    t1.start()
    t2.start()
    barrier.wait(timeout=5)
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert not errors
    assert len(ids) == 2

    final = CacheStore(db_path)
    try:
        current = final.get_latest_filing_event_by_accession("0000000000-26-000004")
        assert current is not None
        assert current["version"] == 3
        rows = final.list_filing_events(since_epoch=0, limit=10)
        assert len(rows) == 1
        assert rows[0]["version"] == 3
    finally:
        final.close()


def test_migration_on_existing_database(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.sqlite"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE filing_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            accession TEXT UNIQUE NOT NULL,
            cik TEXT NOT NULL,
            ticker TEXT,
            form_type TEXT NOT NULL,
            filed_date TEXT,
            updated_at TEXT,
            index_url TEXT,
            company_name TEXT,
            title TEXT,
            discovered_at INTEGER NOT NULL,
            shares_outstanding REAL,
            shares_authorized REAL,
            as_of_date TEXT,
            tag_used_outstanding TEXT,
            tag_used_authorized TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO filing_events (accession, cik, ticker, form_type, filed_date, updated_at, index_url, company_name, title, discovered_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("0000000000-26-000005", "0000123456", "ACME", "8-K", "2026-01-29", "2026-01-29", "https://example.com", "ACME CORP", "8-K", 123),
    )
    conn.commit()
    conn.close()

    cache = CacheStore(str(db_path))
    try:
        row = cache.get_latest_filing_event_by_accession("0000000000-26-000005")
        assert row is not None
        assert row["version"] == 1
        assert row["effective_from"] == 123
        assert row["effective_until"] is None
        assert cache.count_filing_events() == 1
    finally:
        cache.close()
