"""Explicit quarterly compare-and-set and immutable, receipt-gated PAC deltas."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from eqi.sec_accession_inventory import _require_write_count
from eqi.sec_recon_inputs import POLICY
from eqi.sec_recon_quarter_index import VERSION
from eqi.sec_recon_receipts import Fields, Ledger, Outcome, SourceRef, Step, canonical

_COMPARISON = """
WITH old AS (SELECT cik,accession,role,raw_sha,metadata FROM main.sec_recon_members
   WHERE family='quarterly' AND scope=? AND raw_sha=?),
new AS (SELECT cik,accession,role,raw_sha,metadata FROM main.sec_recon_members
   WHERE family='quarterly' AND scope=? AND raw_sha=?),
keys AS (SELECT cik,accession,role FROM old UNION SELECT cik,accession,role FROM new),
compared AS (
   SELECT ROW_NUMBER() OVER (ORDER BY k.cik,k.accession,k.role) ordinal,k.cik,k.accession,k.role,
          CASE WHEN o.raw_sha IS NULL THEN 'added'
               WHEN n.raw_sha IS NULL THEN 'removed_from_quarter_revision'
               WHEN o.metadata IS NOT n.metadata THEN 'metadata_changed' ELSE 'unchanged' END change,
          o.raw_sha old_sha,n.raw_sha new_sha
   FROM keys k LEFT JOIN old o USING (cik,accession,role) LEFT JOIN new n USING (cik,accession,role)
)
"""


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


def _verified(db: sqlite3.Cursor, pin: QuarterPin) -> tuple[SourceRef, int] | None:
    row = db.execute(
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
    prefix = db.execute(
        """SELECT COUNT(*),MIN(ordinal),MAX(ordinal),COALESCE(SUM(role!='index_filer' OR metadata IS NULL),0)
           FROM main.sec_recon_members WHERE family='quarterly' AND scope=? AND raw_sha=?""",
        (pin.scope, pin.sha),
    ).fetchone()
    if prefix != (count, 1 if count else None, count or None, 0):
        raise sqlite3.DatabaseError("Damaged quarterly membership prefix")
    return SourceRef("quarterly", pin.scope, pin.sha, observation, received, locator, size, VERSION), count


def _prefix(db: sqlite3.Cursor, pins: tuple[str, str | None, str, str], run: str, frontier: int) -> None:
    rows = db.execute(
        _COMPARISON + """
        SELECT COUNT(*) FROM compared c LEFT JOIN main.sec_recon_quarter_delta d
          ON d.comparison_id=? AND (d.cik,d.accession,d.role)=(c.cik,c.accession,c.role)
          AND d.ordinal=c.ordinal AND d.change=c.change AND d.old_sha IS c.old_sha AND d.new_sha IS c.new_sha
        WHERE c.ordinal<=? AND c.change!='unchanged' AND d.comparison_id IS NULL""",
        (*pins, run, frontier),
    ).fetchone()
    mismatched = db.execute(
        _COMPARISON + """
        SELECT COUNT(*) FROM main.sec_recon_quarter_delta d LEFT JOIN compared c
          ON d.ordinal=c.ordinal AND (d.cik,d.accession,d.role)=(c.cik,c.accession,c.role)
          AND d.change=c.change AND d.old_sha IS c.old_sha AND d.new_sha IS c.new_sha
        WHERE d.comparison_id=? AND (c.ordinal IS NULL OR d.ordinal>? OR c.change='unchanged')""",
        (*pins, run, frontier),
    ).fetchone()
    if rows != (0,) or mismatched != (0,):
        raise sqlite3.DatabaseError("Damaged quarterly delta prefix")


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
    verified = _verified(db, candidate)
    if verified is None:
        return Outcome("blocked", frontier, "candidate_unverified")
    if quarter_head(db, candidate.scope) != baseline:
        return Outcome("blocked", frontier, "stale_baseline")
    source, new_count = verified
    old_sha = None
    old_count = 0
    if baseline is not None:
        old = _verified(db, baseline.pin)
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
    counts = dict(db.execute(_COMPARISON + "SELECT change,COUNT(*) FROM compared GROUP BY change", key))
    expected = sum(counts.values())
    if (stored is not None and stored[4] != expected) or frontier > expected:
        raise sqlite3.DatabaseError("Damaged quarterly comparison frontier")
    _prefix(db, key, run, frontier)
    end = min(expected, frontier + step.limit)
    _one(db.execute(
        """INSERT INTO main.sec_recon_runs (run_id,kind,policy,intent,expected,frontier,state)
           VALUES (?,'pac',?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE
           SET frontier=excluded.frontier,state=excluded.state WHERE sec_recon_runs.frontier=?
           RETURNING run_id""",
        (run, POLICY, intent, expected, end, "verified" if end == expected else "partial", frontier),
    ))
    rows = db.execute(
        _COMPARISON + """SELECT ordinal,cik,accession,role,change,old_sha,new_sha FROM compared
        WHERE ordinal>? AND ordinal<=? AND change!='unchanged' ORDER BY ordinal""", (*key, frontier, end),
    ).fetchall()
    _require_write_count(db.executemany(
        """INSERT INTO main.sec_recon_quarter_delta (comparison_id,ordinal,cik,accession,role,change,old_sha,new_sha)
           VALUES (?,?,?,?,?,?,?,?)""", ((run, *row) for row in rows),
    ), len(rows), "quarter delta")
    data: Fields = {**pins, **source.evidence(), "expected": expected, "delta_run": run}
    if end != expected:
        return Outcome("partial", end, data=data)
    _prefix(db, key, run, end)
    added, removed = counts.get("added", 0), counts.get("removed_from_quarter_revision", 0)
    changed, same = counts.get("metadata_changed", 0), counts.get("unchanged", 0)
    if (old_count, new_count) != (removed + changed + same, added + changed + same):
        raise sqlite3.DatabaseError("Quarter comparison row accounting failed")
    data.update(added=added, removed=removed, changed=changed, unchanged=same, old=old_count, new=new_count)
    final = ledger.final(step, Outcome("verified", end, data=data), "pac", source)
    _publish(db, QuarterHead(candidate, final.id, source.received_at), baseline)
    return Outcome("verified", end, data={**data, "final_receipt": final.id})
