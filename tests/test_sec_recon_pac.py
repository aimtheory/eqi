from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3

import pytest

from eqi.sec_accession_inventory import AccessionInventory, TransportVerdict
from eqi.sec_recon_daily import DailyPin
from eqi.sec_recon_pac import QuarterHead, QuarterPin, quarter_deltas, quarter_head
from eqi.sec_recon_receipts import Receipt, Step
from eqi.sec_source_reconciliation import Reconciliation, pending_work
from sec_recon_support import (
    AS_OF, DAILY_LOCATOR, DAY, NOW, Q_SCOPE, X, Clock, connection, forbid_egress, quarter_fixture,
)

KEEP = b"1234567|Example|S-1|20260130|edgar/data/1234567/0000000000-26-000001.txt\n"
REMOVE = b"1234567|Example|4|20260130|edgar/data/1234567/0000000000-26-000002.txt\n"
ADDED = b"1234567|Example|N-PX|20260331|edgar/data/1234567/0000000000-26-000003.txt\n"
CHANGED = REMOVE.replace(b"|4|", b"|4/A|")


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    forbid_egress(monkeypatch)


def _pin(recon: Reconciliation, name: str, rows: tuple[bytes, ...], received: datetime) -> QuarterPin:
    receipt = recon.observe_quarter(Step(name, name), Q_SCOPE, AS_OF, quarter_fixture(rows, name, received))
    final, sha = receipt.data["final_receipt"], receipt.data["sha"]
    assert isinstance(final, int) and isinstance(sha, str)
    return QuarterPin(Q_SCOPE, sha, final)


def _seed(db: sqlite3.Connection, recon: Reconciliation) -> QuarterHead:
    before = _pin(recon, "before", (KEEP, REMOVE), NOW)
    receipt = recon.compare_quarter(Step("seed", "seed"), before, None)
    assert (receipt.result, receipt.data["removed"], receipt.data["added"]) == ("verified", 0, 2)
    head = quarter_head(db, Q_SCOPE)
    assert head is not None
    return head


def test_seed_duplicate_candidate_and_nonempty_to_empty_guard(tmp_path: Path) -> None:
    with connection(tmp_path / "baseline.sqlite") as db:
        recon = Reconciliation(db, Clock())
        base = _seed(db, recon)
        same = _pin(recon, "same", (KEEP, REMOVE), NOW + timedelta(seconds=1))
        assert recon.compare_quarter(Step("noop", "noop"), same, base).result == "unchanged"
        assert quarter_head(db, Q_SCOPE) == base and quarter_deltas(db, "noop") == ()
        empty = _pin(recon, "empty", (), NOW + timedelta(seconds=1))
        refused = recon.compare_quarter(Step("blocked", "blocked"), empty, base)
        assert refused.reason == "empty_replacement_requires_review"
        assert quarter_head(db, Q_SCOPE) == base and quarter_deltas(db, "blocked") == ()
        assert db.execute("SELECT member_count FROM main.sec_recon_objects WHERE raw_sha=?", (empty.sha,)).fetchone() == (0,)


def test_invalid_incomplete_older_and_wrong_scope_cannot_move_head(tmp_path: Path) -> None:
    with connection(tmp_path / "invalid.sqlite") as db:
        recon = Reconciliation(db, Clock())
        base = _seed(db, recon)
        old = _pin(recon, "earlier", (KEEP,), NOW - timedelta(seconds=1))
        assert recon.compare_quarter(Step("old", "old"), old, base).reason == "candidate_older"
        incomplete = recon.observe_quarter(
            Step("partial", "partial", limit=1), Q_SCOPE, AS_OF,
            quarter_fixture((KEEP, ADDED), "partial", NOW + timedelta(seconds=1)),
        )
        invalid_pin = QuarterPin(Q_SCOPE, str(incomplete.data["sha"]), incomplete.id)
        assert recon.compare_quarter(Step("bad", "bad"), invalid_pin, base).reason == "candidate_unverified"
        valid = _pin(recon, "valid", (KEEP,), NOW + timedelta(seconds=1))
        wrong = replace(base, pin=replace(base.pin, scope="quarterly:2025:Q4"))
        assert recon.compare_quarter(Step("wrong", "wrong"), valid, wrong).reason == "quarter_scope_mismatch"
        assert recon.compare_quarter(Step("none", "none"), valid, None).reason == "stale_baseline"
        assert quarter_head(db, Q_SCOPE) == base


