from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
import sqlite3

import pytest

from eqi.sec_recon_inputs import Rejected
from eqi.sec_recon_receipts import Step
from eqi.sec_source_reconciliation import Reconciliation, pending_work
from sec_recon_support import (
    CHILD_FAULTS, CIK, PAGE, PAGE_TWO, X, Y, Z, Clock, FixtureTransport, connection, forbid_egress,
    forge_membership_copy, other_subject,
)


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    forbid_egress(monkeypatch)


def test_malformed_unbound_page_can_retry_on_same_sweep_and_closes(tmp_path: Path) -> None:
    transport = FixtureTransport()
    path = tmp_path / "retry.sqlite"
    root = transport.take("root", "root")
    page = transport.take("page-one", "page")
    reread = transport.take("reread", "reread")
    malformed = replace(page, observation_id="malformed", raw=b'{"form":[]}', declared_size=11)
    failure = Step("run", "malformed")
    with connection(path) as db:
        recon = Reconciliation(db, Clock())
        recon.submissions_root(Step("run", "root"), CIK, root)
        bad = recon.submissions_page(failure, PAGE, malformed)
        assert (bad.result, bad.reason, bad.data["page_attempts"], bad.data["verified_pages"]) == (
            "blocked", "column_shape", 1, 0,
        )
        assert db.execute("SELECT raw_sha FROM main.sec_recon_pages").fetchall() == [(None,)]
        assert [item.accession for item in pending_work(db)] == [X]
        with pytest.raises(Rejected, match="attempt_conflict"):
            recon.submissions_page(failure, PAGE, page)
    with connection(path) as db:
        recon = Reconciliation(db, Clock())
        good = recon.submissions_page(Step("run", "page"), PAGE, page)
        assert (good.result, good.data["page_attempts"], good.data["verified_pages"]) == ("verified", 2, 1)
        assert recon.submissions_page(failure, PAGE, malformed) == bad
        done = recon.submissions_reread(Step("run", "reread"), reread)
        assert (done.result, done.data["distinct_accessions"], done.data["unresolved_pages"]) == (
            "verified", 2, 0,
        )
        assert recon.submissions_reread(Step("run", "reread"), reread) == done
        assert {item.accession for item in pending_work(db)} == {X, Y}
    assert transport.trace == [("root", "root-one"), ("page-one", "page-one"), ("reread", "root-reread-one")]


@pytest.mark.parametrize("change", ["page", "reread"])
def test_changed_pinned_input_requires_new_sweep_without_rewriting_child_evidence(
    tmp_path: Path, change: str,
) -> None:
    transport = FixtureTransport()
    root = transport.take("root", "root")
    page = transport.take("page", "page")
    reread = transport.take("reread", "reread")
    assert page.raw is not None and reread.raw is not None
    changed_page = replace(page, observation_id="page-new", raw=page.raw.replace(b"votes", b"other"))
    changed_reread = replace(reread, observation_id="reread-new", raw=reread.raw.replace(b"issuer", b"filing"))
    with connection(tmp_path / "new-sweep.sqlite") as db:
        recon = Reconciliation(db, Clock())
        recon.submissions_root(Step("old", "root"), CIK, root)
        recon.submissions_page(Step("old", "page"), PAGE, page)
        if change == "page":
            refused = recon.submissions_page(Step("old", "page-change", 1), PAGE, changed_page)
            assert refused.reason == "page_changed"
        else:
            refused = recon.submissions_reread(Step("old", "reread-change"), changed_reread)
            assert refused.reason == "root_changed"
        assert recon.submissions_reread(Step("old", "reread"), reread).result == "blocked"
        assert {item.accession for item in pending_work(db)} == {X, Y}
        assert db.execute("SELECT COUNT(*) FROM main.sec_recon_receipts WHERE kind='sweep'").fetchone() == (0,)
        recon.submissions_root(Step("new", "new-root"), CIK, replace(root, observation_id="root-new-sweep"))
        recon.submissions_page(Step("new", "new-page"), PAGE, changed_page)
        assert recon.submissions_reread(Step("new", "new-reread"), replace(reread, observation_id="reread-new-sweep")).result == "verified"
        sha = db.execute("SELECT sweep_id,raw_sha FROM main.sec_recon_pages ORDER BY sweep_id").fetchall()
        assert len(sha) == 2 and sha[0][1] != sha[1][1]


def test_zero_slots_still_require_separately_supplied_later_reread(tmp_path: Path) -> None:
    transport = FixtureTransport()
    root, reread = transport.take("root", "root"), transport.take("reread", "reread")
    assert root.raw
    value = json.loads(root.raw)
    value["filings"]["files"] = []
    raw = json.dumps(value).encode()
    root = replace(root, raw=raw, declared_size=len(raw))
    reread = replace(reread, raw=raw, declared_size=len(raw))
    with connection(tmp_path / "zero.sqlite") as db:
        recon = Reconciliation(db, Clock())
        assert recon.submissions_root(Step("zero", "root"), CIK, root).result == "root_validated"
        assert recon.submissions_reread(Step("zero", "same"), root).reason == "reread_not_new"
        assert recon.submissions_reread(Step("zero", "later"), reread).result == "verified"


