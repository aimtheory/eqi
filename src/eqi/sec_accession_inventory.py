"""Offline receipt and contiguous prefix for a pinned daily master index."""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from enum import Enum
from typing import Final, Literal

from eqi.daily_index import (
    MASTER_INDEX_MAX_BYTES,
    STRICT_MASTER_INDEX_VERSION,
    InvalidMasterIndex,
    MasterIndexMember,
    iter_strict_master_idx,
    master_idx_url,
)
from eqi.sec_fact_history import ActiveTransaction

MAX_MEMBERS_PER_COMMIT: Final = 5_000
_A_TABLES: Final = (
    "sec_inventory_objects", "sec_inventory_members", "sec_inventory_progress", "sec_inventory_attempts",
)

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS main.sec_inventory_objects (
        scope TEXT NOT NULL, sha256 TEXT NOT NULL, byte_count INTEGER NOT NULL,
        locator TEXT NOT NULL, parser_version TEXT NOT NULL, parsed INTEGER NOT NULL,
        member_count INTEGER NOT NULL, PRIMARY KEY (scope, sha256)
    )""",
    """CREATE TABLE IF NOT EXISTS main.sec_inventory_members (
        scope TEXT NOT NULL, sha256 TEXT NOT NULL, cik TEXT NOT NULL, accession TEXT NOT NULL,
        ordinal INTEGER NOT NULL, role TEXT NOT NULL, company_name TEXT NOT NULL,
        form_type TEXT NOT NULL, filed_date TEXT NOT NULL, archive_path TEXT NOT NULL,
        PRIMARY KEY (scope, sha256, cik, accession), UNIQUE (scope, sha256, ordinal),
        FOREIGN KEY (scope, sha256) REFERENCES sec_inventory_objects (scope, sha256)
    )""",
    """CREATE TABLE IF NOT EXISTS main.sec_inventory_progress (
        scope TEXT NOT NULL, sha256 TEXT NOT NULL, committed INTEGER NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('partial', 'complete')),
        PRIMARY KEY (scope, sha256),
        FOREIGN KEY (scope, sha256) REFERENCES sec_inventory_objects (scope, sha256)
    )""",
    """CREATE TABLE IF NOT EXISTS main.sec_inventory_attempts (
        id INTEGER PRIMARY KEY, scope TEXT NOT NULL, locator TEXT NOT NULL, received_at TEXT NOT NULL,
        transport TEXT NOT NULL, declared_size INTEGER, byte_count INTEGER NOT NULL,
        sha256 TEXT, parser_version TEXT NOT NULL, status TEXT NOT NULL,
        committed INTEGER NOT NULL, expected INTEGER, parsed INTEGER, duplicates INTEGER, reason TEXT
    )""",
)


class TransportVerdict(str, Enum):
    VERIFIED = "verified"
    UNKNOWN = "unknown"
    TRUNCATED = "truncated"


@dataclass(frozen=True, slots=True)
class InventoryReceipt:
    sha256: str | None
    status: Literal["partial", "complete", "quarantined"]
    committed: int = 0
    expected: int | None = None
    parsed: int | None = None
    duplicates: int | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class _Input:
    scope: str
    locator: str
    received_at: str
    transport: TransportVerdict
    declared_size: int | None
    byte_count: int


class AccessionInventory:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._conn = connection
        with _inventory_transaction(connection):
            for statement in _SCHEMA:
                self._conn.execute(statement)

    def ingest_master_index(
        self, raw: bytes, *, scope: str, locator: str, received_at: datetime,
        transport: TransportVerdict, declared_size: int | None,
        max_rows: int = MAX_MEMBERS_PER_COMMIT,
    ) -> InventoryReceipt:
        """Validate the whole revision, then persist at most one bounded batch."""
        if self._conn.in_transaction:
            raise ActiveTransaction()
        if received_at.utcoffset() is None:
            raise ValueError("received_at must be timezone-aware")
        source = _Input(
            scope, locator, received_at.astimezone(timezone.utc).isoformat(),
            transport, declared_size, len(raw),
        )
        digest = hashlib.sha256(raw).hexdigest() if len(raw) <= MASTER_INDEX_MAX_BYTES else None
        try:
            if digest is None:
                raise InvalidMasterIndex("byte_limit")
            _validate_input(source, max_rows)
            members, parsed = _stage_members(raw)
        except InvalidMasterIndex as exc:
            with _inventory_transaction(self._conn):
                return self._record(source, InventoryReceipt(digest, "quarantined", reason=exc.reason))
        with _inventory_transaction(self._conn):
            result = self._append_prefix(source, digest, members, parsed, max_rows)
            return self._record(source, result)

    def _append_prefix(
        self, source: _Input, digest: str, members: list[MasterIndexMember], parsed: int, limit: int,
    ) -> InventoryReceipt:
        key = (source.scope, digest)
        saved = self._conn.execute(
            """SELECT o.parser_version, p.committed FROM main.sec_inventory_objects o
            LEFT JOIN main.sec_inventory_progress p USING (scope, sha256)
            WHERE o.scope=? AND o.sha256=?""", key,
        ).fetchone()
        expected = len(members)
        if saved is None:
            start = 0
            written = self._conn.execute(
                """INSERT INTO main.sec_inventory_objects
                (scope, sha256, byte_count, locator, parser_version, parsed, member_count)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (*key, source.byte_count, source.locator, STRICT_MASTER_INDEX_VERSION, parsed, expected),
            )
            _require_write_count(written, 1, "revision object")
        else:
            version, start = saved
            if version != STRICT_MASTER_INDEX_VERSION:
                return InventoryReceipt(digest, "quarantined", reason="parser_version_mismatch")
            if not isinstance(start, int) or not 0 <= start <= expected:
                raise RuntimeError("Invalid inventory progress for pinned master index")
        end = min(expected, start + limit)
        state: Literal["partial", "complete"] = "complete" if end == expected else "partial"
        if end > start:
            written = self._conn.executemany(
                """INSERT INTO main.sec_inventory_members
                (scope, sha256, cik, accession, ordinal, role, company_name, form_type, filed_date, archive_path)
                VALUES (?, ?, ?, ?, ?, 'index_filer', ?, ?, ?, ?)""",
                (
                    (*key, member.cik, member.accession, ordinal, member.company_name,
                     member.form_type, member.filed_date, member.archive_path)
                    for ordinal, member in enumerate(members[start:end], start=start + 1)
                ),
            )
            _require_write_count(written, end - start, "members")
        if saved is None or end > start:
            written = self._conn.execute(
                """INSERT INTO main.sec_inventory_progress (scope, sha256, committed, state) VALUES (?, ?, ?, ?)
                ON CONFLICT (scope, sha256) DO UPDATE SET committed=excluded.committed, state=excluded.state""",
                (*key, end, state),
            )
            _require_write_count(written, 1, "progress")
        return InventoryReceipt(digest, state, end, expected, parsed, parsed - expected)

    def _record(self, source: _Input, receipt: InventoryReceipt) -> InventoryReceipt:
        written = self._conn.execute(
            """INSERT INTO main.sec_inventory_attempts
            (scope, locator, received_at, transport, declared_size, byte_count, sha256,
             parser_version, status, committed, expected, parsed, duplicates, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (source.scope, source.locator, source.received_at, source.transport.value,
             source.declared_size, source.byte_count, receipt.sha256, STRICT_MASTER_INDEX_VERSION,
             receipt.status, receipt.committed, receipt.expected, receipt.parsed, receipt.duplicates,
             receipt.reason),
        )
        _require_write_count(written, 1, "attempt receipt")
        return receipt


@contextmanager
def _inventory_transaction(
    connection: sqlite3.Connection, additional_tables: tuple[str, ...] = (),
) -> Iterator[None]:
    if connection.in_transaction:
        raise ActiveTransaction()
    connection.execute("BEGIN IMMEDIATE")
    committed = False
    try:
        tables = (*_A_TABLES, *additional_tables)
        slots = ",".join("?" for _ in tables)
        # Acquisition of the write lock precedes inspection of main and TEMP triggers.
        trigger = connection.execute(
            f"""SELECT name FROM (
                SELECT name, tbl_name FROM main.sqlite_master WHERE type='trigger'
                UNION ALL
                SELECT name, tbl_name FROM temp.sqlite_master WHERE type='trigger'
            ) WHERE tbl_name COLLATE NOCASE IN ({slots}) LIMIT 1""",
            tables,
        ).fetchone()
        if trigger is not None:
            raise sqlite3.DatabaseError(f"Unsupported trigger on inventory table: {trigger[0]}")
        yield
        connection.execute("COMMIT")
        committed = True
    finally:
        if not committed and connection.in_transaction:
            connection.execute("ROLLBACK")


def _require_write_count(cursor: sqlite3.Cursor, expected: int, operation: str) -> None:
    if cursor.rowcount != expected:
        raise sqlite3.DatabaseError(
            f"Inventory {operation}: expected {expected} row(s) written, got {cursor.rowcount}",
        )


def _validate_input(source: _Input, limit: int) -> None:
    if type(limit) is not int or not 1 <= limit <= MAX_MEMBERS_PER_COMMIT:
        raise InvalidMasterIndex("commit_limit")
    try:
        day = date.fromisoformat(source.scope.removeprefix("daily:"))
    except ValueError as exc:
        raise InvalidMasterIndex("invalid_scope") from exc
    if source.scope != f"daily:{day.isoformat()}":
        raise InvalidMasterIndex("invalid_scope")
    if source.locator != master_idx_url(day):
        raise InvalidMasterIndex("locator_mismatch")
    if source.transport is not TransportVerdict.VERIFIED:
        raise InvalidMasterIndex("transport_unverified")
    if source.declared_size != source.byte_count:
        raise InvalidMasterIndex("size_mismatch")


def _stage_members(raw: bytes) -> tuple[list[MasterIndexMember], int]:
    unique: dict[tuple[str, str], MasterIndexMember] = {}
    parsed = 0
    for parsed, member in enumerate(iter_strict_master_idx(raw), start=1):
        previous = unique.setdefault((member.cik, member.accession), member)
        if previous != member:
            raise InvalidMasterIndex("conflicting_member")
    return list(unique.values()), parsed
