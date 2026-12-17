from dataclasses import replace
from datetime import timedelta
import hashlib
from pathlib import Path
import sqlite3

import pytest

from eqi.sec_accession_inventory import AccessionInventory, TransportVerdict
from eqi.sec_recon_daily import DailyPin, read_daily
from eqi.sec_recon_inputs import Rejected
from eqi.sec_recon_receipts import Step
from eqi.sec_source_reconciliation import Reconciliation, pending_work
from eqi.sec_fact_history import ActiveTransaction
from sec_recon_support import (
    AS_OF, DAILY_LOCATOR, DAY, FIXTURES, NOW, Q_SCOPE, X, Clock, atom_fixture, connection,
    forbid_egress, quarter_fixture,
)


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    forbid_egress(monkeypatch)


def test_owner_reads_only_named_complete_daily_pins_and_observed_time(tmp_path: Path) -> None:
    path = tmp_path / "daily.sqlite"
    raw = (FIXTURES / "master_idx_sample.txt").read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    parser = "edgar-daily-master-v1"
    with connection(path) as db:
        inventory = AccessionInventory(db)
        def ingest(limit: int) -> str:
            return inventory.ingest_master_index(
                raw, scope=DAY, locator=DAILY_LOCATOR, received_at=NOW,
                transport=TransportVerdict.VERIFIED, declared_size=len(raw), max_rows=limit,
            ).status

        assert ingest(1) == "partial"
        assert len(db.execute("SELECT name FROM main.sqlite_master WHERE type='table'").fetchall()) == 4
        recon = Reconciliation(db, Clock(NOW + timedelta(days=1)))
        assert recon.project_daily(Step("daily", "partial"), DailyPin(DAY, sha, parser, 1)).result == "blocked"
        assert recon.project_daily(Step("missing", "a-missing"),
                                   DailyPin(DAY, "0" * 64, parser, 1)).result == "blocked"
        assert not pending_work(db)
        assert ingest(5_000) == "complete"
        before = db.execute("SELECT * FROM main.sec_inventory_attempts ORDER BY id").fetchall()
        pin = DailyPin(DAY, sha, parser, 2)
        assert recon.project_daily(Step("daily", "a1", 0, 1), pin).frontier == 1
        assert not pending_work(db)
    with connection(path) as db:
        recon = Reconciliation(db, Clock())
        assert recon.project_daily(Step("daily", "a2", 1), pin).result == "verified"
        assert db.execute("SELECT * FROM main.sec_inventory_attempts ORDER BY id").fetchall() == before
    with connection(path) as reader:
        assert len(pending_work(reader)) == 3
        assert {item.first_observed for item in pending_work(reader)} == {NOW.isoformat()}
        assert reader.execute(
            "SELECT ordinal, metadata FROM main.sec_recon_members ORDER BY ordinal",
        ).fetchall() == [(1, None), (2, None), (3, None)]


def test_atom_reopen_idempotence_and_first_eligible_commit_order(tmp_path: Path) -> None:
    path = tmp_path / "reopen.sqlite"
    original = atom_fixture("one", NOW)
    early = atom_fixture("two", NOW - timedelta(days=1))
    clock = Clock()
    first = Step("atom", "first", 0, 1)
    final = Step("atom", "final", 1)
    with connection(path) as db:
        recon = Reconciliation(db, clock)
        partial = recon.observe_atom(first, 4, original)
        assert (partial.result, partial.frontier) == ("partial", 1)
        assert recon.observe_atom(first, 4, original) == partial
        with pytest.raises(Rejected, match="attempt_conflict"):
            recon.observe_atom(replace(first, limit=2), 4, original)
        with connection(path) as reader:
            assert pending_work(reader) == ()
            assert reader.execute("SELECT COUNT(*) FROM main.sec_recon_work").fetchone() == (1,)
    with connection(path) as db:
        recon = Reconciliation(db, clock)
        completed = recon.observe_atom(final, 4, original)
        assert (completed.result, completed.frontier, completed.data["newly_eligible"]) == (
            "window_verified", 4, 3,
        )
        clock.now += timedelta(hours=1)
        assert recon.observe_atom(final, 4, original) == completed
        assert recon.observe_atom(Step("other", "same-bytes"), 4, early).data["newly_eligible"] == 0
    with connection(path) as reader:
        assert len(pending_work(reader)) == 3
        assert {item.first_observed for item in pending_work(reader)} == {NOW.isoformat()}
        assert reader.execute("SELECT COUNT(*) FROM main.sec_recon_members").fetchone() == (4,)
        assert reader.execute("SELECT COUNT(*) FROM main.sec_recon_receipts").fetchone() == (5,)


