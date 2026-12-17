"""Immutable processing and observation identities within the inventory transaction."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TypeAlias

from eqi.sec_accession_inventory import _require_write_count
from eqi.sec_recon_inputs import MAX_BATCH, POLICY, Delivery, Rejected, utc

Value: TypeAlias = "str | int | bool | None | tuple[Value, ...] | list[Value] | dict[str, Value]"
Fields: TypeAlias = dict[str, Value]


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


def canonical(value: Value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def delivery_evidence(delivery: Delivery, cap: int) -> Fields:
    raw = delivery.raw
    return {
        "observation": delivery.observation_id, "locator": delivery.locator,
        "received_at": delivery.received_at.isoformat() if delivery.received_at.utcoffset() is None
        else utc(delivery.received_at),
        "status": delivery.status, "complete": delivery.complete, "ranged": delivery.ranged,
        "redirected": delivery.redirected, "ambiguous": delivery.ambiguous, "failure": delivery.failure,
        "declared": delivery.declared_size, "actual": len(raw) if raw is not None else None,
        "sha": hashlib.sha256(raw).hexdigest() if raw is not None and len(raw) <= cap else None,
    }


class Ledger:
    def __init__(self, db: sqlite3.Connection, clock: Callable[[], datetime]) -> None:
        self.db = db.cursor()
        self.db.row_factory = None
        self._clock = clock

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

    def read_final(self, run_id: str) -> Receipt | None:
        row = self.db.execute(
            """SELECT id,run_id,attempt_id,result,frontier,reason,processed_at,payload
               FROM main.sec_recon_receipts WHERE run_id=? AND final=1""", (run_id,),
        ).fetchone()
        return _receipt(row) if row is not None else None

    def page_attempts(self, run_id: str) -> tuple[int, int, int]:
        """Count page processing requests and failures, not descriptor slots."""
        attempts, transport, validation = self.db.execute(
            """SELECT COUNT(*),
                 COALESCE(SUM(json_extract(payload,'$.failure_class')='transport'),0),
                 COALESCE(SUM(json_extract(payload,'$.failure_class')='validation'),0)
               FROM main.sec_recon_receipts WHERE run_id=? AND attempt_id IS NOT NULL
                 AND json_extract(request,'$.operation')='page'""", (run_id,),
        ).fetchone()
        return attempts, transport, validation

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
