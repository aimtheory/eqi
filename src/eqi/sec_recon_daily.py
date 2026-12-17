"""Read a caller-pinned, fully committed A daily revision without rewriting it."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime

from eqi.daily_index import MASTER_INDEX_MAX_BYTES, MASTER_INDEX_MAX_ROWS, STRICT_MASTER_INDEX_VERSION, master_idx_url
from eqi.sec_recon_inputs import Member, Rejected, iso_day, utc
from eqi.sec_recon_receipts import Ledger


@dataclass(frozen=True, slots=True)
class DailyPin:
    scope: str
    sha: str
    version: str
    receipt_id: int


@dataclass(frozen=True, slots=True)
class DailyRevision:
    cursor: sqlite3.Cursor
    pin: DailyPin
    locator: str
    size: int
    parsed: int
    count: int
    received_at: str

    def read(self, start: int, end: int) -> tuple[Member, ...]:
        """Read only a requested ordinal slice, carrying A metadata as a reference."""
        rows = self.cursor.execute(
            """SELECT ordinal,cik,accession,form_type,filed_date,company_name,archive_path
            FROM main.sec_inventory_members WHERE scope=? AND sha256=? AND ordinal>? AND ordinal<=?
            ORDER BY ordinal""",
            (self.pin.scope, self.pin.sha, start, end),
        ).fetchall()
        if [row[0] for row in rows] != list(range(start + 1, end + 1)):
            raise sqlite3.DatabaseError("Invalid A inventory prefix")
        return tuple(Member(cik, acc, "index_filer", form, filed, name=name, path=path)
                     for _, cik, acc, form, filed, name, path in rows)


def read_daily(db: sqlite3.Connection, pin: DailyPin, *, ledger: Ledger | None = None) -> DailyRevision:
    if (not pin.scope.startswith("daily:") or not re.fullmatch(r"[a-f0-9]{64}", pin.sha)
            or type(pin.receipt_id) is not int or pin.receipt_id < 1):
        raise Rejected("daily_pin")
    day = iso_day(pin.scope.removeprefix("daily:"), "daily_pin")
    if pin.version != STRICT_MASTER_INDEX_VERSION:
        raise Rejected("daily_parser")
    cursor = db.cursor()
    cursor.row_factory = None
    if cursor.execute(
        """SELECT COUNT(*) FROM main.sqlite_master WHERE type='table' AND name IN (
          'sec_inventory_objects', 'sec_inventory_members', 'sec_inventory_progress', 'sec_inventory_attempts'
        )""",
    ).fetchone() != (4,):
        raise Rejected("daily_incomplete")
    key = (pin.scope, pin.sha)
    revision = cursor.execute(
        """SELECT o.locator,o.byte_count,o.parsed,o.member_count
        FROM main.sec_inventory_objects o JOIN main.sec_inventory_progress p USING (scope,sha256)
        WHERE o.scope=? AND o.sha256=? AND o.parser_version=?
          AND p.state='complete' AND p.committed=o.member_count""",
        (*key, pin.version),
    ).fetchone()
    if revision is None:
        raise Rejected("daily_incomplete")
    locator, size, parsed, count = revision
    if (not 0 <= size <= MASTER_INDEX_MAX_BYTES or not 0 <= count <= parsed <= MASTER_INDEX_MAX_ROWS
            or locator != master_idx_url(date.fromisoformat(day))):
        raise Rejected("daily_pin")
    receipt = cursor.execute(
        """SELECT received_at FROM main.sec_inventory_attempts WHERE id=? AND scope=? AND sha256=?
        AND parser_version=? AND locator=? AND byte_count=? AND declared_size=? AND transport='verified'
        AND status='complete' AND committed=? AND expected=? AND parsed=? AND duplicates=? AND reason IS NULL""",
        (pin.receipt_id, *key, pin.version, locator, size, size, count, count, parsed, parsed - count),
    ).fetchone()
    if receipt is None:
        raise Rejected("daily_receipt")
    proof = ("A", *key)
    if ledger is None or ledger.proofs.get(proof) != count:
        prefix = cursor.execute(
            """SELECT COUNT(*),MIN(ordinal),MAX(ordinal),COALESCE(SUM(role!='index_filer'),0)
               FROM main.sec_inventory_members WHERE scope=? AND sha256=?""", key,
        ).fetchone()
        if prefix != (count, 1 if count else None, count or None, 0):
            raise Rejected("daily_prefix")
        if ledger is not None:
            ledger.remember(proof, count)
    try:
        received = utc(datetime.fromisoformat(receipt[0]), "daily_receipt")
    except ValueError as exc:
        raise Rejected("daily_receipt") from exc
    return DailyRevision(cursor, pin, locator, size, parsed, count, received)