@pytest.mark.parametrize(("target", "temporary"), [
    (target, temporary)
    for target in ("members", "work", "runs", "receipts")
    for temporary in (False, True)
])
def test_rejects_adversarial_schema_triggers_without_advancing(
    tmp_path: Path, target: str, temporary: bool,
) -> None:
    path = tmp_path / "trigger.sqlite"
    with connection(path) as db:
        recon = Reconciliation(db, Clock())
        schema = "TEMP " if temporary else ""
        table = f"SEC_RECON_{target.upper()}"
        db.execute(f"CREATE {schema}TRIGGER denied BEFORE INSERT ON main.{table} BEGIN SELECT RAISE(IGNORE); END")
        with pytest.raises(sqlite3.DatabaseError, match="Unsupported trigger"):
            recon.observe_atom(Step("atom", "first"), 4, atom_fixture("one"))
        assert not db.in_transaction
        with connection(path) as reader:
            assert not pending_work(reader)
            assert reader.execute("SELECT COUNT(*) FROM main.sec_recon_receipts").fetchone() == (0,)
        db.execute("DROP TRIGGER denied")
        assert recon.observe_atom(Step("atom", "first"), 4, atom_fixture("one")).frontier == 4


def test_ignored_statement_rolls_back_and_retry_bypasses_temp_homonym(tmp_path: Path) -> None:
    path = tmp_path / "ignored.sqlite"
    with connection(path) as db:
        recon = Reconciliation(db, Clock())
        db.executescript(
            "CREATE TEMP TABLE sec_recon_members (unrelated TEXT);"
            "CREATE TABLE unrelated (item TEXT);"
            "CREATE TRIGGER unrelated_only AFTER INSERT ON main.unrelated BEGIN SELECT 1; END;",
        )
        denied_progress = False

        def ignore_insert(action: int, table: str | None, _column: str | None,
                          schema: str | None, _trigger: str | None) -> int:
            nonlocal denied_progress
            if action == sqlite3.SQLITE_INSERT and schema == "main" and table == "sec_recon_runs":
                denied_progress = True
                return sqlite3.SQLITE_IGNORE
            return sqlite3.SQLITE_OK

        db.set_authorizer(ignore_insert)
        with pytest.raises(sqlite3.DatabaseError, match="expected .*written"):
            recon.observe_atom(Step("atom", "first"), 4, atom_fixture("one"))
        assert denied_progress and not db.in_transaction
        with connection(path) as reader:
            assert reader.execute("SELECT COUNT(*) FROM main.sec_recon_runs").fetchone() == (0,)
            assert reader.execute("SELECT COUNT(*) FROM main.sec_recon_members").fetchone() == (0,)
            assert pending_work(reader) == ()
        db.set_authorizer(None)
        assert recon.observe_atom(Step("atom", "first"), 4, atom_fixture("one")).frontier == 4
        assert db.execute("SELECT * FROM temp.sec_recon_members").fetchall() == []


def test_transaction_and_damaged_prefix_refusals(tmp_path: Path) -> None:
    path = tmp_path / "prefix.sqlite"
    with connection(path) as db:
        db.execute("BEGIN")
        with pytest.raises(ActiveTransaction):
            Reconciliation(db, Clock())
        assert db.in_transaction
        db.rollback()
        recon = Reconciliation(db, Clock())
        assert recon.observe_atom(Step("atom", "first", 0, 2), 4, atom_fixture("one")).frontier == 2
        db.execute("DELETE FROM main.sec_recon_members WHERE ordinal=1")
        db.commit()
        with pytest.raises(sqlite3.DatabaseError, match="prefix"):
            recon.observe_atom(Step("atom", "next", 2), 4, atom_fixture("one"))
        assert pending_work(db) == ()
        assert db.execute("SELECT frontier FROM main.sec_recon_runs").fetchall() == [(2,)]


def test_invalid_revision_has_attempt_but_no_membership_or_progress(tmp_path: Path) -> None:
    with connection(tmp_path / "invalid.sqlite") as db:
        recon = Reconciliation(db, Clock())
        source = atom_fixture("source")
        failure = recon.observe_atom(Step("atom", "bad"), 4, replace(source, status=206))
        assert (failure.result, failure.reason, failure.data.get("expected")) == ("rejected", "http_206", None)
        assert db.execute("SELECT COUNT(*) FROM main.sec_recon_members").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM main.sec_recon_runs").fetchone() == (0,)
        assert pending_work(db) == ()


