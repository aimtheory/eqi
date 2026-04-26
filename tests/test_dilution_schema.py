from importlib import import_module
import sqlite3
import threading
import time
from pathlib import Path


DilutionSchema = import_module("eqi.dilution_schema").DilutionSchema


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {str(row[0]) for row in rows}


def _index_names(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA index_list('{table}')").fetchall()
    return {str(row[1]) for row in rows}


def test_schema_creates_all_tables_and_indexes(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    schema = DilutionSchema(db_path)
    try:
        assert {
            "dilution_scores",
            "issuer_state",
            "offerings",
            "registrations",
            "warrants",
            "convertibles",
        }.issubset(_table_names(schema._conn))
        assert "idx_dilution_scores_cik" in _index_names(schema._conn, "dilution_scores")
        assert "idx_dilution_scores_pit" in _index_names(schema._conn, "dilution_scores")
        assert "idx_issuer_state_cik" in _index_names(schema._conn, "issuer_state")
        assert "idx_issuer_state_pit" in _index_names(schema._conn, "issuer_state")
        assert "idx_offerings_cik" in _index_names(schema._conn, "offerings")
        assert "idx_offerings_accession" in _index_names(schema._conn, "offerings")
        assert "idx_registrations_cik" in _index_names(schema._conn, "registrations")
        assert "idx_registrations_accession" in _index_names(schema._conn, "registrations")
        assert "idx_warrants_cik" in _index_names(schema._conn, "warrants")
        assert "idx_convertibles_cik" in _index_names(schema._conn, "convertibles")
    finally:
        schema.close()


def test_dilution_score_versioning_and_pit(tmp_path: Path) -> None:
    schema = DilutionSchema(str(tmp_path / "eqi.sqlite"))
    try:
        first_id = schema.insert_dilution_score(
            "0000123456",
            "ACME",
            {
                "offering_ability": 10,
                "dilution_pct": 20,
                "offering_frequency": 30,
                "cash_need": 40,
                "warrant_exercise_risk": 50,
            },
            "High",
            "v1",
            '{"offering_ability":1,"dilution_pct":1,"offering_frequency":1,"cash_need":1,"warrant_exercise_risk":1}',
            '{"source":"seed"}',
        )
        assert first_id is not None
        first = schema.get_dilution_score_by_id(first_id)
        assert first is not None
        assert first["version"] == 1

        time.sleep(1.1)
        second_id = schema.insert_dilution_score(
            "0000123456",
            "ACME2",
            {
                "offering_ability": 11,
                "dilution_pct": 21,
                "offering_frequency": 31,
                "cash_need": 41,
                "warrant_exercise_risk": 51,
            },
            "Medium",
            "v2",
            '{"offering_ability":1,"dilution_pct":1,"offering_frequency":1,"cash_need":1,"warrant_exercise_risk":1}',
            None,
        )
        assert second_id is not None
        latest = schema.get_latest_dilution_score("0000123456")
        assert latest is not None
        assert latest["score_id"] == second_id
        assert latest["version"] == 2
        assert schema.get_dilution_score_pit("0000123456", int(first["effective_from"]))["score_id"] == first_id
        assert schema.list_dilution_scores("0000123456", 10)[0]["score_id"] == second_id
        old = schema.get_dilution_score_by_id(first_id)
        new = schema.get_dilution_score_by_id(second_id)
        assert old is not None and new is not None
        assert old["effective_until"] is not None
        assert old["superseded_by"] == second_id
        assert new["effective_until"] is None
    finally:
        schema.close()


def test_issuer_state_versioning_and_pit(tmp_path: Path) -> None:
    schema = DilutionSchema(str(tmp_path / "eqi.sqlite"))
    try:
        first_id = schema.insert_issuer_state(
            "0000123456",
            "ACME",
            {
                "shares_outstanding": 100.0,
                "cash_on_hand": 50.0,
                "burn_rate": 5.0,
                "cash_runway_months": 10.0,
            },
        )
        assert first_id is not None
        first = schema.get_latest_issuer_state("0000123456")
        assert first is not None

        time.sleep(1.1)
        second_id = schema.insert_issuer_state(
            "0000123456",
            "ACME2",
            {
                "shares_outstanding": 101.0,
                "cash_on_hand": 49.0,
                "burn_rate": 6.0,
                "cash_runway_months": 9.0,
            },
        )
        assert second_id is not None
        latest = schema.get_latest_issuer_state("0000123456")
        assert latest is not None
        assert latest["state_id"] == second_id
        assert latest["version"] == 2
        assert schema.get_issuer_state_pit("0000123456", int(first["effective_from"]))["state_id"] == first_id
        old = schema.get_issuer_state_by_id(first_id)
        new = schema.get_issuer_state_by_id(second_id)
        assert old is not None and new is not None
        assert old["effective_until"] is not None
        assert old["superseded_by"] == second_id
        assert new["effective_until"] is None
    finally:
        schema.close()


def test_standard_table_crud(tmp_path: Path) -> None:
    schema = DilutionSchema(str(tmp_path / "eqi.sqlite"))
    try:
        offering_id = schema.insert_offering("0000123456", "ACME", "0001", "S-1", "2026-01-29", "FILED", shares_offered=1.0)
        registration_id = schema.insert_registration(
            "0000123456",
            "ACME",
            "0002",
            "S-3",
            "2026-01-29",
            "FILED",
            total_shares_registered=2.0,
            shares_remaining=1.5,
        )
        warrant_id = schema.insert_warrant("0000123456", "ACME", "0003", "2026-01-29", "ISSUANCE", shares_underlying=3.0)
        convertible_id = schema.insert_convertible("0000123456", "ACME", "0004", "2026-01-29", principal_amount=4.0)
        assert offering_id and registration_id and warrant_id and convertible_id

        schema.update_offering_status(offering_id, "EFFECTIVE")
        schema.update_registration_shares_remaining(registration_id, 1.0)

        offering = schema.get_offering_by_id(offering_id)
        registration = schema.get_registration_by_id(registration_id)
        warrant = schema.get_warrant_by_id(warrant_id)
        convertible = schema.get_convertible_by_id(convertible_id)

        assert offering is not None and offering["status"] == "EFFECTIVE"
        assert registration is not None and registration["shares_remaining"] == 1.0
        assert warrant is not None and warrant["status"] == "ISSUANCE"
        assert convertible is not None and convertible["principal_amount"] == 4.0

        assert len(schema.list_offerings("0000123456")) == 1
        assert len(schema.list_registrations("0000123456")) == 1
        assert len(schema.list_warrants("0000123456")) == 1
        assert len(schema.list_convertibles("0000123456")) == 1
    finally:
        schema.close()


def test_retry_locked_write_for_versioned_insert(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    schema = DilutionSchema(db_path)
    locker = sqlite3.connect(db_path, timeout=1.0, check_same_thread=False)
    locker.execute("PRAGMA journal_mode=WAL")
    locker.execute("BEGIN IMMEDIATE")

    errors: list[Exception] = []
    result: list[int | None] = []

    def writer() -> None:
        try:
            result.append(
                schema.insert_dilution_score(
                    "0000123456",
                    "ACME",
                    {"offering_ability": 10},
                    "Low",
                    "v1",
                    '{"offering_ability":1}',
                    None,
                )
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=writer)
    thread.start()
    time.sleep(0.2)
    locker.commit()
    thread.join(timeout=5)

    assert not errors
    assert result and result[0] is not None
    assert schema.get_latest_dilution_score("0000123456") is not None

    locker.close()
    schema.close()
