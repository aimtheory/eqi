from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from eqi.cache import CacheStore
from eqi.sec_accession_inventory import AccessionInventory, InventoryReceipt, TransportVerdict
from eqi.sec_fact_history import ActiveTransaction, FactHistory
from eqi.sec_facts import FactCoordinates, Observation, StructuredFact

SCOPE = "daily:2026-01-30"
LOCATOR = "https://www.sec.gov/Archives/edgar/daily-index/2026/QTR1/master.20260130.idx"
RECEIVED = datetime(2026, 1, 31, 1, tzinfo=timezone.utc)
FIXTURE = Path(__file__).with_name("fixtures") / "master_idx_sample.txt"


@pytest.fixture
def payload() -> bytes:
    return FIXTURE.read_bytes()


@pytest.fixture
def writer(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, AccessionInventory]]:
    with closing(sqlite3.connect(tmp_path / "inventory.sqlite")) as db:
        yield db, AccessionInventory(db)


def _ingest(
    inventory: AccessionInventory, payload: bytes, *, max_rows: int = 5000,
    scope: str = SCOPE, locator: str = LOCATOR,
    verdict: TransportVerdict = TransportVerdict.VERIFIED, declared_size: int | None = None,
) -> InventoryReceipt:
    return inventory.ingest_master_index(
        payload, scope=scope, locator=locator, received_at=RECEIVED, transport=verdict,
        declared_size=len(payload) if declared_size is None else declared_size, max_rows=max_rows,
    )


def _counts(db: sqlite3.Connection) -> tuple[int, int, int]:
    return (
        db.execute("SELECT COUNT(*) FROM sec_inventory_objects").fetchone()[0],
        db.execute("SELECT COUNT(*) FROM sec_inventory_members").fetchone()[0],
        db.execute("SELECT COUNT(*) FROM sec_inventory_progress").fetchone()[0],
    )


def _seed_legacy(path: Path, db: sqlite3.Connection) -> None:
    cache = CacheStore(str(path), ticker_mapping={})
    try:
        assert cache.insert_filing_event_version({
            "accession": "0000000000-26-000001", "cik": "0001234567",
            "ticker": "ACME", "form_type": "S-1", "filed_date": "2026-01-30",
            "updated_at": RECEIVED.isoformat(), "index_url": "https://example.invalid/filing",
        }) is not None
    finally:
        cache.close()
    history = FactHistory(db, generation="offline-fixture")
    history.observe(
        StructuredFact(
            FactCoordinates(
                cik="0001234567", accession="0000000000-26-000001", namespace="us-gaap",
                concept="CommonStockSharesOutstanding", unit="shares", period_end=date(2026, 1, 30),
            ),
            Decimal("100"),
        ),
        Observation(scope="companyfacts:0001234567", observed_at=RECEIVED,
                    response_digest="fixture", complete=True),
    )


def _legacy_rows(db: sqlite3.Connection) -> tuple[list[tuple[object, ...]], ...]:
    return (
        db.execute("SELECT * FROM filing_events ORDER BY id").fetchall(),
        db.execute("SELECT * FROM sec_fact_contents ORDER BY content_id").fetchall(),
        db.execute("SELECT * FROM sec_fact_events ORDER BY sequence").fetchall(),
    )