def test_competing_batches_stale_replay_and_keyed_metadata_delta(tmp_path: Path) -> None:
    with connection(tmp_path / "competing.sqlite") as db:
        recon = Reconciliation(db, Clock())
        head = _seed(db, recon)
        later = NOW + timedelta(seconds=1)
        first = _pin(recon, "change", (KEEP, CHANGED), later)
        second = _pin(recon, "remove", (KEEP, ADDED), later)
        blocked_step = Step("contest", "stage", limit=1)
        assert recon.compare_quarter(blocked_step, second, head).frontier == 1
        assert quarter_deltas(db, "contest") == ()
        winner = Step("winner", "winner")
        result = recon.compare_quarter(winner, first, head)
        assert (result.data["changed"], result.data["unchanged"]) == (1, 1)
        delta, = quarter_deltas(db, "winner")
        assert (delta.change, delta.accession, delta.old_sha, delta.new_sha) == (
            "metadata_changed", X, head.pin.sha, first.sha,
        )
        active = quarter_head(db, Q_SCOPE)
        assert active is not None and active.pin == first
        stale = recon.compare_quarter(Step("contest", "stale", 1), second, head)
        assert (stale.reason, stale.frontier) == ("stale_baseline", 1)
        assert quarter_deltas(db, "contest") == ()
        assert recon.compare_quarter(Step("newer", "newer"), second, active).result == "verified"
        assert recon.compare_quarter(winner, first, head) == result
        now = quarter_head(db, Q_SCOPE)
        assert now is not None and now.pin == second
        assert {d.change for d in quarter_deltas(db, "newer")} == {"added", "removed_from_quarter_revision"}
        assert any(w.accession == X for w in pending_work(db))


def test_quarter_finalization_fault_rolls_back_head_receipt_and_last_delta_batch(tmp_path: Path) -> None:
    path = tmp_path / "pac-fault.sqlite"
    final = Step("compare", "final", 1)
    with connection(path) as db:
        recon = Reconciliation(db, Clock())
        base = _seed(db, recon)
        candidate = _pin(recon, "changed", (CHANGED, ADDED), NOW + timedelta(minutes=1))
        assert recon.compare_quarter(Step("compare", "prefix", limit=1), candidate, base).frontier == 1
        assert db.execute("SELECT change FROM main.sec_recon_quarter_delta WHERE comparison_id='compare'").fetchall() == [
            ("removed_from_quarter_revision",),
        ]
        trace: list[str] = []

        def deny_head(action: int, table: str | None, _col: str | None, _schema: str | None, _t: str | None) -> int:
            if action == sqlite3.SQLITE_UPDATE and table == "sec_recon_quarter_head":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        db.set_trace_callback(trace.append)
        db.set_authorizer(deny_head)
        with pytest.raises(sqlite3.DatabaseError, match="prohibited|authorized"):
            recon.compare_quarter(final, candidate, base)
        assert any("INSERT INTO main.sec_recon_receipts" in sql for sql in trace)
        assert not db.in_transaction
    with connection(path) as reader:
        assert quarter_head(reader, Q_SCOPE) == base and quarter_deltas(reader, "compare") == ()
        assert reader.execute("SELECT frontier FROM main.sec_recon_runs WHERE run_id='compare'").fetchone() == (1,)
        assert reader.execute("SELECT ordinal FROM main.sec_recon_quarter_delta WHERE comparison_id='compare'").fetchall() == [(1,)]
        assert reader.execute(
            "SELECT id FROM main.sec_recon_receipts WHERE run_id='compare' AND (final=1 OR attempt_id='final')",
        ).fetchall() == []
    clock = Clock(NOW + timedelta(hours=3))
    with connection(path) as db:
        recon = Reconciliation(db, clock)
        result = recon.compare_quarter(final, candidate, base)
        clock.now += timedelta(hours=1)
        assert recon.compare_quarter(final, candidate, base) == result
        assert (result.frontier, result.data["added"], result.data["removed"], result.data["changed"]) == (3, 1, 1, 1)
    with connection(path) as reader, connection(tmp_path / "uninterrupted.sqlite") as other:
        recon = Reconciliation(other, Clock())
        normal_base = _seed(other, recon)
        normal_candidate = _pin(recon, "changed", (CHANGED, ADDED), NOW + timedelta(minutes=1))
        assert recon.compare_quarter(Step("compare", "one"), normal_candidate, normal_base).result == "verified"
        assert quarter_deltas(reader, "compare") == quarter_deltas(other, "compare")
        recovered = quarter_head(reader, Q_SCOPE)
        assert recovered is not None and recovered.pin == candidate


def _instructions(db: sqlite3.Connection, call: Callable[[], Receipt], frontier: int) -> int:
    callbacks = 0

    def count() -> int:
        nonlocal callbacks
        callbacks += 1
        return 0

    db.set_progress_handler(count, 100)
    try:
        assert call().frontier == frontier
    finally:
        db.set_progress_handler(None, 0)
    return callbacks * 100


