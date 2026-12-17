"""Pinned submissions slot recovery and manifest closure within the B owner."""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass, replace

from eqi.sec_accession_inventory import _require_write_count
from eqi.sec_recon_inputs import POLICY, Delivery, Rejected, admit, cik10
from eqi.sec_recon_projection import from_decoded, project
from eqi.sec_recon_receipts import Fields, Ledger, Outcome, Step, Value, canonical
from eqi.sec_submissions_inventory import MAX_BYTES, ORIGIN, VERSION, Descriptor, decode_page, decode_root


@dataclass(frozen=True, slots=True)
class Sweep:
    scope: str
    sha: str
    observation: str
    expected: int
    state: str
    intent: str


def _sweep(db: sqlite3.Cursor, run: str) -> Sweep | None:
    row = db.execute(
        """SELECT scope,raw_sha,observation,expected,state,intent FROM main.sec_recon_runs
           WHERE run_id=? AND kind='sweep' AND policy=?""", (run, POLICY),
    ).fetchone()
    if row is None:
        return None
    sweep = Sweep(*row)
    stored = db.execute(
        """SELECT descriptor_name,filing_count,filing_from,filing_to FROM main.sec_recon_pages
           WHERE sweep_id=? AND root_sha=? ORDER BY descriptor_name""", (run, sweep.sha),
    ).fetchall()
    intent = db.execute("SELECT json_extract(?, '$[3]')", (sweep.intent,)).fetchone()[0]
    if len(stored) != sweep.expected or canonical(tuple(stored)) != intent:
        raise sqlite3.DatabaseError("Damaged submissions descriptor set")
    return sweep


def _child(run: str, key: str) -> str:
    return "child:" + canonical((run, key))


def _write(cursor: sqlite3.Cursor) -> None:
    if len(cursor.fetchall()) != 1:
        raise sqlite3.DatabaseError("Submissions expected one row written")
    _require_write_count(cursor, 1, "submissions state")


def _supersede(db: sqlite3.Cursor, run: str, sweep: Sweep) -> None:
    if sweep.state not in ("verified", "superseded"):
        _write(db.execute(
            """UPDATE main.sec_recon_runs SET state='superseded' WHERE run_id=? AND state=?
               RETURNING run_id""", (run, sweep.state),
        ))


def _whole_replacement(delivery: Delivery, locator: str, old_sha: str) -> bool:
    try:
        return admit(delivery, locator, MAX_BYTES).sha != old_sha
    except Rejected:
        return False


def start(ledger: Ledger, step: Step, cik: str, delivery: Delivery, evidence: Fields) -> Outcome:
    db, run = ledger.db, step.run_id
    try:
        cik = cik10(cik, "root_cik")
        root = decode_root(cik, delivery)
    except Rejected as exc:
        ledger.record_observation("recent", f"submissions:{cik}:recent", evidence, accepted=False)
        old = _sweep(db, run)
        if old is not None and old.scope == f"submissions:{cik}" and _whole_replacement(
            delivery, f"{ORIGIN}CIK{cik}.json", old.sha,
        ):
            _supersede(db, run, old)
            return Outcome("blocked", reason="root_changed", data={"validation_reason": exc.reason})
        return Outcome("rejected", reason=exc.reason, data={"expected_pages": None})
    scope = f"submissions:{cik}"
    source = from_decoded("recent", scope + ":recent", root.recent)
    pin = source.source
    ledger.record_observation("recent", pin.scope, evidence, accepted=True)
    descriptors = tuple((d.name, d.count, d.first, d.last) for d in root.descriptors)
    intent = canonical((VERSION, pin.locator, pin.size, descriptors))
    previous = _sweep(db, run)
    if previous is None:
        if db.execute("SELECT 1 FROM main.sec_recon_runs WHERE run_id=?", (run,)).fetchone():
            return Outcome("blocked", reason="run_conflict")
        if step.frontier:
            return Outcome("blocked", reason="frontier_mismatch")
        _write(db.execute(
            """INSERT INTO main.sec_recon_runs
               (run_id,kind,policy,scope,raw_sha,observation,expected,state,intent)
               VALUES (?,'sweep',?,?,?,?,?,'pending',?) RETURNING run_id""",
            (run, POLICY, scope, pin.sha, pin.observation, len(descriptors), intent),
        ))
        _require_write_count(db.executemany(
            """INSERT INTO main.sec_recon_pages
               (sweep_id,root_sha,descriptor_name,filing_count,filing_from,filing_to,status)
               VALUES (?,?,?,?,?,?,'pending')""",
            ((run, pin.sha, *entry) for entry in descriptors),
        ), len(descriptors), "declared submission slots")
    elif previous.sha != pin.sha:
        _supersede(db, run, previous)
        return Outcome("blocked", reason="root_changed", data={"declaring_root": previous.sha, "received_sha": pin.sha})
    elif (previous.scope, previous.observation, previous.intent) != (scope, pin.observation, intent):
        return Outcome("blocked", reason="root_pin_conflict")
    elif previous.state == "superseded":
        return Outcome("blocked", reason="new_sweep_required")
    actual = db.execute(
        """SELECT descriptor_name,filing_count,filing_from,filing_to FROM main.sec_recon_pages
           WHERE sweep_id=? AND root_sha=? ORDER BY descriptor_name""", (run, pin.sha),
    ).fetchall()
    if tuple(actual) != descriptors:
        raise sqlite3.DatabaseError("Damaged submissions descriptor set")
    context = {"sweep_id": run, "declaring_root": pin.sha}
    result = project(ledger, replace(step, run_id=_child(run, "recent")), replace(source, context=context))
    if result.result == "verified" and (previous is None or previous.state == "pending"):
        _write(db.execute(
            """UPDATE main.sec_recon_runs SET state='blocked' WHERE run_id=? AND state='pending'
               RETURNING run_id""", (run,),
        ))
    return Outcome("root_validated" if result.result == "verified" else result.result,
                   result.frontier, result.reason, {**result.data, "expected_pages": len(descriptors)})


