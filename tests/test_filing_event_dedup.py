"""Acceptance tests for the filing_events content-hash dedup gate (Kata apzx wave 1)."""

import sqlite3
from pathlib import Path

from eqi.cache import CacheStore


def _event(accession: str, **overrides: object) -> dict:
    payload: dict[str, object] = {
        "accession": accession,
        "cik": "0000123456",
        "ticker": "ACME",
        "form_type": "8-K",
        "filed_date": "2026-01-29",
        "updated_at": "2026-01-29T12:00:00Z",
        "index_url": "https://example.com/acme-8k",
        "company_name": "ACME CORP",
        "title": "8-K Current Report",
        "extracted_facts_json": '{"shares_outstanding": 1000000}',
    }
    payload.update(overrides)
    return payload


def _row_count(conn: sqlite3.Connection, accession: str) -> int:
    return int(
        conn.execute("SELECT COUNT(*) FROM filing_events WHERE accession = ?", (accession,)).fetchone()[0]
    )


def test_identical_content_dedups_and_refreshes_updated_at(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    first_id = cache.insert_filing_event_version(_event("0000000000-26-000001"))
    assert first_id is not None

    reextract = _event("0000000000-26-000001", updated_at="2026-02-01T00:00:00Z")
    second_id = cache.insert_filing_event_version(reextract)

    assert second_id == first_id
    conn = sqlite3.connect(str(tmp_path / "eqi.sqlite"))
    try:
        assert _row_count(conn, "0000000000-26-000001") == 1
        updated_at = conn.execute(
            "SELECT updated_at FROM filing_events WHERE id = ?", (first_id,)
        ).fetchone()[0]
        assert updated_at == "2026-02-01T00:00:00Z"
        version = conn.execute(
            "SELECT version FROM filing_events WHERE id = ?", (first_id,)
        ).fetchone()[0]
        assert version == 1
    finally:
        conn.close()
    cache.close()


def test_hashed_field_change_creates_exactly_one_new_version(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    first_id = cache.insert_filing_event_version(_event("0000000000-26-000002"))
    assert first_id is not None

    changed = _event("0000000000-26-000002", title="8-K Current Report (Amended)")
    second_id = cache.insert_filing_event_version(changed)
    assert second_id is not None and second_id != first_id

    conn = sqlite3.connect(str(tmp_path / "eqi.sqlite"))
    try:
        assert _row_count(conn, "0000000000-26-000002") == 2
        hashes = [
            row[0]
            for row in conn.execute(
                "SELECT content_hash FROM filing_events WHERE accession = ? ORDER BY version",
                ("0000000000-26-000002",),
            ).fetchall()
        ]
        assert hashes[0] != hashes[1]
        assert all(h for h in hashes)
    finally:
        conn.close()

    # A repeat of the changed content must now dedup, not add a third row.
    third_id = cache.insert_filing_event_version(changed)
    assert third_id == second_id
    conn = sqlite3.connect(str(tmp_path / "eqi.sqlite"))
    try:
        assert _row_count(conn, "0000000000-26-000002") == 2
    finally:
        conn.close()
    cache.close()


def test_empty_live_hash_first_touch_inserts_then_dedup_holds(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    first_id = cache.insert_filing_event_version(_event("0000000000-26-000003"))
    assert first_id is not None

    # Simulate a legacy live row written before the content_hash migration.
    conn = sqlite3.connect(str(tmp_path / "eqi.sqlite"))
    try:
        conn.execute("UPDATE filing_events SET content_hash = '' WHERE id = ?", (first_id,))
        conn.commit()
    finally:
        conn.close()

    # First touch after migration: empty stored hash -> one new version row.
    second_id = cache.insert_filing_event_version(_event("0000000000-26-000003"))
    assert second_id is not None and second_id != first_id

    # Repeat of identical content now dedups.
    third_id = cache.insert_filing_event_version(_event("0000000000-26-000003"))
    assert third_id == second_id

    conn = sqlite3.connect(str(tmp_path / "eqi.sqlite"))
    try:
        assert _row_count(conn, "0000000000-26-000003") == 2
    finally:
        conn.close()
    cache.close()
