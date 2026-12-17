"""Immutable processing and observation identities within the inventory transaction."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime

from eqi.sec_accession_inventory import _require_write_count
from eqi.sec_recon_inputs import MAX_BATCH, POLICY, Fields as Fields, Rejected, Value as Value, utc

SOURCE_COPIES = " AND ".join(
    f"json_extract(r.payload,'$.{key}') IS r.{column}" for key, column in (
        ("family", "family"), ("scope", "scope"), ("sha", "raw_sha"),
        ("observation", "observation"), ("received_at", "received_at"),
    )
)


@dataclass(frozen=True, slots=True)
class Step:
    run_id: str
    attempt_id: str
    frontier: int = 0
    limit: int = MAX_BATCH


@dataclass(frozen=True, slots=True)
class SourceRef:
    family: str
    scope: str
    sha: str
    observation: str
    received_at: str
    locator: str
    size: int
    version: str

    @property
    def object_key(self) -> tuple[str, str, str]:
        return self.family, self.scope, self.sha

    @property
    def clock(self) -> datetime:
        return datetime.fromisoformat(self.received_at)

    def evidence(self) -> Fields:
        return {
            "family": self.family, "scope": self.scope, "sha": self.sha,
            "observation": self.observation, "received_at": self.received_at,
            "locator": self.locator, "bytes": self.size, "parser": self.version,
        }


@dataclass(frozen=True, slots=True)
class Outcome:
    result: str
    frontier: int = 0
    reason: str | None = None
    data: Fields = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Receipt:
    id: int
    run_id: str
    attempt_id: str | None
    result: str
    frontier: int
    reason: str | None
    processed_at: str
    data: Fields


@dataclass(frozen=True, slots=True)
class ProjectionPin:
    source: SourceRef
    run: str
    parsed: int
    count: int
    context: Fields
    digest: str


def canonical(value: Value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def projection_seal(data: Fields, source: SourceRef, run: str, counts: tuple[int, int], context: Fields) -> str | None:
    parsed, count = counts
    expected = {**context, **source.evidence(), "operation": run, "kind": "projection", "policy": POLICY,
                "parsed": parsed, "expected": count, "committed": count, "source_role_members": count,
                "duplicates": parsed - count}
    digest = data.get("membership_sha")
    if (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or canonical({k: data[k] for k in expected if k in data}) != canonical(expected)):
        return None
    return digest


class Ledger:
    def __init__(self, db: sqlite3.Connection, clock: Callable[[], datetime]) -> None:
        self.db = db.cursor()
        self.db.row_factory = None
        self._clock = clock
        self.proofs: dict[tuple[str, ...], int] = {}

    def remember(self, key: tuple[str, ...], frontier: int) -> None:
        if key not in self.proofs and len(self.proofs) >= 256:
            self.proofs.clear()
        self.proofs[key] = frontier

    def attempt(self, step: Step, request: Fields, operation: Callable[[], Outcome]) -> Receipt:
        if not step.run_id or step.run_id.startswith("child:") or not step.attempt_id:
            raise Rejected("operation_id")
        expected = canonical({
            **request, "policy": POLICY, "frontier": step.frontier, "limit": step.limit,
        })
        previous = self.db.execute(
            """SELECT id,run_id,attempt_id,result,frontier,reason,processed_at,payload,request
               FROM main.sec_recon_receipts WHERE attempt_id=?""", (step.attempt_id,),
        ).fetchone()
        if previous is not None:
            if previous[1] != step.run_id or previous[-1] != expected:
                raise Rejected("attempt_conflict")
            return _receipt(previous[:8])
        if type(step.limit) is not int or not 1 <= step.limit <= MAX_BATCH:
            outcome = Outcome("rejected", reason="commit_limit")
        elif type(step.frontier) is not int or step.frontier < 0:
            outcome = Outcome("rejected", reason="frontier_invalid")
        else:
            outcome = operation()
        if request.get("operation") == "page" and "page_attempts" not in outcome.data:
            attempts, transport, validation = self.page_attempts(step.run_id)
            outcome = replace(outcome, data={
                **outcome.data, "page_attempts": attempts + 1,
                "transport_failures": transport, "validation_failures": validation,
            })
        return self._insert(step, outcome, expected, None, None)

    def record_observation(self, family: str, scope: str, evidence: Fields, accepted: bool) -> None:
        identifier = evidence["observation"]
        if evidence["actual"] is None or not isinstance(identifier, str) or not identifier:
            return
        record = (family, scope, evidence["sha"], evidence["received_at"], int(accepted), canonical(evidence))
        prior = self.db.execute(
            """SELECT family,scope,raw_sha,received_at,accepted,attestation
               FROM main.sec_recon_observations WHERE observation_id=?""", (identifier,),
        ).fetchone()
        if prior is not None:
            if prior != record:
                raise Rejected("observation_conflict")
            return
        write = self.db.execute(
            """INSERT INTO main.sec_recon_observations
               (observation_id,family,scope,raw_sha,received_at,accepted,attestation) VALUES (?,?,?,?,?,?,?)
               RETURNING observation_id""",
            (identifier, *record),
        )
        if write.fetchall() != [(identifier,)]:
            raise sqlite3.DatabaseError("Missing reconciliation observation write")
        _require_write_count(write, 1, "source observation")

    def final(self, step: Step, outcome: Outcome, kind: str, source: SourceRef | None = None) -> Receipt:
        return self._insert(step, outcome, None, kind, source)

    def read_final(self, run_id: str, *, check_pins: bool = False) -> Receipt | None:
        row = self.db.execute(
            f"""SELECT id,run_id,attempt_id,result,frontier,reason,processed_at,payload,
                       CASE WHEN ? AND family IS NOT NULL THEN ({SOURCE_COPIES}) ELSE 1 END
                FROM main.sec_recon_receipts r WHERE run_id=? AND final=1""", (check_pins, run_id),
        ).fetchone()
        if row is not None and not row[8]:
            raise sqlite3.DatabaseError("Inconsistent final receipt source pins")
        return _receipt(row[:8]) if row is not None else None

    def qualified_projection(self, receipt: int) -> ProjectionPin | None:
        """Resolve original observation time and verify both copies of the evidence pins."""
        row = self.db.execute(
            """SELECT r.family,r.scope,r.raw_sha,r.observation,s.received_at,o.locator,o.byte_count,o.parser,
                      r.run_id,o.parsed,o.member_count,p.intent,r.payload,s.attestation
               FROM main.sec_recon_receipts r
               JOIN main.sec_recon_objects o USING (family,scope,raw_sha)
               JOIN main.sec_recon_runs p ON p.run_id=r.run_id AND p.kind='projection'
                 AND (p.family,p.scope,p.raw_sha,p.observation)=(r.family,r.scope,r.raw_sha,r.observation)
               JOIN main.sec_recon_observations s ON s.observation_id=r.observation AND s.accepted=1
                 AND (s.family,s.scope,s.raw_sha,s.received_at)=(r.family,r.scope,r.raw_sha,r.received_at)
               WHERE r.id=? AND r.final=1 AND r.kind='projection'
                 AND r.result=CASE r.family WHEN 'atom' THEN 'window_verified' ELSE 'verified' END
                 AND r.frontier=o.member_count AND p.expected=r.frontier AND p.frontier=r.frontier
                 AND p.state='verified' AND p.policy=?""", (receipt, POLICY),
        ).fetchone()
        if row is None:
            return None
        source = SourceRef(*row[:8])
        run, parsed, count, intent, payload, attestation = row[8:]
        try:
            data: Fields = json.loads(payload)
            context: Fields = json.loads(intent)
            expected_attestation: Fields = {
                "observation": source.observation, "locator": source.locator, "received_at": utc(source.clock),
                "status": 200, "complete": True, "ranged": False, "redirected": False, "ambiguous": False,
                "failure": None, "declared": source.size, "actual": source.size, "sha": source.sha,
            }
            if attestation != canonical(expected_attestation):
                return None
            digest = projection_seal(data, source, run, (parsed, count), context)
        except (ValueError, TypeError, AttributeError):
            return None
        return ProjectionPin(source, run, parsed, count, context, digest) if digest is not None else None

    def page_attempts(self, run_id: str) -> tuple[int, int, int]:
        """Count page processing requests and failures, not descriptor slots."""
        prior = self.db.execute(
            """SELECT json_extract(payload,'$.page_attempts'),json_extract(payload,'$.transport_failures'),
                      json_extract(payload,'$.validation_failures')
               FROM main.sec_recon_receipts WHERE run_id=? AND attempt_id IS NOT NULL
                 AND json_extract(request,'$.operation')='page' ORDER BY id DESC LIMIT 1""", (run_id,),
        ).fetchone()
        if prior is None:
            return 0, 0, 0
        if all(type(count) is int for count in prior):
            return prior
        # Old immutable receipts can lack cumulative fields; reconstruct once before recording a new one.
        attempts, transport, validation = self.db.execute(
            """SELECT COUNT(*),
                 COALESCE(SUM(json_extract(payload,'$.failure_class')='transport'),0),
                 COALESCE(SUM(json_extract(payload,'$.failure_class')='validation'),0)
               FROM main.sec_recon_receipts WHERE run_id=? AND attempt_id IS NOT NULL
                 AND json_extract(request,'$.operation')='page'""", (run_id,),
        ).fetchone()
        return attempts, transport, validation

    def sweep_counts(self, run: str, failure: str | None = None, *, current: bool = False) -> Fields:
        total, attempted, verified, pending, blocked, partial = self.db.execute(
            """SELECT COUNT(*),COUNT(last_attempt),COALESCE(SUM(status='verified'),0),
               COALESCE(SUM(status='pending'),0),COALESCE(SUM(status='blocked'),0),COALESCE(SUM(status='partial'),0)
               FROM main.sec_recon_pages WHERE sweep_id=?""", (run,),
        ).fetchone()
        attempts, transport, validation = self.page_attempts(run)
        return {
            "expected_pages": total, "attempted_slots": attempted, "verified_pages": verified,
            "pending_pages": pending, "blocked_pages": blocked, "partial_pages": partial,
            "unresolved_pages": total - verified, "page_attempts": attempts + current,
            "transport_failures": transport + (failure == "transport"),
            "validation_failures": validation + (failure == "validation"), "failure_class": failure,
        }

    def _insert(
        self, step: Step, outcome: Outcome, request: str | None, kind: str | None, source: SourceRef | None,
    ) -> Receipt:
        processed = utc(self._clock(), "processing_time")
        attempt = step.attempt_id if request is not None else None
        payload = canonical({
            **outcome.data, "policy": POLICY, "operation": step.run_id, "kind": kind or "attempt",
        })
        witness = (*source.object_key, source.observation, source.received_at) if source else (None,) * 5
        write = self.db.execute(
            """INSERT INTO main.sec_recon_receipts (run_id,attempt_id,final,kind,request,result,reason,
               frontier,processed_at,payload,family,scope,raw_sha,observation,received_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING id""",
            (step.run_id, attempt, 1 if kind is not None else None, kind, request, outcome.result,
             outcome.reason, outcome.frontier, processed, payload, *witness),
        )
        identifiers = write.fetchall()
        if len(identifiers) != 1:
            raise sqlite3.DatabaseError("Missing reconciliation receipt ID")
        _require_write_count(write, 1, "reconciliation receipt")
        data: Fields = json.loads(payload)
        return Receipt(identifiers[0][0], step.run_id, attempt, outcome.result, outcome.frontier,
                       outcome.reason, processed, data)


def _receipt(
    row: tuple[int, str, str | None, str, int, str | None, str, str],
) -> Receipt:
    number, run_id, attempt_id, result, frontier, reason, processed, payload = row
    data: Fields = json.loads(payload)
    return Receipt(number, run_id, attempt_id, result, frontier, reason, processed, data)
