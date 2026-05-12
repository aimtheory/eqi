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
