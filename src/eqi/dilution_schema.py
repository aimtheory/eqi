from __future__ import annotations

import json
import sqlite3
import threading
import time
from typing import Any, Callable, TypeVar

_SQLITE_BUSY_TIMEOUT_MS = 1500
_SQLITE_WRITE_RETRY_DELAYS_SECONDS = (0.05, 0.1, 0.2, 0.4, 0.8)
_T = TypeVar("_T")
_SCHEMA_INIT_LOCK = threading.Lock()
_SCHEMA_INITIALIZED_DB_PATHS: set[str] = set()


def _is_locked_operational_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "database is locked" in msg or "database schema is locked" in msg


class DilutionSchema:
    def __init__(self, db_path: str) -> None:
        self.ensure_schema_initialized(db_path)
        self._conn = sqlite3.connect(
            db_path,
            check_same_thread=False,
            timeout=max(5.0, _SQLITE_BUSY_TIMEOUT_MS / 1000.0),
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
        self._conn.execute("PRAGMA synchronous=NORMAL")

    @classmethod
    def ensure_schema_initialized(cls, db_path: str) -> None:
        if db_path in _SCHEMA_INITIALIZED_DB_PATHS:
            return
        with _SCHEMA_INIT_LOCK:
            if db_path in _SCHEMA_INITIALIZED_DB_PATHS:
                return
            conn = sqlite3.connect(
                db_path,
                check_same_thread=False,
                timeout=max(5.0, _SQLITE_BUSY_TIMEOUT_MS / 1000.0),
            )
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
                conn.execute("PRAGMA synchronous=NORMAL")
                cls._init_schema_on_conn(conn)
            finally:
                conn.close()
            _SCHEMA_INITIALIZED_DB_PATHS.add(db_path)

    @staticmethod
    def _init_schema_on_conn(conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS dilution_scores (
                score_id INTEGER PRIMARY KEY AUTOINCREMENT,
                cik TEXT NOT NULL,
                ticker TEXT,
                version INTEGER NOT NULL DEFAULT 1,
                effective_from INTEGER NOT NULL,
                effective_until INTEGER,
                superseded_by INTEGER,
                offering_ability REAL,
                dilution_pct REAL,
                offering_frequency REAL,
                cash_need REAL,
                warrant_exercise_risk REAL,
                composite_score REAL,
                rating TEXT,
                score_version_id TEXT NOT NULL,
                weights_json TEXT NOT NULL,
                raw_inputs_json TEXT,
                created_at INTEGER NOT NULL,
                UNIQUE(cik, version)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS issuer_state (
                state_id INTEGER PRIMARY KEY AUTOINCREMENT,
                cik TEXT NOT NULL,
                ticker TEXT,
                version INTEGER NOT NULL DEFAULT 1,
                effective_from INTEGER NOT NULL,
                effective_until INTEGER,
                superseded_by INTEGER,
                shares_outstanding REAL,
                shares_authorized REAL,
                float_shares REAL,
                cash_on_hand REAL,
                burn_rate REAL,
                cash_runway_months REAL,
                active_offering_id INTEGER,
                active_registration_id INTEGER,
                outstanding_warrants_count INTEGER,
                hydration_provenance_json TEXT,
                created_at INTEGER NOT NULL,
                UNIQUE(cik, version)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS offerings (
                offering_id INTEGER PRIMARY KEY AUTOINCREMENT,
                cik TEXT NOT NULL,
                ticker TEXT,
                accession TEXT NOT NULL,
                form_type TEXT NOT NULL,
                filed_date TEXT,
                status TEXT NOT NULL,
                shares_offered REAL,
                price_per_share REAL,
                gross_proceeds REAL,
                net_proceeds REAL,
                prior_offering_id INTEGER,
                extracted_facts_json TEXT,
                confidence REAL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS registrations (
                registration_id INTEGER PRIMARY KEY AUTOINCREMENT,
                cik TEXT NOT NULL,
                ticker TEXT,
                accession TEXT NOT NULL,
                form_type TEXT NOT NULL,
                filed_date TEXT,
                status TEXT NOT NULL,
                total_shares_registered REAL,
                shares_remaining REAL,
                total_dollar_registered REAL,
                dollar_remaining REAL,
                effective_date TEXT,
                expiration_date TEXT,
                extracted_facts_json TEXT,
                confidence REAL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS warrants (
                warrant_id INTEGER PRIMARY KEY AUTOINCREMENT,
                cik TEXT NOT NULL,
                ticker TEXT,
                accession TEXT NOT NULL,
                issued_date TEXT,
                status TEXT NOT NULL,
                shares_underlying REAL,
                exercise_price REAL,
                expiration_date TEXT,
                intrinsic_value REAL,
                extracted_facts_json TEXT,
                confidence REAL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS convertibles (
                convertible_id INTEGER PRIMARY KEY AUTOINCREMENT,
                cik TEXT NOT NULL,
                ticker TEXT,
                accession TEXT NOT NULL,
                issued_date TEXT,
                principal_amount REAL,
                conversion_price REAL,
                conversion_ratio REAL,
                maturity_date TEXT,
                extracted_facts_json TEXT,
                confidence REAL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_dilution_scores_cik ON dilution_scores(cik, version)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_dilution_scores_current_lookup ON dilution_scores(cik, effective_until, version DESC, score_id DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_dilution_scores_pit ON dilution_scores(cik, effective_from, effective_until)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_issuer_state_cik ON issuer_state(cik, version)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_issuer_state_pit ON issuer_state(cik, effective_from, effective_until)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_offerings_cik ON offerings(cik)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_offerings_accession ON offerings(accession)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_registrations_cik ON registrations(cik)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_registrations_accession ON registrations(accession)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_warrants_cik ON warrants(cik)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_convertibles_cik ON convertibles(cik)")
        DilutionSchema._migrate_issuer_state_schema_if_needed(conn)
        DilutionSchema._migrate_registrations_schema_if_needed(conn)
        conn.commit()

    @staticmethod
    def _issuer_state_columns_on_conn(conn: sqlite3.Connection) -> set[str]:
        rows = conn.execute("PRAGMA table_info(issuer_state)").fetchall()
        return {str(row["name"]) for row in rows if row and row["name"]}

    @staticmethod
    def _migrate_issuer_state_schema_if_needed(conn: sqlite3.Connection) -> None:
        cols = DilutionSchema._issuer_state_columns_on_conn(conn)
        if not cols:
            return
        if "hydration_provenance_json" not in cols:
            conn.execute("ALTER TABLE issuer_state ADD COLUMN hydration_provenance_json TEXT")

    @staticmethod
    def _registrations_columns_on_conn(conn: sqlite3.Connection) -> set[str]:
        rows = conn.execute("PRAGMA table_info(registrations)").fetchall()
        return {str(row["name"]) for row in rows if row and row["name"]}

    @staticmethod
    def _migrate_registrations_schema_if_needed(conn: sqlite3.Connection) -> None:
        cols = DilutionSchema._registrations_columns_on_conn(conn)
        if not cols:
            return
        if "total_dollar_registered" not in cols:
            conn.execute("ALTER TABLE registrations ADD COLUMN total_dollar_registered REAL")
        if "dollar_remaining" not in cols:
            conn.execute("ALTER TABLE registrations ADD COLUMN dollar_remaining REAL")

    def _init_schema(self) -> None:
        self._init_schema_on_conn(self._conn)

    def _retry_locked_write(self, op: Callable[[], _T]) -> _T:
        for attempt in range(len(_SQLITE_WRITE_RETRY_DELAYS_SECONDS) + 1):
            try:
                return op()
            except sqlite3.OperationalError as exc:
                self._conn.rollback()
                if not _is_locked_operational_error(exc) or attempt >= len(_SQLITE_WRITE_RETRY_DELAYS_SECONDS):
                    raise
                time.sleep(_SQLITE_WRITE_RETRY_DELAYS_SECONDS[attempt])
        raise RuntimeError("unreachable")

    def _write(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        def op() -> sqlite3.Cursor:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur

        return self._retry_locked_write(op)

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row else None

    @staticmethod
    def _normalize_cik(cik: str | None) -> str:
        return (cik or "").strip()

    @staticmethod
    def _json_or_none(value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, str):
            return value
        return json.dumps(value)

    @staticmethod
    def _composite_score(sub_scores: dict[str, Any], weights_json: str | None) -> float | None:
        explicit = sub_scores.get("composite_score")
        if isinstance(explicit, (int, float)):
            return float(explicit)

        scores = {
            key: sub_scores.get(key)
            for key in ("offering_ability", "dilution_pct", "offering_frequency", "cash_need", "warrant_exercise_risk")
            if sub_scores.get(key) is not None
        }
        if not scores:
            return None

        try:
            weights = json.loads(weights_json) if weights_json else {}
        except json.JSONDecodeError:
            weights = {}
        if isinstance(weights, dict) and weights:
            weighted_total = 0.0
            weight_sum = 0.0
            for key, score in scores.items():
                weight = weights.get(key, 0)
                if isinstance(score, (int, float)) and isinstance(weight, (int, float)) and float(weight) > 0:
                    score_value = float(score)
                    weight_value = float(weight)
                    weighted_total += score_value * weight_value
                    weight_sum += weight_value
            if weight_sum > 0:
                return weighted_total / weight_sum

        numeric_values = [float(v) for v in scores.values() if isinstance(v, (int, float))]
        if not numeric_values:
            return None
        return sum(numeric_values) / len(numeric_values)

    def insert_dilution_score(
        self,
        cik: str,
        ticker: str | None,
        sub_scores: dict[str, Any] | None,
        rating: str | None,
        score_version_id: str,
        weights_json: str,
        raw_inputs_json: str | None,
    ) -> int | None:
        cik_norm = self._normalize_cik(cik)
        if not cik_norm or not score_version_id or not weights_json:
            return None
        sub_scores = sub_scores or {}

        def op() -> int | None:
            now = int(time.time())
            self._conn.execute("BEGIN IMMEDIATE")
            current = self._conn.execute(
                """
                SELECT *
                FROM dilution_scores
                WHERE cik = ? AND effective_until IS NULL
                ORDER BY version DESC, score_id DESC
                LIMIT 1
                """,
                (cik_norm,),
            ).fetchone()
            if current:
                version = int(current["version"] or 1) + 1
                effective_from = now
            else:
                prev = self._conn.execute(
                    "SELECT COALESCE(MAX(version), 0) AS max_version FROM dilution_scores WHERE cik = ?",
                    (cik_norm,),
                ).fetchone()
                version = int(prev["max_version"] or 0) + 1 if prev else 1
                effective_from = int(sub_scores.get("effective_from") or now)

            cur = self._conn.execute(
                """
                INSERT INTO dilution_scores (
                    cik,
                    ticker,
                    version,
                    effective_from,
                    effective_until,
                    superseded_by,
                    offering_ability,
                    dilution_pct,
                    offering_frequency,
                    cash_need,
                    warrant_exercise_risk,
                    composite_score,
                    rating,
                    score_version_id,
                    weights_json,
                    raw_inputs_json,
                    created_at
                )
                VALUES (?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cik_norm,
                    ticker,
                    version,
                    effective_from,
                    sub_scores.get("offering_ability"),
                    sub_scores.get("dilution_pct"),
                    sub_scores.get("offering_frequency"),
                    sub_scores.get("cash_need"),
                    sub_scores.get("warrant_exercise_risk"),
                    self._composite_score(sub_scores, weights_json),
                    rating,
                    score_version_id,
                    weights_json,
                    self._json_or_none(raw_inputs_json),
                    now,
                ),
            )
            new_id = int(cur.lastrowid or 0)
            if current:
                self._conn.execute(
                    "UPDATE dilution_scores SET effective_until = ?, superseded_by = ? WHERE score_id = ?",
                    (effective_from, new_id, int(current["score_id"])),
                )
            self._conn.commit()
            return new_id

        return self._retry_locked_write(op)

    def get_dilution_score_by_id(self, score_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM dilution_scores WHERE score_id = ?", (int(score_id),)).fetchone()
        return self._row_to_dict(row)

    def get_latest_dilution_score(self, cik: str) -> dict[str, Any] | None:
        cik_norm = self._normalize_cik(cik)
        if not cik_norm:
            return None
        row = self._conn.execute(
            """
            SELECT *
            FROM dilution_scores
            WHERE cik = ? AND effective_until IS NULL
            ORDER BY version DESC, score_id DESC
            LIMIT 1
            """,
            (cik_norm,),
        ).fetchone()
        return self._row_to_dict(row)

    def get_dilution_score_pit(self, cik: str, as_of_timestamp: int) -> dict[str, Any] | None:
        cik_norm = self._normalize_cik(cik)
        if not cik_norm:
            return None
        row = self._conn.execute(
            """
            SELECT *
            FROM dilution_scores
            WHERE cik = ?
              AND effective_from <= ?
              AND (effective_until IS NULL OR effective_until > ?)
            ORDER BY version DESC, score_id DESC
            LIMIT 1
            """,
            (cik_norm, int(as_of_timestamp), int(as_of_timestamp)),
        ).fetchone()
        return self._row_to_dict(row)

    def list_dilution_scores(self, cik: str, limit: int) -> list[dict[str, Any]]:
        cik_norm = self._normalize_cik(cik)
        if not cik_norm:
            return []
        rows = self._conn.execute(
            """
            SELECT *
            FROM dilution_scores
            WHERE cik = ? AND effective_until IS NULL
            ORDER BY version DESC, score_id DESC
            LIMIT ?
            """,
            (cik_norm, int(limit)),
        ).fetchall()
        return [dict(row) for row in rows]

    def list_offerings_pit(self, cik: str, as_of_date: str) -> list[dict[str, Any]]:
        cik_norm = self._normalize_cik(cik)
        as_of_norm = (as_of_date or "").strip()
        if not cik_norm or not as_of_norm:
            return []
        rows = self._conn.execute(
            """
            SELECT *
            FROM offerings
            WHERE cik = ?
              AND filed_date <= ?
              AND status != 'WITHDRAWN'
            ORDER BY filed_date DESC, updated_at DESC, offering_id DESC
            """,
            (cik_norm, as_of_norm),
        ).fetchall()
        return [dict(row) for row in rows]

    def list_registrations_pit(self, cik: str, as_of_date: str) -> list[dict[str, Any]]:
        cik_norm = self._normalize_cik(cik)
        as_of_norm = (as_of_date or "").strip()
        if not cik_norm or not as_of_norm:
            return []
        rows = self._conn.execute(
            """
            SELECT *
            FROM registrations
            WHERE cik = ?
              AND filed_date <= ?
              AND status != 'WITHDRAWN'
            ORDER BY filed_date DESC, updated_at DESC, registration_id DESC
            """,
            (cik_norm, as_of_norm),
        ).fetchall()
        return [dict(row) for row in rows]

    def list_warrants_pit(self, cik: str, as_of_date: str) -> list[dict[str, Any]]:
        cik_norm = self._normalize_cik(cik)
        as_of_norm = (as_of_date or "").strip()
        if not cik_norm or not as_of_norm:
            return []
        rows = self._conn.execute(
            """
            SELECT *
            FROM warrants
            WHERE cik = ?
              AND issued_date <= ?
            ORDER BY issued_date DESC, updated_at DESC, warrant_id DESC
            """,
            (cik_norm, as_of_norm),
        ).fetchall()
        return [dict(row) for row in rows]

    def list_convertibles_pit(self, cik: str, as_of_date: str) -> list[dict[str, Any]]:
        cik_norm = self._normalize_cik(cik)
        as_of_norm = (as_of_date or "").strip()
        if not cik_norm or not as_of_norm:
            return []
        rows = self._conn.execute(
            """
            SELECT *
            FROM convertibles
            WHERE cik = ?
              AND issued_date <= ?
            ORDER BY issued_date DESC, updated_at DESC, convertible_id DESC
            """,
            (cik_norm, as_of_norm),
        ).fetchall()
        return [dict(row) for row in rows]

    def insert_issuer_state(self, cik: str, ticker: str | None, state_data: dict[str, Any] | None) -> int | None:
        cik_norm = self._normalize_cik(cik)
        if not cik_norm:
            return None
        state_data = state_data or {}

        def op() -> int | None:
            now = int(time.time())
            self._conn.execute("BEGIN IMMEDIATE")
            current = self._conn.execute(
                """
                SELECT *
                FROM issuer_state
                WHERE cik = ? AND effective_until IS NULL
                ORDER BY version DESC, state_id DESC
                LIMIT 1
                """,
                (cik_norm,),
            ).fetchone()
            if current:
                version = int(current["version"] or 1) + 1
                effective_from = now
            else:
                prev = self._conn.execute(
                    "SELECT COALESCE(MAX(version), 0) AS max_version FROM issuer_state WHERE cik = ?",
                    (cik_norm,),
                ).fetchone()
                version = int(prev["max_version"] or 0) + 1 if prev else 1
                effective_from = int(state_data.get("effective_from") or now)

            cur = self._conn.execute(
                """
                INSERT INTO issuer_state (
                    cik,
                    ticker,
                    version,
                    effective_from,
                    effective_until,
                    superseded_by,
                    shares_outstanding,
                    shares_authorized,
                    float_shares,
                    cash_on_hand,
                    burn_rate,
                    cash_runway_months,
                    active_offering_id,
                    active_registration_id,
                    outstanding_warrants_count,
                    hydration_provenance_json,
                    created_at
                )
                VALUES (?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cik_norm,
                    ticker,
                    version,
                    effective_from,
                    state_data.get("shares_outstanding"),
                    state_data.get("shares_authorized"),
                    state_data.get("float_shares"),
                    state_data.get("cash_on_hand"),
                    state_data.get("burn_rate"),
                    state_data.get("cash_runway_months"),
                    state_data.get("active_offering_id"),
                    state_data.get("active_registration_id"),
                    state_data.get("outstanding_warrants_count"),
                    self._json_or_none(state_data.get("hydration_provenance_json")),
                    now,
                ),
            )
            new_id = int(cur.lastrowid or 0)
            if current:
                self._conn.execute(
                    "UPDATE issuer_state SET effective_until = ?, superseded_by = ? WHERE state_id = ?",
                    (effective_from, new_id, int(current["state_id"])),
                )
            self._conn.commit()
            return new_id

        return self._retry_locked_write(op)

    def upsert_issuer_state_if_changed(self, cik: str, ticker: str | None, state_data: dict[str, Any] | None) -> int | None:
        cik_norm = self._normalize_cik(cik)
        if not cik_norm:
            return None
        state_data = state_data or {}

        def _canon(value: Any) -> Any:
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return float(value)
            return value

        compare_keys = (
            "ticker",
            "shares_outstanding",
            "shares_authorized",
            "float_shares",
            "cash_on_hand",
            "burn_rate",
            "cash_runway_months",
            "active_offering_id",
            "active_registration_id",
            "outstanding_warrants_count",
            "hydration_provenance_json",
        )
        current = self.get_latest_issuer_state(cik_norm)
        target = {
            "ticker": ticker,
            "shares_outstanding": state_data.get("shares_outstanding"),
            "shares_authorized": state_data.get("shares_authorized"),
            "float_shares": state_data.get("float_shares"),
            "cash_on_hand": state_data.get("cash_on_hand"),
            "burn_rate": state_data.get("burn_rate"),
            "cash_runway_months": state_data.get("cash_runway_months"),
            "active_offering_id": state_data.get("active_offering_id"),
            "active_registration_id": state_data.get("active_registration_id"),
            "outstanding_warrants_count": state_data.get("outstanding_warrants_count"),
            "hydration_provenance_json": self._json_or_none(state_data.get("hydration_provenance_json")),
        }
        if current:
            unchanged = all(_canon(current.get(key)) == _canon(target.get(key)) for key in compare_keys)
            if unchanged:
                state_id = current.get("state_id")
                return int(state_id) if isinstance(state_id, int) else None
        return self.insert_issuer_state(cik_norm, ticker, state_data)

    def get_issuer_state_by_id(self, state_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM issuer_state WHERE state_id = ?", (int(state_id),)).fetchone()
        return self._row_to_dict(row)

    def get_latest_issuer_state(self, cik: str) -> dict[str, Any] | None:
        cik_norm = self._normalize_cik(cik)
        if not cik_norm:
            return None
        row = self._conn.execute(
            """
            SELECT *
            FROM issuer_state
            WHERE cik = ? AND effective_until IS NULL
            ORDER BY version DESC, state_id DESC
            LIMIT 1
            """,
            (cik_norm,),
        ).fetchone()
        return self._row_to_dict(row)

    def get_issuer_state_pit(self, cik: str, as_of_timestamp: int) -> dict[str, Any] | None:
        cik_norm = self._normalize_cik(cik)
        if not cik_norm:
            return None
        row = self._conn.execute(
            """
            SELECT *
            FROM issuer_state
            WHERE cik = ?
              AND effective_from <= ?
              AND (effective_until IS NULL OR effective_until > ?)
            ORDER BY version DESC, state_id DESC
            LIMIT 1
            """,
            (cik_norm, int(as_of_timestamp), int(as_of_timestamp)),
        ).fetchone()
        return self._row_to_dict(row)

    def insert_offering(
        self,
        cik: str,
        ticker: str | None,
        accession: str,
        form_type: str,
        filed_date: str | None = None,
        status: str | None = None,
        *,
        shares_offered: float | None = None,
        price_per_share: float | None = None,
        gross_proceeds: float | None = None,
        net_proceeds: float | None = None,
        prior_offering_id: int | None = None,
        extracted_facts_json: str | None = None,
        confidence: float | None = None,
    ) -> int | None:
        cik_norm = self._normalize_cik(cik)
        accession_norm = (accession or "").strip()
        form_type_norm = (form_type or "").strip()
        status_norm = (status or "").strip()
        if not cik_norm or not accession_norm or not form_type_norm or not status_norm:
            return None
        now = int(time.time())
        cur = self._write(
            """
            INSERT INTO offerings (
                cik,
                ticker,
                accession,
                form_type,
                filed_date,
                status,
                shares_offered,
                price_per_share,
                gross_proceeds,
                net_proceeds,
                prior_offering_id,
                extracted_facts_json,
                confidence,
                created_at,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cik_norm,
                ticker,
                accession_norm,
                form_type_norm,
                filed_date,
                status_norm,
                shares_offered,
                price_per_share,
                gross_proceeds,
                net_proceeds,
                prior_offering_id,
                self._json_or_none(extracted_facts_json),
                confidence,
                now,
                now,
            ),
        )
        return int(cur.lastrowid or 0)

    def get_offering_by_id(self, offering_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM offerings WHERE offering_id = ?", (int(offering_id),)).fetchone()
        return self._row_to_dict(row)

    def list_offerings(self, cik: str) -> list[dict[str, Any]]:
        cik_norm = self._normalize_cik(cik)
        if not cik_norm:
            return []
        rows = self._conn.execute(
            "SELECT * FROM offerings WHERE cik = ? ORDER BY created_at DESC, offering_id DESC",
            (cik_norm,),
        ).fetchall()
        return [dict(row) for row in rows]

    def update_offering_status(self, offering_id: int, status: str) -> None:
        status_norm = (status or "").strip()
        if not status_norm:
            return
        now = int(time.time())
        self._write(
            "UPDATE offerings SET status = ?, updated_at = ? WHERE offering_id = ?",
            (status_norm, now, int(offering_id)),
        )

    def insert_registration(
        self,
        cik: str,
        ticker: str | None,
        accession: str,
        form_type: str,
        filed_date: str | None = None,
        status: str | None = None,
        *,
        total_shares_registered: float | None = None,
        shares_remaining: float | None = None,
        total_dollar_registered: float | None = None,
        dollar_remaining: float | None = None,
        effective_date: str | None = None,
        expiration_date: str | None = None,
        extracted_facts_json: str | None = None,
        confidence: float | None = None,
    ) -> int | None:
        cik_norm = self._normalize_cik(cik)
        accession_norm = (accession or "").strip()
        form_type_norm = (form_type or "").strip()
        status_norm = (status or "").strip()
        if not cik_norm or not accession_norm or not form_type_norm or not status_norm:
            return None
        now = int(time.time())
        cur = self._write(
            """
            INSERT INTO registrations (
                cik,
                ticker,
                accession,
                form_type,
                filed_date,
                status,
                total_shares_registered,
                shares_remaining,
                total_dollar_registered,
                dollar_remaining,
                effective_date,
                expiration_date,
                extracted_facts_json,
                confidence,
                created_at,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cik_norm,
                ticker,
                accession_norm,
                form_type_norm,
                filed_date,
                status_norm,
                total_shares_registered,
                shares_remaining,
                total_dollar_registered,
                dollar_remaining,
                effective_date,
                expiration_date,
                self._json_or_none(extracted_facts_json),
                confidence,
                now,
                now,
            ),
        )
        return int(cur.lastrowid or 0)

    def get_registration_by_id(self, registration_id: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM registrations WHERE registration_id = ?",
            (int(registration_id),),
        ).fetchone()
        return self._row_to_dict(row)

    def list_registrations(self, cik: str) -> list[dict[str, Any]]:
        cik_norm = self._normalize_cik(cik)
        if not cik_norm:
            return []
        rows = self._conn.execute(
            "SELECT * FROM registrations WHERE cik = ? ORDER BY created_at DESC, registration_id DESC",
            (cik_norm,),
        ).fetchall()
        return [dict(row) for row in rows]

    def update_registration_shares_remaining(self, registration_id: int, shares_remaining: float | None) -> None:
        now = int(time.time())
        self._write(
            "UPDATE registrations SET shares_remaining = ?, updated_at = ? WHERE registration_id = ?",
            (shares_remaining, now, int(registration_id)),
        )

    def insert_warrant(
        self,
        cik: str,
        ticker: str | None,
        accession: str,
        issued_date: str | None = None,
        status: str | None = None,
        *,
        shares_underlying: float | None = None,
        exercise_price: float | None = None,
        expiration_date: str | None = None,
        intrinsic_value: float | None = None,
        extracted_facts_json: str | None = None,
        confidence: float | None = None,
    ) -> int | None:
        cik_norm = self._normalize_cik(cik)
        accession_norm = (accession or "").strip()
        status_norm = (status or "").strip()
        if not cik_norm or not accession_norm or not status_norm:
            return None
        now = int(time.time())
        cur = self._write(
            """
            INSERT INTO warrants (
                cik,
                ticker,
                accession,
                issued_date,
                status,
                shares_underlying,
                exercise_price,
                expiration_date,
                intrinsic_value,
                extracted_facts_json,
                confidence,
                created_at,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cik_norm,
                ticker,
                accession_norm,
                issued_date,
                status_norm,
                shares_underlying,
                exercise_price,
                expiration_date,
                intrinsic_value,
                self._json_or_none(extracted_facts_json),
                confidence,
                now,
                now,
            ),
        )
        return int(cur.lastrowid or 0)

    def get_warrant_by_id(self, warrant_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM warrants WHERE warrant_id = ?", (int(warrant_id),)).fetchone()
        return self._row_to_dict(row)

    def list_warrants(self, cik: str) -> list[dict[str, Any]]:
        cik_norm = self._normalize_cik(cik)
        if not cik_norm:
            return []
        rows = self._conn.execute(
            "SELECT * FROM warrants WHERE cik = ? ORDER BY created_at DESC, warrant_id DESC",
            (cik_norm,),
        ).fetchall()
        return [dict(row) for row in rows]

    def update_warrant_underlying(
        self,
        warrant_id: int,
        shares_underlying: float | None = None,
        confidence: float | None = None,
        extracted_facts_json: str | None = None,
    ) -> None:
        """Update nullable warrant underlying fields on an existing warrant row."""
        warrant_id = int(warrant_id)
        now = int(time.time())

        updates = []
        params = []

        if shares_underlying is not None:
            updates.append("shares_underlying = ?")
            params.append(shares_underlying)

        if confidence is not None:
            updates.append("confidence = ?")
            params.append(confidence)

        if extracted_facts_json is not None:
            updates.append("extracted_facts_json = ?")
            params.append(self._json_or_none(extracted_facts_json))

        updates.append("updated_at = ?")
        params.append(now)

        if len(updates) == 1:
            return

        params.append(warrant_id)
        sql = f"UPDATE warrants SET {', '.join(updates)} WHERE warrant_id = ?"
        self._write(sql, tuple(params))

    def insert_convertible(
        self,
        cik: str,
        ticker: str | None,
        accession: str,
        issued_date: str | None = None,
        *,
        principal_amount: float | None = None,
        conversion_price: float | None = None,
        conversion_ratio: float | None = None,
        maturity_date: str | None = None,
        extracted_facts_json: str | None = None,
        confidence: float | None = None,
    ) -> int | None:
        cik_norm = self._normalize_cik(cik)
        accession_norm = (accession or "").strip()
        if not cik_norm or not accession_norm:
            return None
        now = int(time.time())
        cur = self._write(
            """
            INSERT INTO convertibles (
                cik,
                ticker,
                accession,
                issued_date,
                principal_amount,
                conversion_price,
                conversion_ratio,
                maturity_date,
                extracted_facts_json,
                confidence,
                created_at,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cik_norm,
                ticker,
                accession_norm,
                issued_date,
                principal_amount,
                conversion_price,
                conversion_ratio,
                maturity_date,
                self._json_or_none(extracted_facts_json),
                confidence,
                now,
                now,
            ),
        )
        return int(cur.lastrowid or 0)

    def get_convertible_by_id(self, convertible_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM convertibles WHERE convertible_id = ?", (int(convertible_id),)).fetchone()
        return self._row_to_dict(row)

    def list_convertibles(self, cik: str) -> list[dict[str, Any]]:
        cik_norm = self._normalize_cik(cik)
        if not cik_norm:
            return []
        rows = self._conn.execute(
            "SELECT * FROM convertibles WHERE cik = ? ORDER BY created_at DESC, convertible_id DESC",
            (cik_norm,),
        ).fetchall()
        return [dict(row) for row in rows]

    def update_offering_terms(
        self,
        offering_id: int,
        shares_offered: float | None = None,
        price_per_share: float | None = None,
        gross_proceeds: float | None = None,
        net_proceeds: float | None = None,
        confidence: float | None = None,
        extracted_facts_json: str | None = None,
    ) -> None:
        """Update nullable financing term fields on an existing offering row.
        
        Only non-None values are updated. This is a no-op for rows where all
        financing term fields are already populated.
        
        Args:
            offering_id: Row ID to update.
            shares_offered: Shares offered (optional).
            price_per_share: Price per share (optional).
            gross_proceeds: Gross proceeds (optional).
            net_proceeds: Net proceeds (optional).
            confidence: Extraction confidence (optional).
            extracted_facts_json: Provenance JSON with extraction metadata (optional).
        """
        offering_id = int(offering_id)
        now = int(time.time())
        
        # Build dynamic update with only the fields that are being set
        updates = []
        params = []
        
        if shares_offered is not None:
            updates.append("shares_offered = ?")
            params.append(shares_offered)
        
        if price_per_share is not None:
            updates.append("price_per_share = ?")
            params.append(price_per_share)
        
        if gross_proceeds is not None:
            updates.append("gross_proceeds = ?")
            params.append(gross_proceeds)
        
        if net_proceeds is not None:
            updates.append("net_proceeds = ?")
            params.append(net_proceeds)
        
        if confidence is not None:
            updates.append("confidence = ?")
            params.append(confidence)
        
        if extracted_facts_json is not None:
            updates.append("extracted_facts_json = ?")
            params.append(self._json_or_none(extracted_facts_json))
        
        # Always update timestamp
        updates.append("updated_at = ?")
        params.append(now)
        
        if not updates or len(updates) == 1:  # Only timestamp
            return
        
        params.append(offering_id)
        sql = f"UPDATE offerings SET {', '.join(updates)} WHERE offering_id = ?"
        self._write(sql, tuple(params))

    def update_registration_capacity(
        self,
        registration_id: int,
        total_shares_registered: float | None = None,
        shares_remaining: float | None = None,
        total_dollar_registered: float | None = None,
        dollar_remaining: float | None = None,
        confidence: float | None = None,
        extracted_facts_json: str | None = None,
    ) -> None:
        """Update nullable registration capacity fields on an existing registration row.
        
        Only non-None values are updated. This is a no-op for rows where all
        capacity fields are already populated.
        
        Args:
            registration_id: Row ID to update.
            total_shares_registered: Total shares registered (optional).
            shares_remaining: Shares remaining (optional).
            confidence: Extraction confidence (optional).
            extracted_facts_json: Provenance JSON with extraction metadata (optional).
        """
        registration_id = int(registration_id)
        now = int(time.time())
        
        # Build dynamic update with only the fields that are being set
        updates = []
        params = []
        
        if total_shares_registered is not None:
            updates.append("total_shares_registered = ?")
            params.append(total_shares_registered)
        
        if shares_remaining is not None:
            updates.append("shares_remaining = ?")
            params.append(shares_remaining)

        if total_dollar_registered is not None:
            updates.append("total_dollar_registered = ?")
            params.append(total_dollar_registered)

        if dollar_remaining is not None:
            updates.append("dollar_remaining = ?")
            params.append(dollar_remaining)
        
        if confidence is not None:
            updates.append("confidence = ?")
            params.append(confidence)
        
        if extracted_facts_json is not None:
            updates.append("extracted_facts_json = ?")
            params.append(self._json_or_none(extracted_facts_json))
        
        # Always update timestamp
        updates.append("updated_at = ?")
        params.append(now)
        
        if not updates or len(updates) == 1:  # Only timestamp
            return
        
        params.append(registration_id)
        sql = f"UPDATE registrations SET {', '.join(updates)} WHERE registration_id = ?"
        self._write(sql, tuple(params))

    def close(self) -> None:
        self._conn.close()