def test_projection_commit_cap_and_independent_reopen(tmp_path: Path) -> None:
    path = tmp_path / "batch.sqlite"
    rows = tuple(
        f"1234567|Example|N-PX|20260331|edgar/data/1234567/0000000000-26-{index:06}.txt\n".encode()
        for index in range(1, 5_002)
    )
    delivery = quarter_fixture(rows, "one")
    with connection(path) as db:
        recon = Reconciliation(db, Clock())
        denied = recon.observe_quarter(Step("q", "oversize", limit=5_001), Q_SCOPE, AS_OF, delivery)
        assert (denied.result, denied.reason) == ("rejected", "commit_limit")
        first = recon.observe_quarter(Step("q", "at-max"), Q_SCOPE, AS_OF, delivery)
        assert (first.result, first.frontier) == ("partial", 5_000)
    with connection(path) as reader:
        assert reader.execute("SELECT COUNT(*) FROM main.sec_recon_work").fetchone() == (5_000,)
        assert pending_work(reader) == ()
    with connection(path) as db:
        complete = Reconciliation(db, Clock()).observe_quarter(
            Step("q", "last", 5_000), Q_SCOPE, AS_OF, delivery,
        )
        assert complete.data["newly_eligible"] == 5_001
    with connection(path) as reader:
        assert len(pending_work(reader)) == 5_001


def test_changed_source_and_policy_do_not_reuse_cursor(tmp_path: Path) -> None:
    with connection(tmp_path / "revision.sqlite") as db:
        recon = Reconciliation(db, Clock())
        previous = atom_fixture("previous")
        assert recon.observe_atom(Step("old", "first", limit=1), 4, previous).frontier == 1
        assert previous.raw is not None
        raw = previous.raw.replace(b"ACME CORP", b"EXAMPLE GROUP")
        changed = replace(previous, observation_id="new", raw=raw, declared_size=len(raw))
        conflict = recon.observe_atom(Step("old", "mismatch", 1), 4, changed)
        assert (conflict.reason, conflict.frontier) == ("run_conflict", 1)
        assert recon.observe_atom(Step("new", "new-revision"), 4, changed).frontier == 4
        db.execute("UPDATE main.sec_recon_runs SET policy='incompatible' WHERE run_id='old'")
        db.commit()
        blocked = recon.observe_atom(Step("old", "incompatible", 1), 4, previous)
        assert (blocked.reason, blocked.frontier) == ("run_conflict", 1)
        assert db.execute(
            "SELECT raw_sha,COUNT(*) FROM main.sec_recon_members GROUP BY raw_sha ORDER BY COUNT(*)",
        ).fetchall() == [(hashlib.sha256(previous.raw).hexdigest(), 1), (hashlib.sha256(raw).hexdigest(), 4)]


def test_daily_adapter_accepts_cache_store_row_factory(tmp_path: Path) -> None:
    with connection(tmp_path / "cache-row.sqlite") as db:
        db.row_factory = sqlite3.Row
        raw = (FIXTURES / "master_idx_sample.txt").read_bytes()
        receipt = AccessionInventory(db).ingest_master_index(
            raw, scope=DAY, locator=DAILY_LOCATOR, received_at=NOW,
            transport=TransportVerdict.VERIFIED, declared_size=len(raw),
        )
        assert receipt.sha256 is not None
        revision = read_daily(db, DailyPin(DAY, receipt.sha256, "edgar-daily-master-v1", 1))
        assert revision.read(2, 3)[0].accession == "0000000000-26-000002"
        assert db.row_factory is sqlite3.Row


def test_reversed_overlap_retains_identical_keys_and_order_sensitive_observation(tmp_path: Path) -> None:
    raw = (FIXTURES / "latest_filings_atom_sample.xml").read_bytes().replace(
        b"0000123456-26-000002", X.encode(),
    ).replace(b"000012345626000002", X.replace("-", "").encode())
    earlier = NOW - timedelta(seconds=1)
    atom = replace(atom_fixture("atom", earlier), raw=raw, declared_size=len(raw))
    row = f"1234567|Example|4|20260130|edgar/data/1234567/{X}.txt\n".encode()
    quarter = quarter_fixture((row,), "quarter")
    states = []
    for order in (("atom", "quarter"), ("quarter", "atom")):
        path = tmp_path / f"{order[0]}.sqlite"
        with connection(path) as db:
            recon = Reconciliation(db, Clock())
            calls = {
                "atom": lambda: recon.observe_atom(Step("atom", "a"), 4, atom),
                "quarter": lambda: recon.observe_quarter(Step("q", "q"), Q_SCOPE, AS_OF, quarter),
            }
            for source in order:
                done = calls[source]()
                assert calls[source]() == done
        with connection(path) as reader:
            work = {item.accession: item.first_observed for item in pending_work(reader)}
            assert work[X] == (earlier if order[0] == "atom" else NOW).isoformat()
            edges = reader.execute(
                "SELECT family,scope,raw_sha,cik,accession,role FROM main.sec_recon_members ORDER BY 1,2,3,4,5,6",
            ).fetchall()
            states.append((work.keys(), edges))
    assert states[0] == states[1]