def _counts(ledger: Ledger, run: str, failure: str | None = None, *, current: bool = False) -> Fields:
    total, attempted, verified, pending, blocked, partial = ledger.db.execute(
        """SELECT COUNT(*),COUNT(last_attempt),COALESCE(SUM(status='verified'),0),
           COALESCE(SUM(status='pending'),0),COALESCE(SUM(status='blocked'),0),COALESCE(SUM(status='partial'),0)
           FROM main.sec_recon_pages WHERE sweep_id=?""", (run,),
    ).fetchone()
    attempts, transport, validation = ledger.page_attempts(run)
    return {
        "expected_pages": total, "attempted_slots": attempted, "verified_pages": verified,
        "pending_pages": pending, "blocked_pages": blocked, "partial_pages": partial,
        "unresolved_pages": total - verified, "page_attempts": attempts + current,
        "transport_failures": transport + (failure == "transport"),
        "validation_failures": validation + (failure == "validation"),
        "failure_class": failure,
    }


def page(ledger: Ledger, step: Step, name: str, delivery: Delivery, evidence: Fields) -> Outcome:
    db, run = ledger.db, step.run_id
    sweep = _sweep(db, run)
    if sweep is None or sweep.state == "superseded":
        return Outcome("blocked", reason="new_sweep_required")
    row = db.execute(
        """SELECT filing_count,filing_from,filing_to,raw_sha,observation,frontier,status
           FROM main.sec_recon_pages WHERE sweep_id=? AND descriptor_name=? AND root_sha=?""",
        (run, name, sweep.sha),
    ).fetchone()
    if row is None:
        return Outcome("blocked", reason="undeclared_page")
    count, first, last, sha, observation, frontier, status = row
    scope = f"{sweep.scope}:page:{name}"
    try:
        decoded = decode_page(sweep.scope.removeprefix("submissions:"), Descriptor(name, count, first, last), delivery)
    except Rejected as exc:
        ledger.record_observation("page", scope, evidence, accepted=False)
        if sha is not None and _whole_replacement(delivery, ORIGIN + name, sha):
            _supersede(db, run, sweep)
            return Outcome("blocked", frontier, "page_changed", {
                **_counts(ledger, run, "validation", current=True), "validation_reason": exc.reason,
            })
        _write(db.execute(
            """UPDATE main.sec_recon_pages SET last_attempt=?,status=?
               WHERE sweep_id=? AND descriptor_name=? RETURNING descriptor_name""",
            (step.attempt_id, "blocked" if sha is None else status, run, name),
        ))
        channel = "transport" if delivery.raw is None or exc.reason.startswith("http_") or exc.reason in {
            "transport_unverified", "size_mismatch", "missing", "timeout", "transport_error",
        } else "validation"
        return Outcome("blocked", frontier, exc.reason, _counts(ledger, run, channel, current=True))
    candidate = from_decoded("page", scope, decoded)
    pin = candidate.source
    ledger.record_observation("page", scope, evidence, accepted=True)
    if sha is not None and sha != pin.sha:
        _supersede(db, run, sweep)
        return Outcome("blocked", frontier, "page_changed", {"declaring_root": sweep.sha, "pinned_sha": sha})
    if observation is not None and observation != pin.observation:
        return Outcome("blocked", frontier, "page_pin_conflict")
    if frontier != step.frontier:
        return Outcome("blocked", frontier, "frontier_mismatch")
    child = _child(run, name)

    def advance(new: int, state: str) -> None:
        _write(db.execute(
            """UPDATE main.sec_recon_pages SET raw_sha=?,observation=?,projection_run=?,frontier=?,status=?,last_attempt=?
               WHERE sweep_id=? AND descriptor_name=? AND root_sha=? AND frontier=? RETURNING descriptor_name""",
            (pin.sha, pin.observation, child, new, state, step.attempt_id, run, name, sweep.sha, frontier),
        ))

    context = {"sweep_id": run, "declaring_root": sweep.sha, "descriptor": name,
               "descriptor_count": count, "descriptor_from": first, "descriptor_to": last}
    result = project(ledger, replace(step, run_id=child), replace(candidate, context=context), advance)
    return Outcome(result.result, result.frontier, result.reason, {**result.data, **_counts(ledger, run, current=True)})