@pytest.mark.parametrize("conflict", [False, True], ids=["identical-overlap", "conflicting-overlap"])
def test_page_overlap_preserves_both_edges_but_only_conflict_free_union_can_close(
    tmp_path: Path, conflict: bool,
) -> None:
    delivery = FixtureTransport()
    root, old, reread = (delivery.take(key, key) for key in ("root", "page", "reread"))
    assert root.raw is not None and old.raw is not None
    value = json.loads(root.raw)
    files = value["filings"]["files"]
    files.append({**files[0], "name": PAGE_TWO})
    root_bytes = json.dumps(value).encode()
    root = replace(root, raw=root_bytes, declared_size=len(root_bytes))
    reread = replace(reread, raw=root_bytes, declared_size=len(root_bytes))
    raw = old.raw.replace(b"N-PX", b"N-PX/A") if conflict else old.raw
    second = replace(old, observation_id="page-two", locator=old.locator.replace(PAGE, PAGE_TWO),
                     raw=raw, declared_size=len(raw))
    with connection(tmp_path / "union.sqlite") as db:
        recon = Reconciliation(db, Clock())
        recon.submissions_root(Step("run", "root"), CIK, root)
        recon.submissions_page(Step("run", "first"), PAGE, old)
        recon.submissions_page(Step("run", "second"), PAGE_TWO, second)
        closed = recon.submissions_reread(Step("run", "close"), reread)
        assert db.execute("SELECT COUNT(*) FROM main.sec_recon_members WHERE accession=?", (Y,)).fetchone() == (2,)
        assert {item.accession for item in pending_work(db)} == {X, Y}
        if conflict:
            assert (closed.result, closed.reason) == ("blocked", "sweep_metadata_conflict")
            assert db.execute("SELECT id FROM main.sec_recon_receipts WHERE kind='sweep'").fetchall() == []
        else:
            assert (closed.result, closed.data["distinct_accessions"]) == ("verified", 2)


def test_reread_never_closes_against_mutated_descriptor_storage(tmp_path: Path) -> None:
    fixture = FixtureTransport()
    root, page, reread = (fixture.take(key, key) for key in ("root", "page", "reread"))
    path = tmp_path / "mutated-descriptor.sqlite"
    with connection(path) as db:
        recon = Reconciliation(db, Clock())
        recon.submissions_root(Step("sweep", "root"), CIK, root)
        assert recon.submissions_page(Step("sweep", "page"), PAGE, page).result == "verified"
        db.execute("UPDATE main.sec_recon_pages SET filing_count=2 WHERE descriptor_name=?", (PAGE,))
        db.commit()
    with connection(path) as db:
        recon = Reconciliation(db, Clock())
        with pytest.raises(sqlite3.DatabaseError, match="descriptor"):
            recon.submissions_reread(Step("sweep", "reread"), reread)
        assert not db.execute("SELECT id FROM main.sec_recon_receipts WHERE attempt_id='reread'").fetchall()
        assert {item.accession for item in pending_work(db)} == {X}
        assert db.execute("SELECT accession FROM main.sec_recon_members WHERE family='page'").fetchall() == [(Y,)]


def test_whole_changed_malformed_page_cannot_resume_old_sweep(tmp_path: Path) -> None:
    fixture = FixtureTransport()
    root, page, reread = (fixture.take(key, key) for key in ("root", "page", "reread"))
    malformed = replace(page, observation_id="replaced", raw=b"{}", declared_size=2)
    with connection(tmp_path / "changed-malformed.sqlite") as db:
        recon = Reconciliation(db, Clock())
        recon.submissions_root(Step("old", "root"), CIK, root)
        assert recon.submissions_page(Step("old", "good"), PAGE, page).result == "verified"
        failure = recon.submissions_page(Step("old", "changed", 1), PAGE, malformed)
        assert failure.reason == "page_changed"
        assert recon.submissions_reread(Step("old", "reread"), reread).reason == "new_sweep_required"
        assert {item.accession for item in pending_work(db)} == {X, Y}


def test_different_subject_cannot_supersede_a_pinned_root(tmp_path: Path) -> None:
    fixture = FixtureTransport()
    root, page, reread = (fixture.take(key, key) for key in ("root", "page", "reread"))
    assert root.raw is not None
    other_cik = "0002222222"
    raw = root.raw.replace(CIK.encode(), other_cik.encode())
    other = replace(root, observation_id="other-cik", locator=root.locator.replace(CIK, other_cik),
                    raw=raw, declared_size=len(raw))
    with connection(tmp_path / "other-subject.sqlite") as db:
        recon = Reconciliation(db, Clock())
        recon.submissions_root(Step("original", "root"), CIK, root)
        recon.submissions_page(Step("original", "page"), PAGE, page)
        snapshot = "SELECT state,raw_sha,observation,intent,frontier FROM main.sec_recon_runs WHERE run_id='original'"
        before = db.execute(snapshot).fetchone()
        rejected = recon.submissions_root(Step("original", "other"), other_cik, other)
        after = db.execute(snapshot).fetchone()
        closed = recon.submissions_reread(Step("original", "reread"), reread)
        print("cross_subject", rejected.reason, before[0], after[0], closed.result, closed.reason)
        assert after == before and rejected.reason == "root_scope_mismatch"
        assert closed.result == "verified" and closed.data["distinct_accessions"] == 2