def test_master_index_fixture_restarts_without_false_completion(tmp_path: Path, payload: bytes) -> None:
    path = tmp_path / "replay.sqlite"
    digest = hashlib.sha256(payload).hexdigest()
    with closing(sqlite3.connect(path)) as db:
        _seed_legacy(path, db)
        legacy = _legacy_rows(db)
        assert [len(rows) for rows in legacy] == [1, 1, 1]
        first = _ingest(AccessionInventory(db), payload, max_rows=1)
        assert (first.status, first.committed, first.expected) == ("partial", 1, 3)
        with closing(sqlite3.connect(path)) as reader:
            partial = reader.execute(
                "SELECT sha256, committed, state FROM sec_inventory_progress",
            ).fetchone()
            assert partial == (digest, 1, "partial")
            assert _counts(reader) == (1, 1, 1)

    with closing(sqlite3.connect(path)) as db:
        inventory = AccessionInventory(db)
        second = _ingest(inventory, payload, max_rows=1)
        done = _ingest(inventory, payload, max_rows=1)
        replay = _ingest(inventory, payload, max_rows=1)
        changed = payload + b"malformed late row\n"
        rejection = _ingest(inventory, changed, max_rows=1)
        assert (second.status, second.committed, second.expected) == ("partial", 2, 3)
        assert (done.status, done.committed, done.expected) == ("complete", 3, 3)
        assert (replay.status, replay.committed, replay.expected) == ("complete", 3, 3)
        assert (rejection.status, rejection.committed, rejection.reason) == (
            "quarantined", 0, "row_shape",
        )

    with closing(sqlite3.connect(path)) as reader:
        members = reader.execute(
            "SELECT ordinal, cik, accession, form_type, filed_date, archive_path, role "
            "FROM sec_inventory_members ORDER BY ordinal",
        ).fetchall()
        assert members == [
            (1, "0001000275", "0000950103-26-001266", "424B2", "2026-01-30",
             "edgar/data/1000275/0000950103-26-001266.txt", "index_filer"),
            (2, "0001234567", "0000000000-26-000001", "S-1", "2026-01-30",
             "edgar/data/1234567/0000000000-26-000001.txt", "index_filer"),
            (3, "0001234567", "0000000000-26-000002", "4", "2026-01-30",
             "edgar/data/1234567/0000000000-26-000002.txt", "index_filer"),
        ]
        assert _counts(reader) == (1, 3, 1)
        attempts = reader.execute(
            "SELECT sha256, status, committed, expected, reason, received_at, locator "
            "FROM sec_inventory_attempts ORDER BY id",
        ).fetchall()
        assert attempts == [
            (digest, status, committed, 3, None, RECEIVED.isoformat(), LOCATOR)
            for status, committed in [("partial", 1), ("partial", 2), ("complete", 3), ("complete", 3)]
        ] + [
            (hashlib.sha256(changed).hexdigest(), "quarantined", 0, None, "row_shape",
             RECEIVED.isoformat(), LOCATOR),
        ]
        assert _legacy_rows(reader) == legacy
    print("inventory SQL readback:", json.dumps({"partial": partial, "members": members, "attempts": attempts}))
    print("inventory fixture: partial=1/3 complete=3/3 replay=3 rejected=0 legacy_delta=0")


def test_sqlite_abort_rolls_back_members_and_cursor(
    tmp_path: Path, writer: tuple[sqlite3.Connection, AccessionInventory], payload: bytes,
) -> None:
    db, inventory = writer
    assert _ingest(inventory, payload, max_rows=1).committed == 1
    deny_receipt = True

    def authorize(
        action: int, table: str | None, _column: str | None, _schema: str | None, _trigger: str | None,
    ) -> int:
        if deny_receipt and action == sqlite3.SQLITE_INSERT and table == "sec_inventory_attempts":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    # Fail at the receipt statement after the batch writes, not at the trigger-ownership check.
    db.set_authorizer(authorize)
    with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
        _ingest(inventory, payload)
    assert not db.in_transaction
    with closing(sqlite3.connect(tmp_path / "inventory.sqlite")) as reader:
        ordinals = reader.execute("SELECT ordinal FROM sec_inventory_members").fetchall()
        progress = reader.execute("SELECT committed, state FROM sec_inventory_progress").fetchone()
        attempts = reader.execute("SELECT status FROM sec_inventory_attempts").fetchall()
        assert (ordinals, progress, attempts) == ([(1,)], (1, "partial"), [("partial",)])
    deny_receipt = False
    assert _ingest(inventory, payload).committed == 3
    print("inventory rollback SQL readback:", json.dumps({
        "member_ordinals": ordinals, "progress": progress, "attempts": attempts, "retry_committed": 3,
    }))


def _read_inventory_state(path: Path) -> tuple[list[tuple[object, ...]], ...]:
    with closing(sqlite3.connect(path)) as reader:
        return (
            reader.execute("SELECT sha256 FROM sec_inventory_objects ORDER BY sha256").fetchall(),
            reader.execute("SELECT sha256, ordinal FROM sec_inventory_members ORDER BY sha256, ordinal").fetchall(),
            reader.execute(
                "SELECT sha256, committed, state FROM sec_inventory_progress ORDER BY sha256",
            ).fetchall(),
            reader.execute(
                "SELECT sha256, committed, status FROM sec_inventory_attempts ORDER BY id",
            ).fetchall(),
        )