def test_one_key_projection_daily_and_comparison_sql_is_bounded(tmp_path: Path) -> None:
    evidence: dict[int, dict[str, int]] = {}
    for n in (201, 2_001):
        with connection(tmp_path / f"scaling-{n}.sqlite") as db:
            recon = Reconciliation(db, Clock())
            rows = tuple(
                f"1234567|Example|4|20260130|edgar/data/1234567/0000000000-26-{i:06}.txt\n".encode()
                for i in range(n)
            )
            original = quarter_fixture(rows, "original")
            assert original.raw is not None
            raw = original.raw.replace(b"Master Index", b"Daily Index")
            a = AccessionInventory(db).ingest_master_index(
                raw, scope=DAY, locator=DAILY_LOCATOR, received_at=NOW,
                transport=TransportVerdict.VERIFIED, declared_size=len(raw),
            )
            assert a.sha256 is not None and a.status == "complete"
            daily = DailyPin(DAY, a.sha256, "edgar-daily-master-v1", 1)
            assert recon.project_daily(Step("daily", "d-prefix", 0, n-2), daily).frontier == n-2
            dvm = _instructions(db, lambda: recon.project_daily(Step("daily", "d-one", n-2, 1), daily), n-1)
            dfinal = _instructions(db, lambda: recon.project_daily(Step("daily", "d-final", n-1, 1), daily), n)
            assert recon.observe_quarter(Step("object", "prefix", 0, n-3), Q_SCOPE, AS_OF, original).frontier == n-3
            projection = _instructions(db, lambda: recon.observe_quarter(
                Step("object", "one", n-3, 1), Q_SCOPE, AS_OF, original,
            ), n-2)
            reopened = Reconciliation(db, Clock())
            cold = _instructions(db, lambda: reopened.observe_quarter(
                Step("object", "cold", n-2, 1), Q_SCOPE, AS_OF, original,
            ), n-1)
            qfinal = _instructions(db, lambda: reopened.observe_quarter(
                Step("object", "q-final", n-1, 1), Q_SCOPE, AS_OF, original,
            ), n)
            seed = _pin(reopened, "baseline", rows, NOW)
            assert reopened.compare_quarter(Step("seed", "seed"), seed, None).result == "verified"
            base = quarter_head(db, Q_SCOPE)
            assert base is not None
            new = _pin(reopened, "candidate", tuple(row.replace(b"|4|", b"|4/A|") for row in rows),
                       NOW + timedelta(seconds=1))
            first = _instructions(db, lambda: reopened.compare_quarter(Step("pac", "first", 0, 1), new, base), 1)
            assert reopened.compare_quarter(Step("pac", "bulk", 1, n-3), new, base).frontier == n-2
            later = _instructions(db, lambda: reopened.compare_quarter(Step("pac", "later", n-2, 1), new, base), n-1)
            pfinal = _instructions(db, lambda: reopened.compare_quarter(Step("pac", "final", n-1, 1), new, base), n)
            evidence[n] = {"daily": dvm, "projection": projection, "pac_first": first, "pac_later": later,
                           "projection_cold": cold, "projection_final": qfinal, "daily_final": dfinal, "pac_final": pfinal}
    print("sqlite_vm_steps", json.dumps(evidence, sort_keys=True))
    warm = ("daily", "projection", "pac_first", "pac_later")
    assert {name: evidence[2_001][name] for name in warm if evidence[2_001][name] > 2_500} == {}


@pytest.mark.parametrize("target", ["projection", "pac"])
def test_external_commit_invalidates_warm_prefix_proof(tmp_path: Path, target: str) -> None:
    path = tmp_path / f"external-{target}.sqlite"
    with connection(path) as db:
        recon = Reconciliation(db, Clock())
        if target == "projection":
            delivery = quarter_fixture((KEEP, CHANGED, ADDED), "object")
            assert recon.observe_quarter(Step("run", "p1", 0, 2), Q_SCOPE, AS_OF, delivery).frontier == 2
            table, where = "sec_recon_members", "family='quarterly' AND ordinal=1"

            def resume() -> Receipt:
                return recon.observe_quarter(Step("run", "p2", 2, 1), Q_SCOPE, AS_OF, delivery)
        else:
            base = _seed(db, recon)
            candidate = _pin(recon, "after", (CHANGED, ADDED), NOW + timedelta(seconds=1))
            assert recon.compare_quarter(Step("run", "p1", 0, 2), candidate, base).frontier == 2
            table, where = "sec_recon_quarter_delta", "comparison_id='run' AND ordinal=1"

            def resume() -> Receipt:
                return recon.compare_quarter(Step("run", "p2", 2, 1), candidate, base)

        with connection(path) as external:
            external.execute(f"DELETE FROM main.{table} WHERE {where}")
            external.commit()
        with pytest.raises(sqlite3.DatabaseError, match="prefix"):
            resume()
        assert db.execute("SELECT frontier FROM main.sec_recon_runs WHERE run_id='run'").fetchone() == (2,)
        assert db.execute("SELECT id FROM main.sec_recon_receipts WHERE attempt_id='p2'").fetchall() == []


def test_pac_refuses_same_count_reordering_of_source_ordinals(tmp_path: Path) -> None:
    path = tmp_path / "pac-ordinal-fault"
    with connection(path) as db:
        pin = _pin(Reconciliation(db, Clock()), "source", (KEEP, REMOVE), NOW)
        for old, new in ((1, 3), (2, 1), (3, 2)):
            db.execute("UPDATE main.sec_recon_members SET ordinal=? WHERE raw_sha=? AND ordinal=?", (new, pin.sha, old))
        db.commit()
    with connection(path) as db:
        with pytest.raises(sqlite3.DatabaseError, match="membership"):
            Reconciliation(db, Clock()).compare_quarter(Step("seed", "seed"), pin, None)
        assert quarter_head(db, Q_SCOPE) is None
        assert db.execute("SELECT id FROM main.sec_recon_receipts WHERE kind='pac'").fetchall() == []
