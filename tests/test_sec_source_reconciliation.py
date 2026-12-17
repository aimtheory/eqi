from dataclasses import replace
from datetime import timedelta
import hashlib
import json
from pathlib import Path
import sqlite3

import pytest

from eqi.sec_accession_inventory import AccessionInventory
from eqi.sec_recon_daily import DailyPin
from eqi.sec_recon_pac import QuarterPin, quarter_deltas, quarter_head
from eqi.sec_recon_receipts import Step
from eqi.sec_source_reconciliation import Reconciliation, pending_work
from sec_recon_support import (
    AS_OF, CIK, DAY, FIXTURES, NOW, PAGE, PAGE_TWO, Q_SCOPE, X, Y, Z, Clock, FixtureTransport,
    connection, daily_fixture, forbid_egress, legacy_rows, overlap_atom, quarter_fixture, seed_legacy,
)


def test_partial_page_projection_stays_invisible_across_receipt_fault_and_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    forbid_egress(monkeypatch)
    path = tmp_path / "fault.sqlite"
    transport = FixtureTransport()
    root, page = transport.take("root", "root"), transport.take("page", "page")
    assert root.raw is not None and page.raw is not None
    root_json = json.loads(root.raw)
    slots = root_json["filings"]["files"]
    slots[0]["filingCount"] = 2
    slots.append({**slots[0], "filingCount": 1, "name": PAGE_TWO})
    page_json = json.loads(page.raw)
    page_json["accessionNumber"].append(Z)
    for column in ("filingDate", "form", "primaryDocument"):
        page_json[column].append(page_json[column][0])
    root_raw, page_raw = json.dumps(root_json).encode(), json.dumps(page_json).encode()
    root = replace(root, raw=root_raw, declared_size=len(root_raw))
    page = replace(page, raw=page_raw, declared_size=len(page_raw))
    clock = Clock()
    final = Step("sweep", "final-page-attempt", 1, 1)
    with connection(path) as db:
        db.row_factory = sqlite3.Row
        recon = Reconciliation(db, clock)
        assert recon.submissions_root(Step("sweep", "root"), CIK, root).result == "root_validated"
        assert [item.accession for item in pending_work(db)] == [X]
        assert recon.submissions_page(Step("sweep", "page-first", limit=1), PAGE, page).frontier == 1
        with connection(path) as reader:
            assert reader.execute(
                "SELECT accession FROM main.sec_recon_members WHERE family='page'",
            ).fetchall() == [(Y,)]
            assert reader.execute("SELECT accession FROM main.sec_recon_work WHERE accession=?", (Y,)).fetchall() == [(Y,)]
            assert reader.execute("SELECT frontier,status FROM main.sec_recon_pages WHERE descriptor_name=?", (PAGE,)).fetchone() == (1, "partial")
            assert [item.accession for item in pending_work(reader)] == [X]
            assert reader.execute("SELECT id FROM main.sec_recon_receipts WHERE family='page' AND final=1").fetchall() == []
        writes: list[str] = []

        def authorize(action: int, table: str | None, _column: str | None,
                      _schema: str | None, _trigger: str | None) -> int:
            return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_INSERT and table == "sec_recon_receipts" else sqlite3.SQLITE_OK

        db.set_trace_callback(writes.append)
        db.set_authorizer(authorize)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            recon.submissions_page(final, PAGE, page)
        assert not db.in_transaction
        assert all(any(target in line for line in writes) for target in (
            "INSERT INTO main.sec_recon_members", "INSERT INTO main.sec_recon_work",
            "INSERT INTO main.sec_recon_runs", "UPDATE main.sec_recon_pages",
        ))
    with connection(path) as reader:
        assert [item.accession for item in pending_work(reader)] == [X]
        assert reader.execute("SELECT accession FROM main.sec_recon_members WHERE family='page'").fetchall() == [(Y,)]
        assert reader.execute("SELECT frontier FROM main.sec_recon_pages WHERE descriptor_name=?", (PAGE,)).fetchone() == (1,)
        assert reader.execute(
            "SELECT id FROM main.sec_recon_receipts WHERE (family='page' AND final=1) OR attempt_id=?",
            (final.attempt_id,),
        ).fetchall() == []
    clock.now += timedelta(hours=1)
    with connection(path) as db:
        db.row_factory = sqlite3.Row
        recon = Reconciliation(db, clock)
        receipt = recon.submissions_page(final, PAGE, page)
        assert (receipt.result, receipt.frontier, receipt.data["newly_eligible"]) == ("verified", 2, 2)
        clock.now += timedelta(hours=1)
        assert recon.submissions_page(final, PAGE, page) == receipt
        assert db.row_factory is sqlite3.Row
    with connection(path) as reader:
        actual = {item.accession: item.first_observed for item in pending_work(reader)}
        assert actual == {X: root.received_at.isoformat(), Y: page.received_at.isoformat(), Z: page.received_at.isoformat()}
        assert reader.execute(
            "SELECT descriptor_name,frontier,status FROM main.sec_recon_pages ORDER BY descriptor_name",
        ).fetchall() == [(PAGE, 2, "verified"), (PAGE_TWO, 0, "pending")]
        assert reader.execute("SELECT COUNT(*) FROM main.sec_recon_work").fetchone() == (3,)
        assert reader.execute("SELECT COUNT(*) FROM main.sec_recon_members WHERE family='page'").fetchone() == (2,)
        assert reader.execute("SELECT COUNT(*) FROM main.sec_recon_receipts WHERE family='page' AND final=1").fetchone() == (1,)
        assert reader.execute("SELECT COUNT(*) FROM main.sec_recon_receipts WHERE attempt_id=?", (final.attempt_id,)).fetchone() == (1,)
        assert reader.execute("SELECT id FROM main.sec_recon_receipts WHERE kind='sweep'").fetchall() == []
        assert reader.execute("SELECT state FROM main.sec_recon_runs WHERE run_id='sweep'").fetchone() == ("blocked",)
    assert transport.trace == [("root", "root-one"), ("page", "page-one")]
    print("visibility_fault", json.dumps({
        "rollback_frontier": 1, "rollback_eligible": [X], "verified_frontier": receipt.frontier,
        "eligible_observations": actual, "page_final_receipt": receipt.data["final_receipt"],
        "root_complete": False, "requests": transport.trace,
    }, sort_keys=True))