@pytest.mark.parametrize("temporary", [False, True], ids=["main", "temp"])
def test_after_delete_cannot_certify_a_gapped_prefix(tmp_path: Path, payload: bytes, temporary: bool) -> None:
    path = tmp_path / "after-delete.sqlite"
    digest = hashlib.sha256(payload).hexdigest()
    schema = "temp" if temporary else "main"
    with closing(sqlite3.connect(path)) as db:
        inventory = AccessionInventory(db)
        assert _ingest(inventory, payload, max_rows=1).committed == 1
        db.execute(
            f"""CREATE {'TEMP ' if temporary else ''}TRIGGER drop_second
            AFTER INSERT ON main.SEC_INVENTORY_MEMBERS WHEN NEW.ordinal=2
            BEGIN
                DELETE FROM sec_inventory_members
                WHERE scope=NEW.scope AND sha256=NEW.sha256 AND ordinal=NEW.ordinal;
            END""",
        )
        with pytest.raises(sqlite3.DatabaseError):
            _ingest(inventory, payload)
        assert not db.in_transaction
        after_failure = _read_inventory_state(path)
        assert after_failure == ([(digest,)], [(digest, 1)], [(digest, 1, "partial")], [(digest, 1, "partial")])
        db.execute(f"DROP TRIGGER {schema}.drop_second")

    with closing(sqlite3.connect(path)) as db:
        inventory = AccessionInventory(db)
        retry = _ingest(inventory, payload)
        assert (retry.status, retry.committed, retry.expected) == ("complete", 3, 3)
        assert _ingest(inventory, payload) == retry

    after_retry = _read_inventory_state(path)
    assert after_retry == (
        [(digest,)], [(digest, ordinal) for ordinal in (1, 2, 3)], [(digest, 3, "complete")],
        [(digest, 1, "partial"), (digest, 3, "complete"), (digest, 3, "complete")],
    )
    print(f"inventory {schema} AFTER DELETE SQL readback:", json.dumps({
        "after_failure": after_failure, "after_retry_and_replay": after_retry,
    }))


def test_inventory_uses_main_with_unrelated_triggers_and_temp_homonym(tmp_path: Path, payload: bytes) -> None:
    path = tmp_path / "namespace.sqlite"
    digest = hashlib.sha256(payload).hexdigest()
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript("""
            CREATE TABLE unrelated (value TEXT);
            CREATE TABLE unrelated_log (value TEXT);
            CREATE TRIGGER log_main AFTER INSERT ON main.unrelated BEGIN
                INSERT INTO unrelated_log VALUES (NEW.value || '-main');
            END;
            CREATE TEMP TRIGGER log_temp AFTER INSERT ON main.unrelated BEGIN
                INSERT INTO unrelated_log VALUES (NEW.value || '-temp');
            END;
            CREATE TEMP TABLE sec_inventory_members (ignored TEXT);
            INSERT INTO unrelated VALUES ('before');
        """)
        assert _ingest(AccessionInventory(db), payload).committed == 3
        db.execute("INSERT INTO unrelated VALUES ('after')")
        assert db.execute("SELECT value FROM unrelated_log ORDER BY value").fetchall() == [
            ("after-main",), ("after-temp",), ("before-main",), ("before-temp",),
        ]
        assert db.execute("SELECT * FROM temp.sec_inventory_members").fetchall() == []

    assert _read_inventory_state(path) == (
        [(digest,)], [(digest, ordinal) for ordinal in (1, 2, 3)], [(digest, 3, "complete")],
        [(digest, 3, "complete")],
    )


