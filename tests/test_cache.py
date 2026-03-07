import sqlite3
import threading
import time
from pathlib import Path

from eqi.cache import CacheStore
from eqi.filing_docs import submission_txt_url


def test_set_state_waits_for_short_lived_write_lock(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    locker = sqlite3.connect(db_path, timeout=1.0, check_same_thread=False)
    locker.execute("PRAGMA journal_mode=WAL")
    locker.execute("BEGIN IMMEDIATE")
    locker.execute(
        "INSERT OR REPLACE INTO app_state (state_key, state_value_json, updated_at) VALUES (?, ?, ?)",
        ("held", '"lock"', 1),
    )

    errors: list[Exception] = []

    def writer() -> None:
        try:
            cache.set_state("after_lock", {"ok": True})
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=writer)
    thread.start()
    time.sleep(0.2)
    locker.commit()
    thread.join(timeout=5)

    assert not errors
    assert cache.get_state("after_lock") == {"ok": True}

    locker.close()
    cache.close()


def test_claim_next_filing_document_job_is_single_winner_under_concurrency(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    seed = CacheStore(db_path)
    accession = "0000000000-26-000001"
    cik = "0000123456"
    seed.upsert_filing_document_job(
        accession=accession,
        cik=cik,
        submission_url=submission_txt_url(cik=cik, accession=accession),
        storage_dir=str(tmp_path / "filings"),
    )
    seed.close()

    barrier = threading.Barrier(3)
    results: list[dict | None] = []
    errors: list[Exception] = []

    def claimer() -> None:
        store = CacheStore(db_path)
        try:
            barrier.wait(timeout=5)
            results.append(store.claim_next_filing_document_job(max_attempts=3))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            store.close()

    t1 = threading.Thread(target=claimer)
    t2 = threading.Thread(target=claimer)
    t1.start()
    t2.start()
    barrier.wait(timeout=5)
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert not errors
    claimed = [row for row in results if row is not None]
    assert len(claimed) == 1
    assert claimed[0]["accession"] == accession
    assert claimed[0]["status"] == "fetching"

    final_store = CacheStore(db_path)
    try:
        doc = final_store.get_filing_document(accession)
        assert doc is not None
        assert doc["status"] == "fetching"
        assert int(doc["attempts"] or 0) == 1
    finally:
        final_store.close()


def test_claim_filing_document_job_claims_specific_pending_accession(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    accession = "0000000000-26-000002"
    cik = "0000123456"

    cache.upsert_filing_document_job(
        accession=accession,
        cik=cik,
        submission_url=submission_txt_url(cik=cik, accession=accession),
        storage_dir=str(tmp_path / "filings"),
    )

    claimed = cache.claim_filing_document_job(accession=accession, max_attempts=3)
    assert claimed is not None
    assert claimed["accession"] == accession
    assert claimed["status"] == "fetching"
    assert int(claimed["attempts"] or 0) == 1
    assert cache.claim_filing_document_job(accession=accession, max_attempts=3) is None

    doc = cache.get_filing_document(accession)
    assert doc is not None
    assert doc["status"] == "fetching"
    assert int(doc["attempts"] or 0) == 1

    cache.close()
