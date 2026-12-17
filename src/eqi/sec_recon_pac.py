"""Explicit quarterly compare-and-set and immutable, receipt-gated PAC deltas."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from eqi.sec_accession_inventory import _require_write_count
from eqi.sec_recon_inputs import POLICY
from eqi.sec_recon_quarter_index import VERSION
from eqi.sec_recon_receipts import Fields, Ledger, Outcome, SourceRef, Step, canonical, member_coverage

_MEMBERS = """SELECT cik,accession,role,raw_sha,metadata FROM main.sec_recon_members
   WHERE family='quarterly' AND scope=? AND raw_sha=?"""
_SEEK = " AND (cik,accession,role)>(?,?,?) ORDER BY cik,accession,role LIMIT ?"
_DIFF = """keys AS (SELECT cik,accession,role FROM old UNION SELECT cik,accession,role FROM new),
compared AS (
   SELECT ROW_NUMBER() OVER (ORDER BY k.cik,k.accession,k.role) ordinal,k.cik,k.accession,k.role,
          CASE WHEN o.raw_sha IS NULL THEN 'added'
               WHEN n.raw_sha IS NULL THEN 'removed_from_quarter_revision'
               WHEN o.metadata IS NOT n.metadata THEN 'metadata_changed' ELSE 'unchanged' END change,
          o.raw_sha old_sha,n.raw_sha new_sha
   FROM keys k LEFT JOIN old o USING (cik,accession,role) LEFT JOIN new n USING (cik,accession,role)
)
"""
_COMPARISON = f"WITH old AS ({_MEMBERS}),new AS ({_MEMBERS})," + _DIFF
_BATCH = f"WITH old AS ({_MEMBERS}{_SEEK}),new AS ({_MEMBERS}{_SEEK})," + _DIFF
Key = tuple[str, str, str]


@dataclass(frozen=True, slots=True)
class QuarterPin:
    scope: str
    sha: str
    projection_receipt: int


@dataclass(frozen=True, slots=True)
class QuarterHead:
    pin: QuarterPin
    receipt_id: int
    received_at: str


@dataclass(frozen=True, slots=True)
class Delta:
    cik: str
    accession: str
    role: str
    change: str
    old_sha: str | None
    new_sha: str | None


def request(candidate: QuarterPin, baseline: QuarterHead | None) -> Fields:
    return {
        "operation": "pac", "scope": candidate.scope, "candidate_sha": candidate.sha,
        "candidate_projection": candidate.projection_receipt,
        "baseline_sha": baseline.pin.sha if baseline else None,
        "baseline_scope": baseline.pin.scope if baseline else None,
        "baseline_projection": baseline.pin.projection_receipt if baseline else None,
        "baseline_receipt": baseline.receipt_id if baseline else None,
        "baseline_received_at": baseline.received_at if baseline else None,
    }


def quarter_head(db: sqlite3.Connection | sqlite3.Cursor, scope: str) -> QuarterHead | None:
    row = db.execute(
        """SELECT h.raw_sha,h.projection_receipt,h.comparison_receipt,h.received_at,r.id
           FROM main.sec_recon_quarter_head h LEFT JOIN main.sec_recon_receipts r
             ON r.id=h.comparison_receipt AND r.final=1 AND r.kind='pac' AND r.result='verified'
             AND (r.scope,r.raw_sha,r.received_at)=(h.quarter_scope,h.raw_sha,h.received_at)
             AND json_extract(r.payload,'$.candidate_projection')=h.projection_receipt
           WHERE h.quarter_scope=?""", (scope,),
    ).fetchone()
    if row is None:
        return None
    sha, projection, comparison, received, published = row
    if published is None:
        raise sqlite3.DatabaseError("Quarter head missing its verified comparison receipt")
    return QuarterHead(QuarterPin(scope, sha, projection), comparison, received)


def quarter_deltas(db: sqlite3.Connection, run_id: str) -> tuple[Delta, ...]:
    return tuple(Delta(*row) for row in db.execute(
        """SELECT d.cik,d.accession,d.role,d.change,d.old_sha,d.new_sha
           FROM main.sec_recon_quarter_delta d JOIN main.sec_recon_receipts r ON r.run_id=d.comparison_id
           WHERE d.comparison_id=? AND r.final=1 AND r.kind='pac' AND r.result='verified'
             AND d.ordinal<=r.frontier ORDER BY d.ordinal""", (run_id,),
    ))


def _verified(ledger: Ledger, pin: QuarterPin) -> tuple[SourceRef, int] | None:
    row = ledger.db.execute(
        """SELECT r.observation,r.received_at,o.locator,o.byte_count,o.member_count
           FROM main.sec_recon_receipts r JOIN main.sec_recon_objects o USING (family,scope,raw_sha)
           JOIN main.sec_recon_runs p ON p.run_id=r.run_id AND p.kind='projection'
             AND (p.family,p.scope,p.raw_sha,p.observation)=(r.family,r.scope,r.raw_sha,r.observation)
           JOIN main.sec_recon_observations s ON s.observation_id=r.observation AND s.accepted=1
             AND (s.family,s.scope,s.raw_sha,s.received_at)=(r.family,r.scope,r.raw_sha,r.received_at)
           WHERE r.id=? AND r.family='quarterly' AND r.scope=? AND r.raw_sha=? AND r.final=1
             AND r.kind='projection' AND r.result='verified' AND r.frontier=o.member_count
             AND p.expected=r.frontier AND p.policy=? AND o.parser=?""",
        (pin.projection_receipt, pin.scope, pin.sha, POLICY, VERSION),
    ).fetchone()
    if row is None:
        return None
    observation, received, locator, size, count = row
    source = SourceRef("quarterly", pin.scope, pin.sha, observation, received, locator, size, VERSION)
    proof = ("members", *source.object_key)
    if ledger.proofs.get(proof) != count:
        if not member_coverage(ledger.db, source.object_key, count, "index_filer"):
            raise sqlite3.DatabaseError("Damaged quarterly membership prefix")
        ledger.remember(proof, count)
    return source, count


def _audit(
    db: sqlite3.Cursor, pins: tuple[str, str | None, str, str], run: str, frontier: int,
) -> tuple[dict[str, int], Key]:
    groups = db.execute(
        _COMPARISON + """
        SELECT c.change,COUNT(*),COUNT(d.ordinal),
          MAX(CASE WHEN c.ordinal=? THEN json_array(c.cik,c.accession,c.role) END)
        FROM compared c LEFT JOIN main.sec_recon_quarter_delta d
          ON d.comparison_id=? AND (d.cik,d.accession,d.role)=(c.cik,c.accession,c.role)
          AND d.ordinal=c.ordinal AND d.change=c.change AND d.old_sha IS c.old_sha AND d.new_sha IS c.new_sha
        WHERE c.ordinal<=? GROUP BY c.change""", (*pins, frontier, run, frontier),
    ).fetchall()
    actual = db.execute("SELECT COUNT(*) FROM main.sec_recon_quarter_delta WHERE comparison_id=?", (run,)).fetchone()[0]
    counts = {change: count for change, count, _, _ in groups}
    matched = sum(matches for _, _, matches, _ in groups)
    if sum(counts.values()) != frontier or matched != frontier - counts.get("unchanged", 0) or actual != matched:
        raise sqlite3.DatabaseError("Damaged quarterly delta prefix")
    boundary = next((end for _, _, _, end in groups if end is not None), '["","",""]')
    cik, accession, role = json.loads(boundary)
    return counts, (cik, accession, role)


def _resume(
    ledger: Ledger, key: tuple[str, str | None, str, str], run: str, frontier: int,
) -> Key:
    if not frontier:
        if ledger.db.execute(
            "SELECT 1 FROM main.sec_recon_quarter_delta WHERE comparison_id=? LIMIT 1", (run,),
        ).fetchone():
            raise sqlite3.DatabaseError("Damaged quarterly delta prefix")
        return "", "", ""
    row = ledger.db.execute(
        """SELECT json_extract(payload,'$.resume_key') FROM main.sec_recon_receipts
           WHERE run_id=? AND frontier=? AND final IS NULL AND result='partial' ORDER BY id DESC LIMIT 1""",
        (run, frontier),
    ).fetchone()
    if row is None:
        raise sqlite3.DatabaseError("Missing quarterly continuation receipt")
    if row[0] is None or ledger.proofs.get(("pac", run)) != frontier:
        _, verified = _audit(ledger.db, key, run, frontier)
        if row[0] is not None and row[0] != canonical(verified):
            raise sqlite3.DatabaseError("Damaged quarterly continuation key")
        return verified
    cik, accession, role = json.loads(row[0])
    return cik, accession, role


def _one(cursor: sqlite3.Cursor) -> None:
    if len(cursor.fetchall()) != 1:
        raise sqlite3.DatabaseError("Quarter comparison expected one row written")
    _require_write_count(cursor, 1, "quarter comparison")


def _publish(db: sqlite3.Cursor, head: QuarterHead, previous: QuarterHead | None) -> None:
    pin = head.pin
    values = (pin.sha, pin.projection_receipt, head.received_at, head.receipt_id, pin.scope)
    if previous is None:
        _one(db.execute(
            """INSERT INTO main.sec_recon_quarter_head
               (raw_sha,projection_receipt,received_at,comparison_receipt,quarter_scope)
               VALUES (?,?,?,?,?) RETURNING quarter_scope""", values,
        ))
        return
    _one(db.execute(
        """UPDATE main.sec_recon_quarter_head SET raw_sha=?,projection_receipt=?,received_at=?,comparison_receipt=?
           WHERE quarter_scope=? AND raw_sha=? AND projection_receipt=? AND comparison_receipt=? AND received_at=?
           RETURNING quarter_scope""",
        (*values, previous.pin.sha, previous.pin.projection_receipt, previous.receipt_id, previous.received_at),
    ))


def compare(ledger: Ledger, step: Step, candidate: QuarterPin, baseline: QuarterHead | None) -> Outcome:
    db, run = ledger.db, step.run_id
    pins = request(candidate, baseline)
    intent = canonical(pins)
    stored = db.execute(
        "SELECT kind,intent,policy,frontier,expected FROM main.sec_recon_runs WHERE run_id=?", (run,),
    ).fetchone()
    frontier = stored[3] if stored is not None else 0
    if stored is not None and stored[:3] != ("pac", intent, POLICY):
        return Outcome("blocked", frontier, "run_conflict")
    completed = ledger.read_final(run)
    if completed is not None:
        return Outcome(completed.result, completed.frontier, data={**completed.data, "final_receipt": completed.id})
    if step.frontier != frontier:
        return Outcome("blocked", frontier, "frontier_mismatch")
    if baseline is not None and baseline.pin.scope != candidate.scope:
        return Outcome("blocked", frontier, "quarter_scope_mismatch")
    verified = _verified(ledger, candidate)
    if verified is None:
        return Outcome("blocked", frontier, "candidate_unverified")
    if quarter_head(db, candidate.scope) != baseline:
        return Outcome("blocked", frontier, "stale_baseline")
    source, new_count = verified
    old_sha = None
    old_count = 0
    if baseline is not None:
        old = _verified(ledger, baseline.pin)
        if old is None or old[0].received_at != baseline.received_at:
            return Outcome("blocked", frontier, "baseline_unverified")
        old_sha, old_count = baseline.pin.sha, old[1]
        if source.received_at < baseline.received_at:
            return Outcome("blocked", frontier, "candidate_older")
        if old_sha == candidate.sha:
            return Outcome("unchanged", data={**pins, "unchanged": new_count, "head_receipt": baseline.receipt_id})
        if old_count and not new_count:
            return Outcome("blocked", frontier, "empty_replacement_requires_review", pins)
    key = candidate.scope, old_sha, candidate.scope, candidate.sha
    after = _resume(ledger, key, run, frontier)
    lookahead = step.limit + 1
    batch = db.execute(
        _BATCH + "SELECT ordinal,cik,accession,role,change,old_sha,new_sha FROM compared ORDER BY ordinal LIMIT ?",
        (*key[:2], *after, lookahead, *key[2:], *after, lookahead, lookahead),
    ).fetchall()
    complete = len(batch) <= step.limit
    batch = batch[:step.limit]
    end = frontier + len(batch)
    expected = end if complete else (new_count if baseline is None else stored[4] if stored else None)
    if stored is not None and stored[4] is not None and (stored[4] != end if complete else stored[4] <= end):
        raise sqlite3.DatabaseError("Damaged quarterly comparison frontier")
    _one(db.execute(
        """INSERT INTO main.sec_recon_runs (run_id,kind,policy,intent,expected,frontier,state)
           VALUES (?,'pac',?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE
           SET expected=excluded.expected,frontier=excluded.frontier,state=excluded.state
           WHERE sec_recon_runs.frontier=?
           RETURNING run_id""",
        (run, POLICY, intent, expected, end, "verified" if complete else "partial", frontier),
    ))
    rows = [(run, frontier + row[0], *row[1:]) for row in batch if row[4] != "unchanged"]
    _require_write_count(db.executemany(
        """INSERT INTO main.sec_recon_quarter_delta (comparison_id,ordinal,cik,accession,role,change,old_sha,new_sha)
           VALUES (?,?,?,?,?,?,?,?)""", rows,
    ), len(rows), "quarter delta")
    data: Fields = {**pins, **source.evidence(), "expected": expected, "delta_run": run}
    if not complete:
        ledger.remember(("pac", run), end)
        data["resume_key"] = tuple(batch[-1][1:4])
        return Outcome("partial", end, data=data)
    counts, _ = _audit(db, key, run, end)
    added, removed = counts.get("added", 0), counts.get("removed_from_quarter_revision", 0)
    changed, same = counts.get("metadata_changed", 0), counts.get("unchanged", 0)
    if (old_count, new_count) != (removed + changed + same, added + changed + same):
        raise sqlite3.DatabaseError("Quarter comparison row accounting failed")
    data.update(added=added, removed=removed, changed=changed, unchanged=same, old=old_count, new=new_count)
    final = ledger.final(step, Outcome("verified", end, data=data), "pac", source)
    _publish(db, QuarterHead(candidate, final.id, source.received_at), baseline)
    return Outcome("verified", end, data={**data, "final_receipt": final.id})