@pytest.mark.parametrize(
    ("fault", "target", "new_revision"),
    [
        ("member", "INSERT ON sec_inventory_members WHEN NEW.ordinal=2", False),
        ("progress_update", "UPDATE ON sec_inventory_progress", False),
        ("attempt", "INSERT ON sec_inventory_attempts", False),
        ("object", "INSERT ON sec_inventory_objects", True),
        ("progress_insert", "INSERT ON sec_inventory_progress", True),
    ],
    ids=["member", "progress-update", "attempt", "object", "progress-insert"],
)
def test_sqlite_ignored_write_rolls_back_and_retry_persists_every_member(
    tmp_path: Path, payload: bytes, fault: str, target: str, new_revision: bool,
) -> None:
    path = tmp_path / "ignored-write.sqlite"
    prior = hashlib.sha256(payload).hexdigest()
    attempted = payload.replace(b"424B2", b"424B3", 1) if new_revision else payload
    digest = hashlib.sha256(attempted).hexdigest()
    with closing(sqlite3.connect(path)) as db:
        inventory = AccessionInventory(db)
        first = _ingest(inventory, payload, max_rows=1)
        assert (first.status, first.committed, first.expected) == ("partial", 1, 3)
        db.execute(f"CREATE TRIGGER skip_write BEFORE {target} BEGIN SELECT RAISE(IGNORE); END")
        with pytest.raises(sqlite3.DatabaseError):
            _ingest(inventory, attempted)
        assert not db.in_transaction
        after_failure = _read_inventory_state(path)
        assert after_failure == ([(prior,)], [(prior, 1)], [(prior, 1, "partial")], [(prior, 1, "partial")])
        db.execute("DROP TRIGGER skip_write")

    with closing(sqlite3.connect(path)) as db:
        retry = _ingest(AccessionInventory(db), attempted)
        assert (retry.status, retry.committed, retry.expected) == ("complete", 3, 3)

    after_retry = _read_inventory_state(path)
    objects, members, progress, attempts = after_retry
    assert objects == sorted({(prior,), (digest,)})
    assert members == sorted([(digest, n) for n in (1, 2, 3)] + ([(prior, 1)] if new_revision else []))
    assert progress == sorted([(digest, 3, "complete")] + ([(prior, 1, "partial")] if new_revision else []))
    assert attempts == [(prior, 1, "partial"), (digest, 3, "complete")]
    print(f"inventory ignored {fault} SQL readback:", json.dumps({
        "after_failure": after_failure, "after_retry": after_retry,
    }))


def test_changed_bytes_start_a_new_prefix_and_version_mismatch_does_not_resume(
    writer: tuple[sqlite3.Connection, AccessionInventory], payload: bytes,
) -> None:
    db, inventory = writer
    first = _ingest(inventory, payload, max_rows=1)
    changed = payload.replace(b"424B2", b"New-FORM/A", 1)
    second = _ingest(inventory, changed, max_rows=1)
    assert (first.committed, second.committed) == (1, 1)
    assert first.sha256 != second.sha256
    db.execute("UPDATE sec_inventory_objects SET parser_version='old' WHERE sha256=?", (first.sha256,))
    db.commit()

    refused = _ingest(inventory, payload)
    assert (refused.status, refused.reason) == ("quarantined", "parser_version_mismatch")
    assert _ingest(inventory, changed).committed == 3
    assert dict(db.execute("SELECT sha256, committed FROM sec_inventory_progress")) == {
        first.sha256: 1, second.sha256: 3,
    }
    assert db.execute(
        "SELECT form_type FROM sec_inventory_members WHERE sha256=? AND ordinal=1", (second.sha256,),
    ).fetchone() == ("New-FORM/A",)


def test_identical_repeat_is_counted_but_conflicting_metadata_quarantines(
    writer: tuple[sqlite3.Connection, AccessionInventory], payload: bytes,
) -> None:
    db, inventory = writer
    data = payload.rstrip(b"\n") + b"\n"
    row = data.splitlines()[-1]
    accepted = _ingest(inventory, data + row + b"\n")
    assert (accepted.expected, accepted.parsed, accepted.duplicates) == (3, 4, 1)
    rejected = _ingest(inventory, data + row.replace(b"|4|", b"|4/A|") + b"\n")
    assert (rejected.status, rejected.reason, rejected.committed) == ("quarantined", "conflicting_member", 0)
    assert _counts(db) == (1, 3, 1)


