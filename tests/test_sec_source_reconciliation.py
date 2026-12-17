from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
import sqlite3

import pytest

from eqi.sec_recon_receipts import Step
from eqi.sec_source_reconciliation import Reconciliation, pending_work
from sec_recon_support import CIK, PAGE, PAGE_TWO, X, Y, Z, Clock, FixtureTransport, connection, forbid_egress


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