def test_root_page_gap_then_pac_reconcile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    forbid_egress(monkeypatch)
    path = tmp_path / "combined.sqlite"
    fixture = FixtureTransport()
    root, missing = fixture.take("root", "root"), fixture.take("page-missing", "missing")
    with connection(path) as db:
        db.row_factory = sqlite3.Row
        seed_legacy(path, db)
        original = legacy_rows(db)
        assert len(original[0]) == len(original[2]) == len(original[3]) == 1
        inventory = AccessionInventory(db)
        partial = daily_fixture(inventory, 1)
        assert partial.sha256 is not None and partial.status == "partial"
        recon = Reconciliation(db, Clock())
        a_pin = DailyPin(DAY, partial.sha256, "edgar-daily-master-v1", 1)
        assert recon.project_daily(Step("daily", "a-prefix"), a_pin).reason == "daily_incomplete"
        complete = daily_fixture(inventory, 5_000)
        assert daily_fixture(inventory, 5_000) == complete
        assert recon.project_daily(Step("daily", "a-complete"), replace(a_pin, receipt_id=2)).frontier == 3
        assert recon.observe_atom(Step("atom", "atom"), 3, overlap_atom()).data["duplicates"] == 1
        assert recon.submissions_root(Step("sweep", "root"), CIK, root).result == "root_validated"
        gap = recon.submissions_page(Step("sweep", "page-missing"), PAGE, missing)
        assert (gap.data["page_attempts"], gap.data["verified_pages"], gap.data["unresolved_pages"]) == (1, 0, 1)
        assert Y not in {item.accession for item in pending_work(db)}
        assert not db.execute("SELECT id FROM main.sec_recon_receipts WHERE kind='sweep'").fetchall()
    page, reread = fixture.take("page-retry", "page"), fixture.take("root-reread", "reread")
    close_step = Step("sweep", "root-close")
    with connection(path) as db:
        recon = Reconciliation(db, Clock())
        assert recon.submissions_page(Step("sweep", "page-retry"), PAGE, page).result == "verified"
        closed = recon.submissions_reread(close_step, reread)
        assert (closed.result, closed.data["page_attempts"], closed.data["verified_pages"],
                closed.data["unresolved_pages"], closed.data["distinct_accessions"]) == ("verified", 2, 1, 0, 2)
        reread_evidence = closed.data["reread"]
        assert isinstance(reread_evidence, dict) and reread_evidence["observation"] == reread.observation_id
        manifest = closed.data["manifest"]
        assert isinstance(manifest, list) and len(manifest) == 1 and isinstance(manifest[0], list)
        assert page.raw is not None and manifest[0][4] == hashlib.sha256(page.raw).hexdigest()
        assert db.execute("SELECT raw_sha,observation FROM main.sec_recon_pages").fetchone() == (
            manifest[0][4], page.observation_id,
        )
        child_ids = json.dumps(closed.data["child_receipts"])
        assert db.execute(
            """SELECT DISTINCT m.accession FROM main.sec_recon_members m JOIN main.sec_recon_receipts r
            USING (family,scope,raw_sha) WHERE r.id IN (SELECT value FROM json_each(?)) ORDER BY 1""",
            (child_ids,),
        ).fetchall() == [(Y,), (X,)]
    rows = (FIXTURES / "master_idx_sample.txt").read_bytes().splitlines(keepends=True)
    keep = next(row for row in rows if b"0000000000-26-000001.txt" in row)
    remove = next(row for row in rows if X.encode() in row)
    comparison = Step("compare", "pac-final")
    with connection(path) as db:
        recon = Reconciliation(db, Clock(NOW + timedelta(days=1)))
        assert recon.submissions_reread(close_step, reread) == closed
        pinned = []
        for id_, revisions, moment in (("quarter-old", (keep, remove), NOW),
                                       ("quarter-new", (keep,), NOW + timedelta(hours=1))):
            result = recon.observe_quarter(Step(id_, id_), Q_SCOPE, AS_OF, quarter_fixture(revisions, id_, moment))
            sha, projection = result.data["sha"], result.data["final_receipt"]
            assert isinstance(sha, str) and isinstance(projection, int)
            pinned.append(QuarterPin(Q_SCOPE, sha, projection))
        before, after = pinned
        assert recon.compare_quarter(Step("seed", "seed"), before, None).result == "verified"
        baseline = quarter_head(db, Q_SCOPE)
        assert baseline is not None and baseline.pin == before
        pac = recon.compare_quarter(comparison, after, baseline)
        assert (pac.data["removed"], pac.data["unchanged"], pac.data["added"], pac.data["changed"]) == (1, 1, 0, 0)
    with connection(path) as reader:
        head = quarter_head(reader, Q_SCOPE)
        assert head is not None and head.pin == after
        assert [(d.accession, d.change) for d in quarter_deltas(reader, "compare")] == [(X, "removed_from_quarter_revision")]
        overlap = reader.execute(
            "SELECT DISTINCT family,cik,role FROM main.sec_recon_members WHERE accession=? ORDER BY 1,2,3", (X,),
        ).fetchall()
        assert overlap == [("atom", CIK, "atom_issuer"), ("atom", "0007654321", "atom_filed_by"),
                           ("daily", CIK, "index_filer"), ("quarterly", CIK, "index_filer"),
                           ("recent", CIK, "submissions_subject")]
        assert reader.execute("SELECT accession FROM main.sec_recon_members WHERE family='page' AND role='submissions_subject'").fetchall() == [(Y,)]
        assert {item.accession for item in pending_work(reader)} >= {X, Y}
        assert reader.execute("SELECT COUNT(*) FROM main.sec_recon_work WHERE accession IN (?,?)", (X, Y)).fetchone() == (2,)
        assert legacy_rows(reader) == original
        assert Reconciliation(reader, Clock()).compare_quarter(comparison, after, baseline) == pac
        assert quarter_head(reader, Q_SCOPE) == head
    assert fixture.trace == [("root", "root-one"), ("page-missing", None),
                             ("page-retry", "page-one"), ("root-reread", "root-reread-one")]
    print("root_page_pac", json.dumps({
        "missing_page_attempts": 1, "final_page_attempts": 2, "verified_pages": 1, "union": [X, Y],
        "source_role_edges": overlap, "before": before.sha, "after": after.sha, "legacy_equal": True,
        "delta": {key: pac.data[key] for key in ("removed", "unchanged", "added", "changed")},
        "requests": fixture.trace,
    }, sort_keys=True))