def test_different_source_ciks_remain_distinct_members_for_one_accession(
    writer: tuple[sqlite3.Connection, AccessionInventory], payload: bytes,
) -> None:
    db, inventory = writer
    data = payload.rstrip(b"\n") + b"\n"
    row = data.splitlines()[-1]
    receipt = _ingest(inventory, data + row.replace(b"1234567|", b"7654321|", 1) + b"\n")
    assert receipt.expected == 4
    assert db.execute(
        "SELECT cik FROM sec_inventory_members WHERE accession='0000000000-26-000002' ORDER BY cik",
    ).fetchall() == [("0001234567",), ("0007654321",)]


def test_only_verified_complete_envelope_can_certify_an_empty_index(
    writer: tuple[sqlite3.Connection, AccessionInventory], payload: bytes,
) -> None:
    db, inventory = writer
    empty = b"\n".join(payload.rstrip(b"\n").splitlines()[:-3]) + b"\n"
    cases = [
        _ingest(inventory, empty, verdict=TransportVerdict.UNKNOWN),
        _ingest(inventory, empty, verdict=TransportVerdict.TRUNCATED),
        _ingest(inventory, empty, declared_size=len(empty) + 1),
        _ingest(inventory, b""),
        _ingest(inventory, empty + b"malformed\n"),
        _ingest(inventory, empty, locator=LOCATOR + "?different=1"),
        _ingest(inventory, empty, scope="daily:2026-02-30"),
    ]
    assert all(receipt.status == "quarantined" for receipt in cases)
    assert _counts(db) == (0, 0, 0)
    assert db.execute("SELECT reason FROM sec_inventory_attempts ORDER BY id").fetchall() == [
        ("transport_unverified",), ("transport_unverified",), ("size_mismatch",),
        ("envelope",), ("row_shape",), ("locator_mismatch",), ("invalid_scope",),
    ]
    complete = _ingest(inventory, empty)
    assert (complete.status, complete.committed, complete.expected) == ("complete", 0, 0)
    assert _counts(db) == (1, 0, 1)


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        (b"Last Data Received:    Jan 30, 2026", b"Last Data Received:    Feb 30, 2026", "envelope"),
        (b"|20260130|", b"|20260230|", "row_date"),
        (b"1234567|", b"0|", "row_cik"),
        (b"|S-1|", b"||", "row_form"),
        (b"|4|", b"|4\t|", "row_form"),
        (b"edgar/data/1234567/", b"edgar/data/../", "row_archive"),
        (b"-26-000002.txt", b"-26-ABCDEF.txt", "row_archive"),
        (b"000002.txt\n\n", b"000002.txt", "envelope"),
    ],
)
def test_malformed_input_never_persists_a_prefix(
    writer: tuple[sqlite3.Connection, AccessionInventory], payload: bytes,
    old: bytes, new: bytes, reason: str,
) -> None:
    db, inventory = writer
    result = _ingest(inventory, payload.replace(old, new, 1), max_rows=1)
    assert (result.status, result.reason) == ("quarantined", reason)
    assert _counts(db) == (0, 0, 0)


def test_bounds_reject_bytes_repeated_rows_and_oversized_commits(
    writer: tuple[sqlite3.Connection, AccessionInventory], payload: bytes,
) -> None:
    db, inventory = writer
    data = payload.rstrip(b"\n") + b"\n"
    row = data.splitlines(keepends=True)[-1]
    assert _ingest(inventory, b"x" * (64 * 1024 * 1024 + 1)).reason == "byte_limit"
    assert _ingest(inventory, data + row * 99_998, max_rows=1).reason == "row_limit"
    for limit in (0, 5001):
        assert _ingest(inventory, payload, max_rows=limit).reason == "commit_limit"
    assert _counts(db) == (0, 0, 0)
    assert _ingest(inventory, data + row * 99_997, max_rows=1).parsed == 100_000
    assert _counts(db) == (1, 1, 1)


def test_inventory_rejects_active_outer_transaction(
    writer: tuple[sqlite3.Connection, AccessionInventory], payload: bytes,
) -> None:
    db, inventory = writer
    db.execute("BEGIN")
    with pytest.raises(ActiveTransaction):
        AccessionInventory(db)
    with pytest.raises(ActiveTransaction):
        _ingest(inventory, payload)
    assert db.in_transaction
    db.rollback()
    assert _counts(db) == (0, 0, 0)
