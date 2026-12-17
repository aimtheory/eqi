"""Pinned membership batches and the receipt-backed discovery reader."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field

from eqi.sec_accession_inventory import _require_write_count
from eqi.sec_recon_inputs import MAX_BATCH, POLICY, Decoded, Member, MemberSeal, Role, comparable_metadata, readback_digest
from eqi.sec_recon_receipts import SOURCE_COPIES, Fields, Ledger, Outcome, SourceRef, Step, canonical, projection_seal

_ELIGIBLE = f"""
SELECT m.accession,r.id,r.received_at,m.family,m.scope,m.raw_sha
FROM main.sec_recon_members m
JOIN main.sec_recon_work w ON w.accession=m.accession AND w.work_kind='accession_discovery_v1'
  AND w.status='pending'
JOIN main.sec_recon_objects o USING (family,scope,raw_sha)
JOIN main.sec_recon_receipts r ON (r.family,r.scope,r.raw_sha)=(m.family,m.scope,m.raw_sha)
  AND r.final=1 AND r.kind='projection' AND r.frontier=o.member_count AND m.ordinal<=r.frontier
JOIN main.sec_recon_runs p ON p.run_id=r.run_id AND p.kind='projection'
  AND (p.family,p.scope,p.raw_sha,p.observation)=(r.family,r.scope,r.raw_sha,r.observation)
  AND p.expected=r.frontier AND p.policy='sec-source-reconciliation-v1'
WHERE ((m.family='daily' AND r.result='verified' AND r.observation LIKE 'A:%')
   OR (m.family IN ('quarterly','recent','page','atom')
       AND r.result=CASE WHEN m.family='atom' THEN 'window_verified' ELSE 'verified' END
       AND EXISTS (SELECT 1 FROM main.sec_recon_observations s
          WHERE (s.observation_id,s.family,s.scope,s.raw_sha,s.received_at)=
                (r.observation,r.family,r.scope,r.raw_sha,r.received_at) AND s.accepted=1
          AND json_extract(s.attestation,'$.received_at') IS s.received_at)))
  AND ({SOURCE_COPIES}) AND json_extract(r.payload,'$.membership_sha') IS NOT NULL
  AND (m.family!='recent' OR EXISTS (SELECT 1 FROM main.sec_recon_runs s
      WHERE s.run_id=json_extract(r.payload,'$.sweep_id') AND s.kind='sweep'
        AND (s.raw_sha,s.observation)=(r.raw_sha,r.observation)))
  AND (m.family!='page' OR EXISTS (SELECT 1 FROM main.sec_recon_pages p
      WHERE p.sweep_id=json_extract(r.payload,'$.sweep_id')
        AND p.descriptor_name=json_extract(r.payload,'$.descriptor')
        AND p.root_sha=json_extract(r.payload,'$.declaring_root')
        AND (p.filing_count,p.filing_from,p.filing_to)=(
          json_extract(r.payload,'$.descriptor_count'),json_extract(r.payload,'$.descriptor_from'),
          json_extract(r.payload,'$.descriptor_to'))
        AND (p.projection_run,p.raw_sha,p.observation,p.frontier)=(r.run_id,r.raw_sha,r.observation,r.frontier)))
