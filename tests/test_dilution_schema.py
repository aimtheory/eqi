from __future__ import annotations

import sqlite3
from pathlib import Path

from eqi.dilution_schema import DilutionSchema


def test_registrations_schema_migration_adds_dollar_capacity_columns(tmp_path: Path) -> None:
    db_path = tmp_path / "eqi.sqlite"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE registrations (
                registration_id INTEGER PRIMARY KEY AUTOINCREMENT,
                cik TEXT NOT NULL,
                ticker TEXT,
                accession TEXT NOT NULL,
                form_type TEXT NOT NULL,
                filed_date TEXT,
                status TEXT NOT NULL,
                total_shares_registered REAL,
                shares_remaining REAL,
                effective_date TEXT,
                expiration_date TEXT,
                extracted_facts_json TEXT,
                confidence REAL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        conn.commit()
    finally:
        conn.close()

    schema = DilutionSchema(str(db_path))
    try:
        cols = schema._conn.execute("PRAGMA table_info(registrations)").fetchall()
        names = {str(row["name"]) for row in cols}
        assert "total_dollar_registered" in names
        assert "dollar_remaining" in names
    finally:
        schema.close()


def test_update_warrant_underlying_persists_fields(tmp_path: Path) -> None:
    schema = DilutionSchema(str(tmp_path / "eqi.sqlite"))
    try:
        warrant_id = schema.insert_warrant(
            cik="0001234567",
            ticker="TEST",
            accession="0001234567-25-000001",
            issued_date="2025-01-01",
            status="ACTIVE",
        )
        assert warrant_id is not None

        schema.update_warrant_underlying(
            int(warrant_id),
            shares_underlying=11_300_000.0,
            confidence=0.9,
            extracted_facts_json='{"parser_version":"warrant_underlying_hydrator_v1"}',
        )
        row = schema.get_warrant_by_id(int(warrant_id))
        assert row is not None
        assert row["shares_underlying"] == 11_300_000.0
        assert row["confidence"] == 0.9
        assert row["extracted_facts_json"] is not None
    finally:
        schema.close()