def close(ledger: Ledger, step: Step, delivery: Delivery, evidence: Fields) -> Outcome:
    db, run = ledger.db, step.run_id
    sweep = _sweep(db, run)
    if sweep is None or sweep.state == "superseded":
        return Outcome("blocked", reason="new_sweep_required")
    counts = _counts(ledger, run)
    if delivery.observation_id == sweep.observation:
        return Outcome("blocked", reason="reread_not_new", data=counts)
    scope = sweep.scope + ":reread"
    try:
        reread = decode_root(sweep.scope.removeprefix("submissions:"), delivery).recent
    except Rejected as exc:
        ledger.record_observation("reread", scope, evidence, accepted=False)
        if _whole_replacement(delivery, f"{ORIGIN}CIK{sweep.scope.removeprefix('submissions:')}.json", sweep.sha):
            _supersede(db, run, sweep)
            return Outcome("blocked", reason="root_changed", data={**counts, "validation_reason": exc.reason})
        return Outcome("blocked", reason=exc.reason, data=counts)
    ledger.record_observation("reread", scope, evidence, accepted=True)
    if reread.sha != sweep.sha:
        _supersede(db, run, sweep)
        return Outcome("blocked", reason="root_changed", data={**counts, "declaring_root": sweep.sha, "received_sha": reread.sha})
    previous = ledger.read_final(run)
    if previous is not None:
        return Outcome(previous.result, previous.frontier, data={**previous.data, "final_receipt": previous.id})
    if step.frontier != 0:
        return Outcome("blocked", reason="frontier_mismatch", data=counts)
    recent = _child(run, "recent")
    manifest = db.execute(
        """SELECT p.descriptor_name,p.filing_from,p.filing_to,p.filing_count,p.raw_sha,r.id,r.received_at
           FROM main.sec_recon_pages p JOIN main.sec_recon_receipts r
             ON r.run_id=p.projection_run AND r.final=1 AND r.kind='projection' AND r.family='page'
             AND (r.raw_sha,r.observation,r.frontier)=(p.raw_sha,p.observation,p.frontier)
           WHERE p.sweep_id=? AND p.root_sha=? AND p.status='verified' ORDER BY p.descriptor_name""",
        (run, sweep.sha),
    ).fetchall()
    recent_final = ledger.read_final(recent)
    if recent_final is None or len(manifest) != sweep.expected or counts["expected_pages"] != sweep.expected:
        return Outcome("blocked", reason="sweep_gap", data=counts)
    received = recent_final.data["received_at"]
    if (not isinstance(received, str) or reread.pin.received_at <= received
            or any(reread.pin.received_at <= row[6] for row in manifest)):
        return Outcome("blocked", reason="reread_not_later", data=counts)
    receipts = (recent_final.id, *(row[5] for row in manifest))
    distinct, conflict = db.execute(
        """WITH members AS (
             SELECT m.accession,COUNT(DISTINCT m.metadata) variants FROM main.sec_recon_members m
             JOIN main.sec_recon_receipts r USING (family,scope,raw_sha)
             WHERE r.id IN (SELECT value FROM json_each(?)) GROUP BY m.cik,m.accession,m.role
           ) SELECT COUNT(DISTINCT accession),COALESCE(MAX(variants),0) FROM members""",
        (canonical(receipts),),
    ).fetchone()
    if conflict > 1:
        return Outcome("blocked", reason="sweep_metadata_conflict", data=counts)
    basis: tuple[Value, ...] = tuple(tuple(row[:5]) for row in manifest)
    digest = hashlib.sha256(canonical(basis).encode()).hexdigest()
    data: Fields = {
        **counts, "declaring_root": sweep.sha, "root_observation": sweep.observation,
        "scope": sweep.scope, "parser": VERSION, "manifest_sha": digest,
        "manifest": basis, "child_receipts": receipts, "reread": evidence, "distinct_accessions": distinct,
    }
    _write(db.execute(
        """UPDATE main.sec_recon_runs SET frontier=?,state='verified' WHERE run_id=? AND state!='verified'
           RETURNING run_id""", (sweep.expected, run),
    ))
    final = ledger.final(step, Outcome("verified", sweep.expected, data=data), "sweep")
    return Outcome("verified", sweep.expected, data={**data, "final_receipt": final.id})