"""


@dataclass(frozen=True, slots=True)
class Pending:
    accession: str
    first_observed: str
    receipt_id: int


@dataclass(frozen=True, slots=True)
class Projection:
    source: SourceRef
    parsed: int
    count: int
    read: Callable[[int, int], tuple[Member, ...]]
    requested: int | None = None
    context: Fields = field(default_factory=dict)


def from_decoded(family: str, scope: str, decoded: Decoded) -> Projection:
    pin = decoded.pin
    source = SourceRef(family, scope, pin.sha, pin.observation_id, pin.received_at,
                       pin.locator, pin.size, decoded.version)
    return Projection(source, decoded.parsed, len(decoded.members),
                      lambda start, end: decoded.members[start:end], decoded.requested)


def pending_work(db: sqlite3.Connection) -> tuple[Pending, ...]:
    """Use the earliest eligible commit, not a minimum observed timestamp."""
    rows = db.execute(
        f"""WITH eligible AS ({_ELIGIBLE}), first AS (SELECT accession,MIN(id) id FROM eligible GROUP BY accession)
        SELECT first.accession,r.received_at,r.id FROM first
        JOIN main.sec_recon_receipts r ON r.id=first.id ORDER BY first.accession""",
    )
    return tuple(Pending(*row) for row in rows)


_STORED = """SELECT m.ordinal,m.cik,m.accession,m.role,m.metadata,w.status
             FROM main.sec_recon_members m LEFT JOIN main.sec_recon_work w
               ON w.accession=m.accession AND w.work_kind='accession_discovery_v1'
             WHERE m.family=? AND m.scope=? AND m.raw_sha=?"""


def durable_digest(
    db: sqlite3.Cursor, source: SourceRef, count: int, role: Role,
    *, window: tuple[str, str] | None = None, reference: tuple[Member, ...] | None = None,
) -> str | None:
    return readback_digest(db.execute(_STORED + " ORDER BY m.ordinal", source.object_key),
                           count=count, role=role, window=window, reference=reference)


def _inherited(db: sqlite3.Cursor, projection: Projection, seal: MemberSeal | None = None) -> int:
    key = projection.source.object_key
    count, low, high = db.execute(
        """SELECT COUNT(*),MIN(ordinal),MAX(ordinal) FROM main.sec_recon_members
           WHERE family=? AND scope=? AND raw_sha=?""", key,
    ).fetchone()
    if count > projection.count or (low, high) != (1 if count else None, count or None):
        raise sqlite3.DatabaseError("Damaged projection prefix")
    for start in range(0, count, MAX_BATCH):
        end = min(count, start + MAX_BATCH)
        actual = db.execute(_STORED + " AND m.ordinal>? AND m.ordinal<=? ORDER BY m.ordinal",
                            (*key, start, end)).fetchall()
        members = projection.read(start, end)
        expected = [
            (ordinal, *m.key, _metadata(projection, m), "pending")
            for ordinal, m in enumerate(members, start + 1)
        ]
        if actual != expected:
            raise sqlite3.DatabaseError("Damaged projection prefix member or work")
        if seal is not None:
            for ordinal, m in enumerate(members, start + 1):
                seal.add((ordinal, *m.key, comparable_metadata(m)))
    return count


def _metadata(projection: Projection, member: Member) -> str | None:
    if projection.source.family == "daily":
        return None
    return comparable_metadata(member)


def _pin(db: sqlite3.Cursor, projection: Projection) -> None:
    source = projection.source
    expected = (source.locator, source.version, source.size, projection.parsed, projection.count)
    row = db.execute(
        """SELECT locator,parser,byte_count,parsed,member_count FROM main.sec_recon_objects
           WHERE family=? AND scope=? AND raw_sha=?""", source.object_key,
    ).fetchone()
    if row is None:
        write = db.execute(
            """INSERT INTO main.sec_recon_objects (family,scope,raw_sha,locator,parser,byte_count,parsed,member_count)
               VALUES (?,?,?,?,?,?,?,?) RETURNING raw_sha""", (*source.object_key, *expected),
        )
        if write.fetchall() != [(source.sha,)]:
            raise sqlite3.DatabaseError("Projection object insert returned no pin")
        _require_write_count(write, 1, "projection object")
    elif row != expected:
        raise sqlite3.DatabaseError("Incompatible projection object pin")


def _stage(db: sqlite3.Cursor, projection: Projection, start: int, end: int) -> int:
    if start >= end:
        return 0
    batch = projection.read(start, end)
    if len(batch) != end - start:
        raise sqlite3.DatabaseError("Invalid source projection batch")
    _require_write_count(db.executemany(
        """INSERT INTO main.sec_recon_members (family,scope,raw_sha,ordinal,cik,accession,role,metadata)
           VALUES (?,?,?,?,?,?,?,?)""",
        ((*projection.source.object_key, ordinal, *m.key, _metadata(projection, m))
         for ordinal, m in enumerate(batch, start + 1)),
    ), len(batch), "projection members")
    keys = sorted({m.accession for m in batch})
    prior = dict(db.execute(
        """SELECT accession,status FROM main.sec_recon_work
           WHERE work_kind='accession_discovery_v1' AND accession IN (SELECT value FROM json_each(?))""",
        (canonical(tuple(keys)),),
    ))
    if any(status != "pending" for status in prior.values()):
        raise sqlite3.DatabaseError("Invalid discovery work state")
    additions = [(accession,) for accession in keys if accession not in prior]
    if additions:
        _require_write_count(db.executemany(
            """INSERT INTO main.sec_recon_work (work_kind,accession,status)
               VALUES ('accession_discovery_v1',?,'pending')""", additions,
        ), len(additions), "discovery work")
    return len(additions)


def _visibility_counts(db: sqlite3.Cursor, source: SourceRef) -> tuple[int, int, int]:
    return db.execute(
        f"""WITH eligible AS ({_ELIGIBLE})
        SELECT COUNT(DISTINCT m.accession),COUNT(DISTINCT e.accession),
          COUNT(DISTINCT CASE WHEN (m.family,m.scope)!=(e.family,e.scope) THEN e.accession END)
        FROM main.sec_recon_members m LEFT JOIN eligible e ON e.accession=m.accession
        WHERE m.family=? AND m.scope=? AND m.raw_sha=?""", source.object_key,
    ).fetchone()


def project(
    ledger: Ledger, step: Step, projection: Projection,
    advance_slot: Callable[[int, str], None] | None = None,
) -> Outcome:
    db, source = ledger.db, projection.source
    intent = (*source.object_key, source.observation, projection.count, POLICY, canonical(projection.context))
    existing = db.execute(
        """SELECT family,scope,raw_sha,observation,expected,policy,intent,frontier,state,staged
           FROM main.sec_recon_runs WHERE run_id=? AND kind='projection'""", (step.run_id,),
    ).fetchone()
    if existing is None:
        if step.frontier != 0:
            return Outcome("blocked", reason="frontier_mismatch")
        if db.execute("SELECT 1 FROM main.sec_recon_runs WHERE run_id=?", (step.run_id,)).fetchone():
            return Outcome("blocked", reason="run_conflict")
    else:
        if existing[:7] != intent:
            return Outcome("blocked", existing[7], "run_conflict")
        if existing[7] != step.frontier:
            return Outcome("blocked", existing[7], "frontier_mismatch")
    _pin(db, projection)
    if existing is not None and existing[8] == "verified":
        final = ledger.read_final(step.run_id, check_pins=True)
        if final is None or final.frontier != projection.count:
            raise sqlite3.DatabaseError("Projection missing final receipt")
        digest = projection_seal(final.data, source, step.run_id, (projection.parsed, projection.count), projection.context)
        if digest is None:
            raise sqlite3.DatabaseError("Invalid projection receipt pins")
        proof = ("membership", *source.object_key, digest)
        if ledger.proofs.get(proof) != projection.count:
            seal = MemberSeal()
            if _inherited(db, projection, seal) != projection.count or seal.digest() != digest:
                raise sqlite3.DatabaseError("Damaged verified membership")
            ledger.remember(proof, projection.count)
        if advance_slot is not None:
            advance_slot(final.frontier, "verified")
        return Outcome(final.result, final.frontier, data={**final.data, "final_receipt": final.id})
    proof = ("members", *source.object_key)
    inherited = ledger.proofs.get(proof)
    if inherited is None:
        inherited = _inherited(db, projection)
    if inherited < step.frontier or step.frontier > projection.count:
        raise sqlite3.DatabaseError("Damaged projection prefix frontier")
    end = min(step.frontier + step.limit, projection.count)
    staged = _stage(db, projection, inherited, end) + (existing[9] if existing else 0)
    ledger.remember(proof, max(inherited, end))
    complete = end == projection.count
    state = "verified" if complete else "partial"
    write = db.execute(
        """INSERT INTO main.sec_recon_runs
           (run_id,kind,family,scope,raw_sha,observation,expected,policy,intent,frontier,state,staged)
           VALUES (?,'projection',?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(run_id) DO UPDATE SET frontier=excluded.frontier,state=excluded.state,staged=excluded.staged
           WHERE sec_recon_runs.frontier=? RETURNING frontier""",
        (step.run_id, *intent, end, state, staged, step.frontier),
    )
    if write.fetchall() != [(end,)]:
        raise sqlite3.DatabaseError("Projection progress expected one row written")
    _require_write_count(write, 1, "projection progress")
    if advance_slot is not None:
        advance_slot(end, state)
    data: Fields = {
        **source.evidence(), **projection.context, "parsed": projection.parsed, "expected": projection.count,
        "source_role_members": projection.count, "duplicates": projection.parsed - projection.count,
        "committed": end, "staged_work": staged, "requested": projection.requested,
        "limited_or_saturated": projection.requested is not None and projection.parsed >= projection.requested,
        "newly_eligible": 0,
    }
    if not complete:
        return Outcome("partial", end, data=data)
    seal = MemberSeal()
    if _inherited(db, projection, seal) != end:
        raise sqlite3.DatabaseError("Incomplete verified projection prefix")
    distinct, prior, overlap = _visibility_counts(db, source)
    digest = seal.digest()
    ledger.remember(("membership", *source.object_key, digest), end)
    data.update(membership_sha=digest, distinct_accessions=distinct,
                cross_source_overlaps=overlap, newly_eligible=distinct - prior)
    result = "window_verified" if source.family == "atom" else "verified"
    final = ledger.final(step, Outcome(result, end, data=data), "projection", source)
    return Outcome(result, end, data={**data, "final_receipt": final.id})
