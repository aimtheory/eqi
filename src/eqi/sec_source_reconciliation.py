"""Opt-in offline reconciliation on the existing EQI inventory connection."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime
from typing import Final

from eqi import sec_recon_atom, sec_recon_pac, sec_recon_quarter_index, sec_recon_sweep
from eqi.sec_accession_inventory import _inventory_transaction
from eqi.sec_recon_daily import DailyPin, read_daily
from eqi.sec_recon_inputs import Decoded, Delivery, Rejected
from eqi.sec_recon_pac import QuarterHead, QuarterPin
from eqi.sec_recon_projection import Projection, from_decoded, project, pending_work as pending_work
from eqi.sec_recon_receipts import Fields, Ledger, Outcome, Receipt, SourceRef, Step, delivery_evidence
from eqi.sec_submissions_inventory import MAX_BYTES as SUBMISSIONS_MAX_BYTES

_TABLES: Final = (
    "sec_recon_objects", "sec_recon_members", "sec_recon_observations", "sec_recon_runs",
    "sec_recon_pages", "sec_recon_work", "sec_recon_quarter_head", "sec_recon_quarter_delta",
    "sec_recon_receipts",
)
_SCHEMA: Final = (
    """CREATE TABLE IF NOT EXISTS main.sec_recon_objects (
        family TEXT NOT NULL, scope TEXT NOT NULL, raw_sha TEXT NOT NULL,
        locator TEXT NOT NULL, parser TEXT NOT NULL, byte_count INTEGER NOT NULL CHECK (byte_count>=0),
        parsed INTEGER NOT NULL CHECK (parsed>=0),
        member_count INTEGER NOT NULL CHECK (member_count>=0 AND member_count<=parsed),
        PRIMARY KEY (family,scope,raw_sha),
        CHECK (length(raw_sha)=64 AND raw_sha NOT GLOB '*[^0-9a-f]*')
    )""",
    """CREATE TABLE IF NOT EXISTS main.sec_recon_members (
        family TEXT NOT NULL, scope TEXT NOT NULL, raw_sha TEXT NOT NULL,
        ordinal INTEGER NOT NULL CHECK (ordinal>0), cik TEXT NOT NULL, accession TEXT NOT NULL,
        role TEXT NOT NULL, metadata TEXT,
        PRIMARY KEY (family,scope,raw_sha,cik,accession,role),
        UNIQUE (family,scope,raw_sha,ordinal),
        FOREIGN KEY (family,scope,raw_sha) REFERENCES sec_recon_objects(family,scope,raw_sha)
    )""",
    """CREATE TABLE IF NOT EXISTS main.sec_recon_observations (
        observation_id TEXT NOT NULL PRIMARY KEY, family TEXT NOT NULL, scope TEXT NOT NULL,
        raw_sha TEXT, received_at TEXT NOT NULL, accepted INTEGER NOT NULL CHECK (accepted IN (0,1)),
        attestation TEXT NOT NULL, CHECK (accepted=0 OR raw_sha IS NOT NULL)
    )""",
    """CREATE TABLE IF NOT EXISTS main.sec_recon_runs (
        run_id TEXT NOT NULL PRIMARY KEY, kind TEXT NOT NULL, policy TEXT NOT NULL,
        family TEXT, scope TEXT, raw_sha TEXT, observation TEXT, intent TEXT,
        expected INTEGER CHECK (expected>=0),
        frontier INTEGER NOT NULL DEFAULT 0 CHECK (frontier>=0),
        state TEXT NOT NULL CHECK (state IN ('pending','partial','blocked','verified','superseded')),
        staged INTEGER NOT NULL DEFAULT 0 CHECK (staged>=0)
    )""",
    """CREATE TABLE IF NOT EXISTS main.sec_recon_pages (
        sweep_id TEXT NOT NULL, descriptor_name TEXT NOT NULL, root_sha TEXT NOT NULL,
        filing_count INTEGER NOT NULL CHECK (filing_count>0), filing_from TEXT NOT NULL, filing_to TEXT NOT NULL,
        raw_sha TEXT, observation TEXT, projection_run TEXT, last_attempt TEXT,
        frontier INTEGER NOT NULL DEFAULT 0 CHECK (frontier>=0),
        status TEXT NOT NULL CHECK (status IN ('pending','partial','blocked','verified')),
        PRIMARY KEY (sweep_id,descriptor_name),
        FOREIGN KEY (sweep_id) REFERENCES sec_recon_runs(run_id)
    )""",
    """CREATE TABLE IF NOT EXISTS main.sec_recon_work (
        work_kind TEXT NOT NULL CHECK (work_kind='accession_discovery_v1'),
        accession TEXT NOT NULL, status TEXT NOT NULL CHECK (status='pending'),
        PRIMARY KEY (work_kind,accession)
    )""",
    """CREATE TABLE IF NOT EXISTS main.sec_recon_quarter_head (
        quarter_scope TEXT NOT NULL PRIMARY KEY, raw_sha TEXT NOT NULL,
        projection_receipt INTEGER NOT NULL, received_at TEXT NOT NULL, comparison_receipt INTEGER NOT NULL,
        FOREIGN KEY (projection_receipt) REFERENCES sec_recon_receipts(id),
        FOREIGN KEY (comparison_receipt) REFERENCES sec_recon_receipts(id)
    )""",
    """CREATE TABLE IF NOT EXISTS main.sec_recon_quarter_delta (
        comparison_id TEXT NOT NULL, cik TEXT NOT NULL, accession TEXT NOT NULL, role TEXT NOT NULL,
        ordinal INTEGER NOT NULL CHECK (ordinal>0), change TEXT NOT NULL CHECK
            (change IN ('added','removed_from_quarter_revision','metadata_changed')),
        old_sha TEXT, new_sha TEXT,
        PRIMARY KEY (comparison_id,cik,accession,role), UNIQUE (comparison_id,ordinal),
        FOREIGN KEY (comparison_id) REFERENCES sec_recon_runs(run_id)
    )""",
    """CREATE TABLE IF NOT EXISTS main.sec_recon_receipts (
        id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, attempt_id TEXT UNIQUE,
        final INTEGER CHECK (final=1), kind TEXT, request TEXT,
        result TEXT NOT NULL, reason TEXT, frontier INTEGER NOT NULL CHECK (frontier>=0),
        processed_at TEXT NOT NULL, payload TEXT NOT NULL,
        family TEXT, scope TEXT, raw_sha TEXT, observation TEXT, received_at TEXT,
        UNIQUE (run_id,final),
        CHECK ((attempt_id IS NOT NULL AND final IS NULL AND request IS NOT NULL)
            OR (attempt_id IS NULL AND final IS NOT NULL AND kind IS NOT NULL AND request IS NULL))
    )""",
    """CREATE INDEX IF NOT EXISTS main.sec_recon_pac_checkpoint
       ON sec_recon_receipts(run_id,frontier,id DESC) WHERE final IS NULL AND result='partial'""",
    """CREATE INDEX IF NOT EXISTS main.sec_recon_page_accounting
       ON sec_recon_receipts(run_id,id DESC)
       WHERE attempt_id IS NOT NULL AND json_extract(request,'$.operation')='page'""",
)


class Reconciliation:
    """Compose B operations without owning a separate connection or transaction."""

    def __init__(self, db: sqlite3.Connection, clock: Callable[[], datetime]) -> None:
        self._ledger = Ledger(db, clock)
        self._stamp: tuple[int, int, int] | None = None
        with _inventory_transaction(db, _TABLES):
            for statement in _SCHEMA:
                db.execute(statement)

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        """Reuse prefix proofs only across this owner's uninterrupted commits."""
        ledger = self._ledger
        conn = ledger.db.connection
        committed = False
        try:
            with _inventory_transaction(conn, _TABLES):
                version = ledger.db.execute("PRAGMA main.data_version").fetchone()[0]
                schema = ledger.db.execute("PRAGMA main.schema_version").fetchone()[0]
                if self._stamp != (version, schema, conn.total_changes):
                    ledger.proofs.clear()
                yield
                # Capture under the lock; an external commit after release invalidates it.
                self._stamp = (version, schema, conn.total_changes)
            committed = True
        finally:
            if not committed:
                self._stamp = None
                ledger.proofs.clear()

    def project_daily(self, step: Step, pin: DailyPin) -> Receipt:
        ledger = self._ledger

        def operation() -> Outcome:
            try:
                daily = read_daily(ledger.db.connection, pin, ledger=ledger)
            except Rejected as exc:
                return Outcome("blocked", reason=exc.reason)
            source = SourceRef("daily", pin.scope, pin.sha, f"A:{pin.receipt_id}", daily.received_at,
                               daily.locator, daily.size, pin.version)
            return project(ledger, step, Projection(source, daily.parsed, daily.count, daily.read))

        with self._transaction():
            return ledger.attempt(
                step, {"operation": "daily", "scope": pin.scope, "sha": pin.sha,
                       "version": pin.version, "a_receipt": pin.receipt_id}, operation,
            )

    def observe_atom(self, step: Step, requested: int, delivery: Delivery) -> Receipt:
        return self._observe(step, "atom", f"atom:{requested}", delivery, sec_recon_atom.MAX_BYTES,
                             lambda: sec_recon_atom.decode_atom(requested, delivery))

    def observe_quarter(self, step: Step, scope: str, as_of: date, delivery: Delivery) -> Receipt:
        return self._observe(step, "quarterly", scope, delivery, sec_recon_quarter_index.MAX_BYTES,
                             lambda: sec_recon_quarter_index.decode_quarter(scope, as_of, delivery),
                             as_of.isoformat())

    def submissions_root(self, step: Step, cik: str, delivery: Delivery) -> Receipt:
        return self._sweep_attempt(
            step, "root", cik, delivery,
            lambda evidence: sec_recon_sweep.start(self._ledger, step, cik, delivery, evidence),
        )

    def compare_quarter(
        self, step: Step, candidate: QuarterPin, baseline: QuarterHead | None,
    ) -> Receipt:
        ledger = self._ledger
        with self._transaction():
            return ledger.attempt(
                step, sec_recon_pac.request(candidate, baseline),
                lambda: sec_recon_pac.compare(ledger, step, candidate, baseline),
            )

    def submissions_page(self, step: Step, name: str, delivery: Delivery) -> Receipt:
        return self._sweep_attempt(
            step, "page", name, delivery,
            lambda evidence: sec_recon_sweep.page(self._ledger, step, name, delivery, evidence),
        )

    def submissions_reread(self, step: Step, delivery: Delivery) -> Receipt:
        return self._sweep_attempt(
            step, "reread", None, delivery,
            lambda evidence: sec_recon_sweep.close(self._ledger, step, delivery, evidence),
        )

    def _sweep_attempt(
        self, step: Step, operation: str, slot: str | None, delivery: Delivery,
        callback: Callable[[Fields], Outcome],
    ) -> Receipt:
        ledger = self._ledger
        evidence = delivery_evidence(delivery, SUBMISSIONS_MAX_BYTES)
        with self._transaction():
            return ledger.attempt(step, {"operation": operation, "slot": slot, "delivery": evidence},
                                  lambda: callback(evidence))

    def _observe(
        self, step: Step, family: str, scope: str, delivery: Delivery, cap: int,
        decode: Callable[[], Decoded], as_of: str | None = None,
    ) -> Receipt:
        ledger = self._ledger
        evidence = delivery_evidence(delivery, cap)

        def operation() -> Outcome:
            try:
                decoded = decode()
            except Rejected as exc:
                ledger.record_observation(family, scope, evidence, accepted=False)
                return Outcome("rejected", reason=exc.reason, data={"observation": evidence, "expected": None})
            ledger.record_observation(family, scope, evidence, accepted=True)
            candidate = from_decoded(family, scope, decoded)
            return project(ledger, step, replace(candidate, context={"as_of": as_of}))

        with self._transaction():
            return ledger.attempt(
                step, {"operation": family, "scope": scope, "as_of": as_of, "delivery": evidence}, operation,
            )