@pytest.mark.parametrize("damage", tuple(CHILD_FAULTS))
def test_root_cannot_certify_damaged_durable_child(tmp_path: Path, damage: str) -> None:
    fixture = FixtureTransport()
    root, page, reread = (fixture.take(key, key) for key in ("root", "page", "reread"))
    if damage in ("backdated-clock", "typed-clock"):
        root = replace(root, received_at=reread.received_at + timedelta(minutes=2))
    path = tmp_path / "damaged-child.sqlite"
    with connection(path) as db:
        recon = Reconciliation(db, Clock())
        recon.submissions_root(Step("run", "root"), CIK, root)
        recon.submissions_page(Step("run", "page"), PAGE, page)
        if damage == "page-identity":
            cik, other = other_subject(root)
            assert recon.submissions_root(Step("other", "other-root"), cik, other).result == "root_validated"
            assert Z in {item.accession for item in pending_work(db)}
        db.execute(CHILD_FAULTS[damage])
        if damage in ("page-window", "recent-reread"):
            forge_membership_copy(db, damage.partition("-")[0])
        db.commit()
    with connection(path) as db:
        result = Reconciliation(db, Clock()).submissions_reread(Step("run", "reread"), reread)
        print("damaged_child", damage, root.received_at.isoformat(), reread.received_at.isoformat(),
              result.result, result.reason, result.data.get("distinct_accessions"))
        reason = "reread_not_later" if damage == "typed-clock" else "child_coverage_damaged"
        assert (result.result, result.reason) == ("blocked", reason)
        assert db.execute("SELECT id FROM main.sec_recon_receipts WHERE kind='sweep'").fetchall() == []
        assert db.execute("SELECT state FROM main.sec_recon_runs WHERE run_id='run'").fetchone() == ("blocked",)


def test_changed_valid_page_receipt_accounts_for_coverage_and_replays(tmp_path: Path) -> None:
    fixture = FixtureTransport()
    root, page = (fixture.take(key, key) for key in ("root", "page"))
    assert page.raw is not None
    raw = page.raw.replace(b"N-PX", b"N-PX/A")
    changed = replace(page, observation_id="replacement", raw=raw, declared_size=len(raw))
    path = tmp_path / "replacement-accounting.sqlite"
    step = Step("run", "replacement", 1)
    with connection(path) as db:
        recon = Reconciliation(db, Clock())
        recon.submissions_root(Step("run", "root"), CIK, root)
        recon.submissions_page(Step("run", "page"), PAGE, page)
        pinned = db.execute("SELECT * FROM main.sec_recon_pages").fetchall()
        receipt = recon.submissions_page(step, PAGE, changed)
    with connection(path) as db:
        replay = Reconciliation(db, Clock()).submissions_page(step, PAGE, changed)
        assert replay == receipt and receipt.reason == "page_changed"
        assert db.execute("SELECT * FROM main.sec_recon_pages").fetchall() == pinned
        assert {item.accession for item in pending_work(db)} == {X, Y}
        print("replacement_receipt", sorted(receipt.data))
        assert {name: receipt.data.get(name) for name in (
            "page_attempts", "verified_pages", "unresolved_pages", "transport_failures", "validation_failures",
        )} == {"page_attempts": 2, "verified_pages": 1, "unresolved_pages": 0,
              "transport_failures": 0, "validation_failures": 0}


def test_page_attempt_accounting_does_not_rescan_attempt_history(tmp_path: Path) -> None:
    fixture = FixtureTransport()
    root, missing = (fixture.take(key, key) for key in ("root", "missing"))
    measured = {}
    for n in (201, 2_001):
        path = tmp_path / f"page-attempts-{n}.sqlite"
        with connection(path) as db:
            recon = Reconciliation(db, Clock())
            recon.submissions_root(Step("sweep", "root"), CIK, root)
            for i in range(n):
                recon.submissions_page(Step("sweep", f"miss-{i}"), PAGE, missing)
        with connection(path) as db:
            recon = Reconciliation(db, Clock())
            callbacks = 0

            def count() -> int:
                nonlocal callbacks
                callbacks += 1
                return 0

            db.set_progress_handler(count, 100)
            try:
                result = recon.submissions_page(Step("sweep", "next"), PAGE, missing)
            finally:
                db.set_progress_handler(None, 0)
            assert result.data["page_attempts"] == result.data["transport_failures"] == n + 1
            measured[n] = callbacks * 100
    print("page_accounting_vm_steps", measured)
    assert measured[2_001] <= 2_500
