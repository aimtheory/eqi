from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
import urllib.request
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, TypeVar

from eqi.sec_fact_history import FactHistory


_STATE_SUFFIX_RE = re.compile(r"\s*[\\/]{1}([A-Z]{2})[\\/]{1}\s*$")
_SQLITE_BUSY_TIMEOUT_MS = 1500
_SQLITE_WRITE_RETRY_DELAYS_SECONDS = (0.05, 0.1, 0.2, 0.4, 0.8)
_T = TypeVar("_T")
_SCHEMA_INIT_LOCK = threading.Lock()
_SCHEMA_INITIALIZED_DB_PATHS: set[str] = set()


def _canonical_json_sha256(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


_FILING_EVENT_HASH_PRESENT = b"\x01present"
_FILING_EVENT_HASH_ABSENT = b"\x00absent"


def _filing_event_hash_decimal(value: Any) -> bytes:
    """Serialize a share count as a deterministic decimal string (no floats)."""
    if value is None:
        return _FILING_EVENT_HASH_ABSENT
    return _FILING_EVENT_HASH_PRESENT + format(Decimal(str(value)), "f").encode("ascii")


def _filing_event_hash_text(value: Any) -> bytes:
    if value is None:
        return _FILING_EVENT_HASH_ABSENT
    return _FILING_EVENT_HASH_PRESENT + str(value).encode("utf-8")


def _filing_event_hash_json(value: Any) -> bytes:
    if value is None or (isinstance(value, str) and not value.strip()):
        return _FILING_EVENT_HASH_ABSENT
    if isinstance(value, str):
        try:
            return _FILING_EVENT_HASH_PRESENT + json.dumps(
                json.loads(value), sort_keys=True, separators=(",", ":"), ensure_ascii=True
            ).encode("utf-8")
        except (TypeError, ValueError):
            return _FILING_EVENT_HASH_PRESENT + value.encode("utf-8")
    return _FILING_EVENT_HASH_PRESENT + json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


def _filing_event_content_hash(event: dict[str, Any]) -> str:
    """Canonical SHA-256 over the update-relevant content of a filing event.

    Recipe (fixed field order, explicit presence tokens, no floats):

    1. ``extracted_facts_json`` — parsed and re-serialized with sorted keys and
       compact separators (raw bytes if unparseable);
    2. ``shares_outstanding`` and ``shares_authorized`` — decimal strings via
       ``Decimal(str(value))`` so float repr never enters the hash;
    3. ``as_of_date``, ``tag_used_outstanding``, ``tag_used_authorized``,
       ``title``, ``company_name``, ``doc_status`` — UTF-8 text;
    4. ``ticker`` — the resolved ticker field (pre-resolution CIK-derived
       value until CIK->ticker resolution lands; the field list is stable).

    Each field is prefixed with a presence token (``\\x01present`` /
    ``\\x00absent``) so a missing field can never collide with an empty one.
    Any change to any hashed field produces a different hash; only a byte
    identical canonical serialization dedups.
    """
    digest = hashlib.sha256()
    digest.update(_filing_event_hash_json(event.get("extracted_facts_json")))
    digest.update(_filing_event_hash_decimal(event.get("shares_outstanding")))
    digest.update(_filing_event_hash_decimal(event.get("shares_authorized")))
    digest.update(_filing_event_hash_text(event.get("as_of_date")))
    digest.update(_filing_event_hash_text(event.get("tag_used_outstanding")))
    digest.update(_filing_event_hash_text(event.get("tag_used_authorized")))
    digest.update(_filing_event_hash_text(event.get("title")))
    digest.update(_filing_event_hash_text(event.get("company_name")))
    digest.update(_filing_event_hash_text(event.get("doc_status")))
    digest.update(_filing_event_hash_text(event.get("ticker")))
    return digest.hexdigest()


SEC_COMPANY_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
_TICKER_MAP_CACHE_FILENAME = "sec_company_tickers.json"
_TICKER_MAP_MAX_AGE_SECONDS = 24 * 60 * 60
_TICKER_MAP_USER_AGENT = "EQI/0.1 (contact: customer.service@aimtheory.com)"


def _default_ticker_map_fetcher() -> dict[str, str]:
    request = urllib.request.Request(
        SEC_COMPANY_TICKERS_URL,
        headers={"User-Agent": _TICKER_MAP_USER_AGENT, "Accept": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
        payload = json.loads(response.read().decode("utf-8"))
    mapping: dict[str, str] = {}
    for entry in payload.values():
        cik = str(entry.get("cik_str", "")).zfill(10)
        ticker = str(entry.get("ticker", "")).strip().upper()
        if cik and ticker:
            mapping[cik] = ticker
    return mapping


def ticker_map_fetcher_for_settings(settings: Any) -> Callable[[], dict[str, str]] | None:
    """Return the SEC mapping fetcher when ticker resolution is enabled."""
    if not getattr(settings, "ticker_resolution_enabled", False):
        return None
    return _default_ticker_map_fetcher


def _load_daily_ticker_map(
    cache_dir: str | None,
    fetcher: Callable[[], dict[str, str]] | None,
) -> dict[str, str]:
    """Load the CIK->ticker map from a daily file cache, fetching when stale.

    The cache file lives next to the SQLite store; a fetch failure falls back
    to a stale file rather than failing the extract path.
    """
    cache_path = Path(cache_dir) / _TICKER_MAP_CACHE_FILENAME if cache_dir else None
    now = int(time.time())

    def _read_file() -> dict[str, str] | None:
        if cache_path is None or not cache_path.exists():
            return None
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return {str(k).zfill(10): str(v).upper() for k, v in raw.items()} if isinstance(raw, dict) else None

    if cache_path is not None and cache_path.exists():
        age = now - int(cache_path.stat().st_mtime)
        if age < _TICKER_MAP_MAX_AGE_SECONDS:
            cached = _read_file()
            if cached is not None:
                return cached

    effective_fetcher = fetcher or _default_ticker_map_fetcher
    try:
        mapping = effective_fetcher()
    except Exception:  # noqa: BLE001
        stale = _read_file()
        if stale is not None:
            return stale
        return {}
    if cache_path is not None:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(mapping, sort_keys=True), encoding="utf-8")
        except OSError:
            pass
    return mapping


def _is_locked_operational_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "database is locked" in msg or "database schema is locked" in msg


def _normalize_company_name(value: Any) -> Any:
    """Normalize display of noisy issuer suffixes (e.g., 'US BANCORP \\DE\\')."""
    if not isinstance(value, str):
        return value
    s = value.strip()
    m = _STATE_SUFFIX_RE.search(s)
    if m:
        s = _STATE_SUFFIX_RE.sub(f" ({m.group(1)})", s)
    s = s.replace("\\", "")
    s = " ".join(s.split())
    return s


class CacheStore:
    def __init__(
        self,
        db_path: str,
        *,
        ticker_mapping: dict[str, str] | None = None,
        ticker_map_fetcher: Callable[[], dict[str, str]] | None = None,
    ) -> None:
        self.ensure_schema_initialized(db_path)
        self._db_path = db_path
        self._ticker_mapping = ticker_mapping
        self._ticker_map_fetcher = ticker_map_fetcher
        self._ticker_map: dict[str, str] | None = ticker_mapping
        self._conn = sqlite3.connect(
            db_path,
            check_same_thread=False,
            timeout=max(5.0, _SQLITE_BUSY_TIMEOUT_MS / 1000.0),
        )
        self._conn.row_factory = sqlite3.Row
        # Allow concurrent readers while the background watcher writes.
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
        self._conn.execute("PRAGMA synchronous=NORMAL")

    def fact_history(self, *, generation: str) -> FactHistory:
        return FactHistory(self._conn, generation=generation)

    def _company_ticker_map(self) -> dict[str, str] | None:
        """CIK->ticker mapping, or None when no mapping source is available."""
        if self._ticker_map is not None:
            return self._ticker_map
        if self._ticker_map_fetcher is None:
            return None
        cache_dir = str(Path(self._db_path).parent)
        self._ticker_map = _load_daily_ticker_map(cache_dir, self._ticker_map_fetcher)
        return self._ticker_map

    def resolve_ticker_for_cik(self, cik: Any) -> str | None:
        """Resolve a CIK to its SEC ticker; '' means mapped-source-but-unresolved.

        Returns None when no mapping source is configured, in which case the
        caller must leave the stored ticker unchanged.
        """
        mapping = self._company_ticker_map()
        if mapping is None:
            return None
        cik_norm = str(cik or "").strip().zfill(10)
        if not cik_norm:
            return ""
        return mapping.get(cik_norm, "")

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

    @classmethod
    def _init_schema_on_conn(cls, conn: sqlite3.Connection) -> None:
        from importlib import import_module

        import_module("eqi.dilution_schema").DilutionSchema._init_schema_on_conn(conn)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cache_entries (
                cache_key TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL,
                fetched_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS app_state (
                state_key TEXT PRIMARY KEY,
                state_value_json TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS filing_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                accession TEXT NOT NULL,
                cik TEXT NOT NULL,
                ticker TEXT,
                form_type TEXT NOT NULL,
                filed_date TEXT,
                updated_at TEXT,
                index_url TEXT,
                company_name TEXT,
                title TEXT,
                discovered_at INTEGER NOT NULL,
                shares_outstanding REAL,
                shares_authorized REAL,
                as_of_date TEXT,
                tag_used_outstanding TEXT,
                tag_used_authorized TEXT,
                extracted_facts_json TEXT,
                version INTEGER NOT NULL DEFAULT 1,
                effective_from INTEGER NOT NULL,
                effective_until INTEGER,
                superseded_by INTEGER,
                content_hash TEXT NOT NULL DEFAULT '',
                UNIQUE(accession, version)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS filing_documents (
                accession TEXT PRIMARY KEY,
                cik TEXT NOT NULL,
                status TEXT NOT NULL,
                submission_url TEXT NOT NULL,
                storage_dir TEXT NOT NULL,
                raw_path TEXT,
                text_path TEXT,
                primary_doc_type TEXT,
                primary_doc_filename TEXT,
                fetched_at INTEGER,
                size_bytes INTEGER,
                sha256 TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                next_retry_at INTEGER,
                last_error TEXT,
                updated_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sec_trading_suspensions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_key TEXT UNIQUE NOT NULL,
                source TEXT NOT NULL,
                source_id TEXT NOT NULL,
                symbol TEXT,
                cik TEXT,
                company_name TEXT NOT NULL,
                release_no TEXT,
                order_url TEXT,
                source_url TEXT,
                effective_at INTEGER NOT NULL,
                observed_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                reason_code TEXT NOT NULL,
                reason_text TEXT NOT NULL,
                mapping_confidence TEXT NOT NULL,
                raw_payload_sha256 TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        # Auth/account tables live alongside the cache and event store for now.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                ui_access INTEGER NOT NULL DEFAULT 0,
                api_access INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                token_hmac TEXT UNIQUE NOT NULL,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                last_seen_at INTEGER,
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS api_keys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                key_hmac TEXT UNIQUE NOT NULL,
                prefix TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                revoked_at INTEGER,
                last_used_at INTEGER,
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_filing_events_discovered_at ON filing_events(discovered_at DESC)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_filing_events_ticker ON filing_events(ticker)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_filing_documents_status ON filing_documents(status)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_filing_documents_next_retry_at ON filing_documents(next_retry_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sec_trading_suspensions_symbol ON sec_trading_suspensions(symbol, effective_at DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sec_trading_suspensions_current ON sec_trading_suspensions(expires_at DESC, effective_at DESC)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_user_sessions_user_id ON user_sessions(user_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_api_keys_user_id ON api_keys(user_id)")
        cls._migrate_filing_events_schema_if_needed_on_conn(conn)
        cls._migrate_filing_events_extracted_facts_column_if_needed_on_conn(conn)
        cls._migrate_filing_events_content_hash_column_if_needed_on_conn(conn)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_filing_events_current_recent ON filing_events(effective_until, discovered_at DESC, id DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_filing_events_ticker_current_recent ON filing_events(ticker, effective_until, discovered_at DESC, id DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_filing_events_pit ON filing_events(cik, effective_from, effective_until)"
        )
        conn.commit()

    @staticmethod
    def _filing_events_columns_on_conn(conn: sqlite3.Connection) -> set[str]:
        rows = conn.execute("PRAGMA table_info(filing_events)").fetchall()
        return {str(row["name"]) for row in rows if row and row["name"]}

    def _filing_events_columns(self) -> set[str]:
        return self._filing_events_columns_on_conn(self._conn)

    @staticmethod
    def _migrate_filing_events_schema_if_needed_on_conn(conn: sqlite3.Connection) -> None:
        cols = CacheStore._filing_events_columns_on_conn(conn)
        if not cols:
            return
        required = {"version", "effective_from", "effective_until", "superseded_by"}
        if required.issubset(cols):
            return

        conn.execute("DROP TABLE IF EXISTS filing_events_v2")
        conn.execute(
            """
            CREATE TABLE filing_events_v2 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                accession TEXT NOT NULL,
                cik TEXT NOT NULL,
                ticker TEXT,
                form_type TEXT NOT NULL,
                filed_date TEXT,
                updated_at TEXT,
                index_url TEXT,
                company_name TEXT,
                title TEXT,
                discovered_at INTEGER NOT NULL,
                shares_outstanding REAL,
                shares_authorized REAL,
                as_of_date TEXT,
                tag_used_outstanding TEXT,
                tag_used_authorized TEXT,
                extracted_facts_json TEXT,
                version INTEGER NOT NULL DEFAULT 1,
                effective_from INTEGER NOT NULL,
                effective_until INTEGER,
                superseded_by INTEGER,
                content_hash TEXT NOT NULL DEFAULT '',
                UNIQUE(accession, version)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO filing_events_v2 (
                id,
                accession,
                cik,
                ticker,
                form_type,
                filed_date,
                updated_at,
                index_url,
                company_name,
                title,
                discovered_at,
                shares_outstanding,
                shares_authorized,
                as_of_date,
                tag_used_outstanding,
                tag_used_authorized,
                extracted_facts_json,
                version,
                effective_from,
                effective_until,
                superseded_by
            )
            SELECT
                id,
                accession,
                cik,
                ticker,
                form_type,
                filed_date,
                updated_at,
                index_url,
                company_name,
                title,
                discovered_at,
                shares_outstanding,
                shares_authorized,
                as_of_date,
                tag_used_outstanding,
                tag_used_authorized,
                NULL,
                1,
                discovered_at,
                NULL,
                NULL
            FROM filing_events
            ORDER BY id ASC
            """
        )
        conn.execute("DROP TABLE filing_events")
        conn.execute("ALTER TABLE filing_events_v2 RENAME TO filing_events")

    def get_state(self, key: str) -> Any | None:
        row = self._conn.execute(
            "SELECT state_value_json FROM app_state WHERE state_key = ?",
            (key,),
        ).fetchone()
        if not row:
            return None
        return json.loads(row["state_value_json"])

    def set_state(self, key: str, value: Any) -> None:
        now = int(time.time())
        payload_json = json.dumps(value)
        self._write(
            """
            INSERT INTO app_state (state_key, state_value_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(state_key) DO UPDATE SET
                state_value_json = excluded.state_value_json,
                updated_at = excluded.updated_at
            """,
            (key, payload_json, now),
        )

    def get_status_summary_snapshot(self) -> dict[str, Any]:
        """Return the bounded-latency status read model.

        This accessor is intentionally backed by a single app_state row. The
        HTTP summary endpoint must never rebuild this snapshot inline because
        live production databases can make raw aggregate scans take minutes.
        """

        snapshot = self.get_state("status.summary.v1")
        if isinstance(snapshot, dict):
            return snapshot
        return self._empty_status_summary_snapshot()

    def set_status_summary_snapshot(self, snapshot: dict[str, Any]) -> None:
        def op() -> None:
            now = int(time.time())
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._write_status_summary_snapshot_in_transaction(snapshot, now)
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

        self._retry_locked_write(op)

    def update_status_summary_snapshot(self, update: Callable[[dict[str, Any]], dict[str, Any] | None]) -> dict[str, Any]:
        """Atomically update the durable bounded status read model."""

        def op() -> dict[str, Any]:
            now = int(time.time())
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                snapshot = self._status_summary_snapshot_for_update()
                updated = update(snapshot) or snapshot
                self._write_status_summary_snapshot_in_transaction(updated, now)
                self._conn.commit()
                return updated
            except Exception:
                self._conn.rollback()
                raise

        return self._retry_locked_write(op)

    def apply_offering_fact_count_delta(
        self,
        *,
        delta: dict[str, int],
        source: str,
        metadata: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, int | float]:
        """Apply bounded offering-fact count deltas to the status snapshot.

        The hot status endpoint reads `status.summary.v1` instead of rebuilding
        live aggregates because large EQI SQLite databases can make full-table
        scans take minutes. Stage-B extraction runs already have scoped before
        and after table snapshots, so they can safely publish count deltas here
        without asking the status path to count global tables.
        """

        keys = set(self._empty_offering_fact_counts_summary())
        normalized_delta = {key: int(value or 0) for key, value in delta.items() if key in keys and int(value or 0) != 0}

        def op() -> dict[str, int | float]:
            now = int(time.time())
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                snapshot = self._status_summary_snapshot_for_update()
                applied_keys = self._offering_fact_counts_applied_keys(snapshot)
                current = self._normalized_offering_fact_counts(snapshot.get("offering_fact_counts"))
                if idempotency_key and idempotency_key in applied_keys:
                    self._conn.rollback()
                    return current

                updated = self._empty_offering_fact_counts_summary()
                for key in keys:
                    updated[key] = max(0, int(current.get(key) or 0) + int(normalized_delta.get(key, 0)))
                snapshot["offering_fact_counts"] = updated
                snapshot["offering_fact_counts_updated_at"] = now
                snapshot["offering_fact_counts_source"] = source
                snapshot["offering_fact_counts_last_delta"] = normalized_delta
                if metadata is not None:
                    snapshot["offering_fact_counts_metadata"] = metadata
                if idempotency_key:
                    snapshot["offering_fact_counts_applied_keys"] = [*applied_keys, idempotency_key]
                self._write_status_summary_snapshot_in_transaction(snapshot, now)
                self._conn.commit()
                return updated
            except Exception:
                self._conn.rollback()
                raise

        return self._retry_locked_write(op)

    def set_offering_fact_counts_snapshot(
        self,
        *,
        counts: dict[str, int | float],
        source: str,
        metadata: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, int | float]:
        """Publish exact bounded offering-fact counts to the status snapshot.

        This is for replaying or seeding an already-completed bounded run from a
        recorded report. It must use exact post-run counts from that report, not
        a guessed additive delta, so stale status snapshots can be corrected
        without double-counting if the seed command is retried.
        """

        normalized_counts = self._normalized_offering_fact_counts(counts)

        def op() -> dict[str, int | float]:
            now = int(time.time())
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                snapshot = self._status_summary_snapshot_for_update()
                applied_keys = self._offering_fact_counts_applied_keys(snapshot)
                if idempotency_key and idempotency_key in applied_keys:
                    current = self._normalized_offering_fact_counts(snapshot.get("offering_fact_counts"))
                    self._conn.rollback()
                    return current

                snapshot["offering_fact_counts"] = normalized_counts
                snapshot["offering_fact_counts_updated_at"] = now
                snapshot["offering_fact_counts_source"] = source
                snapshot["offering_fact_counts_last_exact_counts"] = normalized_counts
                if metadata is not None:
                    snapshot["offering_fact_counts_metadata"] = metadata
                if idempotency_key:
                    snapshot["offering_fact_counts_applied_keys"] = [*applied_keys, idempotency_key]
                self._write_status_summary_snapshot_in_transaction(snapshot, now)
                self._conn.commit()
                return normalized_counts
            except Exception:
                self._conn.rollback()
                raise

        return self._retry_locked_write(op)

    def _status_summary_snapshot_for_update(self) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT state_value_json FROM app_state WHERE state_key = ?",
            ("status.summary.v1",),
        ).fetchone()
        if row:
            try:
                snapshot = json.loads(row["state_value_json"])
            except json.JSONDecodeError:
                snapshot = None
            if isinstance(snapshot, dict):
                return snapshot
        return self._empty_status_summary_snapshot()

    def _write_status_summary_snapshot_in_transaction(self, snapshot: dict[str, Any], updated_at: int) -> None:
        self._conn.execute(
            """
            INSERT INTO app_state (state_key, state_value_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(state_key) DO UPDATE SET
                state_value_json = excluded.state_value_json,
                updated_at = excluded.updated_at
            """,
            ("status.summary.v1", json.dumps(snapshot), updated_at),
        )

    def _normalized_offering_fact_counts(self, counts: Any) -> dict[str, int | float]:
        expected = self._empty_offering_fact_counts_summary()
        source = counts if isinstance(counts, dict) else {}
        normalized = self._empty_offering_fact_counts_summary()
        for key in expected:
            normalized[key] = max(0, int(source.get(key) or 0))
        return normalized

    def _offering_fact_counts_applied_keys(self, snapshot: dict[str, Any]) -> list[str]:
        raw = snapshot.get("offering_fact_counts_applied_keys")
        if not isinstance(raw, list):
            return []
        return [str(value) for value in raw if str(value)]

    def _empty_status_summary_snapshot(self) -> dict[str, Any]:
        return {
            "generated_at": None,
            "source": "empty",
            "store": {"total_events": 0},
            "ticker_mapping": self._empty_ticker_mapping_summary(),
            "shares_enrichment_coverage": self._empty_shares_enrichment_summary(),
            "offering_fact_counts": self._empty_offering_fact_counts_summary(),
            "filing_docs": {
                "total": 0,
                "by_status": {},
                "backlog": self._empty_filing_document_backlog_summary(),
            },
            "storage": self._empty_storage_summary(),
        }

    def _empty_ticker_mapping_summary(self) -> dict[str, Any]:
        return {
            "total_rows": 0,
            "mapped_rows": 0,
            "rows_without_ticker": 0,
            "row_mapping_ratio": 0.0,
            "distinct_ciks": 0,
            "mapped_ciks": 0,
            "unmapped_ciks": 0,
            "cik_mapping_ratio": 0.0,
            "distinct_tickers": 0,
            "remediation": {
                "source": "SEC company_tickers.json via SecClient.get_company_tickers",
                "method": "normalize CIK to 10 digits, map exact CIK to ticker, preserve null ticker when SEC has no public ticker",
            },
        }

    def _empty_shares_enrichment_summary(self) -> dict[str, Any]:
        return {
            "total_rows": 0,
            "rows_with_outstanding": 0,
            "rows_with_authorized": 0,
            "rows_with_both": 0,
            "rows_missing_any": 0,
            "row_complete_ratio": 0.0,
            "distinct_ciks": 0,
            "ciks_with_both": 0,
            "ciks_missing_any": 0,
            "cik_complete_ratio": 0.0,
        }

    def _empty_offering_fact_counts_summary(self) -> dict[str, Any]:
        return {
            "extracted_rows": 0,
            "queryable_offerings": 0,
            "queryable_registrations": 0,
            "queryable_warrants": 0,
            "queryable_convertibles": 0,
        }

    def _empty_filing_document_backlog_summary(self) -> dict[str, Any]:
        return {
            "total": 0,
            "ready": 0,
            "pending": 0,
            "retryable_pending": 0,
            "deferred_pending": 0,
            "fetching": 0,
            "stale_fetching": 0,
            "error": 0,
            "backlog": 0,
            "ready_ratio": 0.0,
        }

    def _empty_storage_summary(self) -> dict[str, Any]:
        return {
            "total_bytes": 0,
            "total_human": "0 B",
            "components": {
                "cache_db": {"path": "", "bytes": 0, "human": "0 B"},
                "filing_docs": {"path": "", "bytes": 0, "human": "0 B"},
            },
        }

    def try_start_historical_repair_run(self, *, start_date: str, end_date: str, max_months: int, lease_ttl_seconds: int) -> bool:
        """Atomically acquire the historical repair run lease and record run parameters."""

        def op() -> bool:
            now = int(time.time())
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT state_value_json FROM app_state WHERE state_key = ?",
                ("historical_repair.in_progress",),
            ).fetchone()
            if row and bool(json.loads(row["state_value_json"])):
                heartbeat = self._conn.execute(
                    "SELECT state_value_json FROM app_state WHERE state_key = ?",
                    ("historical_repair.heartbeat_at",),
                ).fetchone()
                started = self._conn.execute(
                    "SELECT state_value_json FROM app_state WHERE state_key = ?",
                    ("historical_repair.started_at",),
                ).fetchone()
                heartbeat_at = json.loads(heartbeat["state_value_json"]) if heartbeat else None
                started_at = json.loads(started["state_value_json"]) if started else None
                lease_anchor = heartbeat_at or started_at or now
                try:
                    stale = now - int(lease_anchor) > max(1, int(lease_ttl_seconds))
                except (TypeError, ValueError):
                    stale = False
                if not stale:
                    self._conn.rollback()
                    return False

            values: dict[str, Any] = {
                "historical_repair.in_progress": True,
                "historical_repair.started_at": now,
                "historical_repair.heartbeat_at": now,
                "historical_repair.lease_ttl_seconds": max(1, int(lease_ttl_seconds)),
                "historical_repair.start_date": start_date,
                "historical_repair.end_date": end_date,
                "historical_repair.max_months_per_run": int(max_months),
                "historical_repair.last_error": None,
            }
            for key, value in values.items():
                self._conn.execute(
                    """
                    INSERT INTO app_state (state_key, state_value_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(state_key) DO UPDATE SET
                        state_value_json = excluded.state_value_json,
                        updated_at = excluded.updated_at
                    """,
                    (key, json.dumps(value), now),
                )
            self._conn.commit()
            return True

        return self._retry_locked_write(op)

    def heartbeat_historical_repair_run(self) -> None:
        self.set_state("historical_repair.heartbeat_at", int(time.time()))

    def create_user(
        self,
        *,
        email: str,
        password_hash: str,
        ui_access: bool,
        api_access: bool,
    ) -> int:
        now = int(time.time())
        email_norm = (email or "").strip().lower()
        if not email_norm:
            raise ValueError("email required")
        if not password_hash:
            raise ValueError("password_hash required")
        cur = self._write(
            """
            INSERT INTO users (email, password_hash, ui_access, api_access, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (email_norm, password_hash, int(bool(ui_access)), int(bool(api_access)), now),
        )
        return int(cur.lastrowid or 0)

    def get_user_by_email(self, email: str) -> dict[str, Any] | None:
        email_norm = (email or "").strip().lower()
        if not email_norm:
            return None
        row = self._conn.execute(
            "SELECT * FROM users WHERE email = ?",
            (email_norm,),
        ).fetchone()
        return dict(row) if row else None

    def get_user_by_id(self, user_id: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM users WHERE id = ?",
            (int(user_id),),
        ).fetchone()
        return dict(row) if row else None

    def create_session(self, *, user_id: int, token_hmac: str, ttl_seconds: int) -> None:
        now = int(time.time())
        expires_at = now + max(1, int(ttl_seconds))
        self._write(
            """
            INSERT INTO user_sessions (user_id, token_hmac, created_at, expires_at, last_seen_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (int(user_id), token_hmac, now, expires_at, now),
        )

    def get_user_by_session_token_hmac(self, token_hmac: str) -> dict[str, Any] | None:
        now = int(time.time())
        row = self._conn.execute(
            """
            SELECT s.expires_at, s.id AS session_id, u.*
            FROM user_sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token_hmac = ?
            """,
            (token_hmac,),
        ).fetchone()
        if not row:
            return None
        if int(row["expires_at"]) < now:
            # Expired session; remove it.
            self._write("DELETE FROM user_sessions WHERE id = ?", (int(row["session_id"]),))
            return None
        self._write(
            "UPDATE user_sessions SET last_seen_at = ? WHERE id = ?",
            (now, int(row["session_id"])),
        )
        d = dict(row)
        d.pop("expires_at", None)
        d.pop("session_id", None)
        return d

    def delete_session_token_hmac(self, token_hmac: str) -> None:
        self._write("DELETE FROM user_sessions WHERE token_hmac = ?", (token_hmac,))

    def create_api_key(self, *, user_id: int, key_hmac: str, prefix: str) -> None:
        now = int(time.time())
        self._write(
            """
            INSERT INTO api_keys (user_id, key_hmac, prefix, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (int(user_id), key_hmac, prefix, now),
        )

    def list_api_keys(self, *, user_id: int) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT prefix, created_at, revoked_at, last_used_at
            FROM api_keys
            WHERE user_id = ?
            ORDER BY created_at DESC, id DESC
            """,
            (int(user_id),),
        ).fetchall()
        return [dict(r) for r in rows]

    def revoke_api_key(self, *, user_id: int, prefix: str) -> None:
        now = int(time.time())
        self._write(
            """
            UPDATE api_keys
            SET revoked_at = ?
            WHERE user_id = ? AND prefix = ? AND revoked_at IS NULL
            """,
            (now, int(user_id), prefix),
        )

    def get_user_by_api_key_hmac(self, key_hmac: str) -> dict[str, Any] | None:
        now = int(time.time())
        row = self._conn.execute(
            """
            SELECT k.id AS key_id, u.*
            FROM api_keys k
            JOIN users u ON u.id = k.user_id
            WHERE k.key_hmac = ? AND k.revoked_at IS NULL
            """,
            (key_hmac,),
        ).fetchone()
        if not row:
            return None
        self._write("UPDATE api_keys SET last_used_at = ? WHERE id = ?", (now, int(row["key_id"])))
        d = dict(row)
        d.pop("key_id", None)
        return d

    def count_filing_events(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) AS cnt FROM filing_events WHERE effective_until IS NULL").fetchone()
        if not row:
            return 0
        return int(row["cnt"] or 0)

    def ticker_mapping_quality_summary(self) -> dict[str, int | float | str | dict[str, str]]:
        """Return auditable ticker/CIK mapping coverage for current filing events."""
        row = self._conn.execute(
            """
            SELECT
                COUNT(*) AS total_rows,
                SUM(CASE WHEN ticker IS NULL OR TRIM(ticker) = '' THEN 1 ELSE 0 END) AS rows_without_ticker,
                COUNT(DISTINCT cik) AS distinct_ciks,
                COUNT(DISTINCT CASE WHEN ticker IS NOT NULL AND TRIM(ticker) != '' THEN ticker END) AS distinct_tickers,
                COUNT(DISTINCT CASE WHEN ticker IS NULL OR TRIM(ticker) = '' THEN cik END) AS unmapped_ciks,
                COUNT(DISTINCT CASE WHEN ticker IS NOT NULL AND TRIM(ticker) != '' THEN cik END) AS mapped_ciks
            FROM filing_events
            WHERE effective_until IS NULL
            """
        ).fetchone()
        total_rows = int(row["total_rows"] or 0) if row else 0
        rows_without_ticker = int(row["rows_without_ticker"] or 0) if row else 0
        mapped_rows = max(0, total_rows - rows_without_ticker)
        distinct_ciks = int(row["distinct_ciks"] or 0) if row else 0
        mapped_ciks = int(row["mapped_ciks"] or 0) if row else 0
        unmapped_ciks = int(row["unmapped_ciks"] or 0) if row else 0
        return {
            "total_rows": total_rows,
            "mapped_rows": mapped_rows,
            "rows_without_ticker": rows_without_ticker,
            "row_mapping_ratio": (mapped_rows / total_rows) if total_rows else 0.0,
            "distinct_ciks": distinct_ciks,
            "mapped_ciks": mapped_ciks,
            "unmapped_ciks": unmapped_ciks,
            "cik_mapping_ratio": (mapped_ciks / distinct_ciks) if distinct_ciks else 0.0,
            "distinct_tickers": int(row["distinct_tickers"] or 0) if row else 0,
            "remediation": {
                "source": "SEC company_tickers.json via SecClient.get_company_tickers",
                "method": "normalize CIK to 10 digits, map exact CIK to ticker, preserve null ticker when SEC has no public ticker",
            },
        }

    def count_filing_documents(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) AS cnt FROM filing_documents").fetchone()
        if not row:
            return 0
        return int(row["cnt"] or 0)

    def count_filing_documents_by_status(self) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM filing_documents GROUP BY status ORDER BY status ASC"
        ).fetchall()
        out: dict[str, int] = {}
        for r in rows:
            status = str(r["status"] or "")
            out[status] = int(r["cnt"] or 0)
        return out

    def filing_document_backlog_summary(self, *, stale_fetching_after_seconds: int) -> dict[str, int | float]:
        """Return operator-facing readiness metrics for filing document cache backlog."""
        now = int(time.time())
        stale_before = now - max(1, int(stale_fetching_after_seconds))
        row = self._conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN status = 'ready' THEN 1 ELSE 0 END) AS ready,
                SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN status = 'pending' AND (next_retry_at IS NULL OR next_retry_at <= ?) THEN 1 ELSE 0 END) AS retryable_pending,
                SUM(CASE WHEN status = 'pending' AND next_retry_at > ? THEN 1 ELSE 0 END) AS deferred_pending,
                SUM(CASE WHEN status = 'fetching' THEN 1 ELSE 0 END) AS fetching,
                SUM(CASE WHEN status = 'fetching' AND updated_at <= ? THEN 1 ELSE 0 END) AS stale_fetching,
                SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS error
            FROM filing_documents
            """,
            (now, now, stale_before),
        ).fetchone()
        total = int(row["total"] or 0) if row else 0
        ready = int(row["ready"] or 0) if row else 0
        backlog = max(0, total - ready)
        return {
            "total": total,
            "ready": ready,
            "pending": int(row["pending"] or 0) if row else 0,
            "retryable_pending": int(row["retryable_pending"] or 0) if row else 0,
            "deferred_pending": int(row["deferred_pending"] or 0) if row else 0,
            "fetching": int(row["fetching"] or 0) if row else 0,
            "stale_fetching": int(row["stale_fetching"] or 0) if row else 0,
            "error": int(row["error"] or 0) if row else 0,
            "backlog": backlog,
            "ready_ratio": (ready / total) if total else 0.0,
        }

    def max_filing_event_id(self) -> int:
        row = self._conn.execute("SELECT MAX(id) AS max_id FROM filing_events").fetchone()
        if not row or row["max_id"] is None:
            return 0
        return int(row["max_id"] or 0)

    def get_filing_event_by_id(self, filing_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM filing_events WHERE id = ?", (int(filing_id),)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["company_name"] = _normalize_company_name(d.get("company_name"))
        return d

    def get_filing_event_by_accession(self, accession: str) -> dict[str, Any] | None:
        return self.get_latest_filing_event_by_accession(accession)

    def get_latest_filing_event_by_accession(self, accession: str) -> dict[str, Any] | None:
        accession = (accession or "").strip()
        if not accession:
            return None
        row = self._conn.execute(
            """
            SELECT *
            FROM filing_events
            WHERE accession = ? AND effective_until IS NULL
            ORDER BY version DESC, id DESC
            LIMIT 1
            """,
            (accession,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["company_name"] = _normalize_company_name(d.get("company_name"))
        return d

    def get_filing_event_by_accession_pit(self, accession: str, as_of_timestamp: int) -> dict[str, Any] | None:
        accession = (accession or "").strip()
        if not accession:
            return None
        row = self._conn.execute(
            """
            SELECT *
            FROM filing_events
            WHERE accession = ?
              AND effective_from <= ?
              AND (effective_until IS NULL OR effective_until > ?)
            ORDER BY version DESC, id DESC
            LIMIT 1
            """,
            (accession, int(as_of_timestamp), int(as_of_timestamp)),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["company_name"] = _normalize_company_name(d.get("company_name"))
        return d

    def list_filing_events_pit(self, *, cik: str, as_of_timestamp: int) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT e.*, d.status AS doc_status, d.fetched_at AS doc_fetched_at
            FROM filing_events e
            LEFT JOIN filing_documents d ON d.accession = e.accession
            WHERE e.cik = ?
              AND e.effective_from <= ?
              AND (e.effective_until IS NULL OR e.effective_until > ?)
            ORDER BY e.discovered_at DESC, e.id DESC
            """,
            (cik, int(as_of_timestamp), int(as_of_timestamp)),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            d = dict(row)
            d["company_name"] = _normalize_company_name(d.get("company_name"))
            out.append(d)
        return out

    def get_filing_document(self, accession: str) -> dict[str, Any] | None:
        accession = (accession or "").strip()
        if not accession:
            return None
        row = self._conn.execute("SELECT * FROM filing_documents WHERE accession = ?", (accession,)).fetchone()
        return dict(row) if row else None

    def list_filing_documents(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM filing_documents ORDER BY fetched_at ASC, accession ASC").fetchall()
        return [dict(row) for row in rows]

    def list_filing_documents_older_than(self, threshold: int) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT *
            FROM filing_documents
            WHERE fetched_at IS NOT NULL AND fetched_at < ?
            ORDER BY fetched_at ASC, accession ASC
            """,
            (int(threshold),),
        ).fetchall()
        return [dict(row) for row in rows]

    def update_filing_document_status(self, accession: str, status: str) -> None:
        now = int(time.time())
        self._write(
            """
            UPDATE filing_documents
            SET status = ?, updated_at = ?
            WHERE accession = ?
            """,
            (status, now, accession),
        )

    def update_filing_document_files(
        self,
        accession: str,
        *,
        raw_path: str | None,
        text_path: str | None,
        size_bytes: int | None = None,
    ) -> None:
        now = int(time.time())
        self._write(
            """
            UPDATE filing_documents
            SET raw_path = ?, text_path = ?, size_bytes = COALESCE(?, size_bytes), updated_at = ?
            WHERE accession = ?
            """,
            (raw_path, text_path, size_bytes, now, accession),
        )

    def delete_filing_document(self, accession: str) -> None:
        self._write("DELETE FROM filing_documents WHERE accession = ?", (accession,))

    def upsert_filing_document_job(
        self,
        *,
        accession: str,
        cik: str,
        submission_url: str,
        storage_dir: str,
    ) -> None:
        now = int(time.time())
        self._write(
            """
            INSERT INTO filing_documents (
                accession,
                cik,
                status,
                submission_url,
                storage_dir,
                attempts,
                updated_at
            )
            VALUES (?, ?, 'pending', ?, ?, 0, ?)
            ON CONFLICT(accession) DO UPDATE SET
                cik = excluded.cik,
                submission_url = excluded.submission_url,
                storage_dir = excluded.storage_dir,
                updated_at = excluded.updated_at
            """,
            (
                accession,
                cik,
                submission_url,
                storage_dir,
                now,
            ),
        )

    def claim_next_filing_document_job(self, *, max_attempts: int) -> dict[str, Any] | None:
        """Atomically claim a pending doc job for processing.

        The job remains in 'fetching' status until a worker marks it ready/error.
        """
        now = int(time.time())

        def op() -> dict[str, Any] | None:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                """
                SELECT accession
                FROM filing_documents
                WHERE
                    status = 'pending'
                    AND (next_retry_at IS NULL OR next_retry_at <= ?)
                    AND attempts < ?
                ORDER BY
                    next_retry_at IS NOT NULL ASC,
                    COALESCE(next_retry_at, 0) ASC,
                    updated_at ASC,
                    accession ASC
                LIMIT 1
                """,
                (now, int(max_attempts)),
            ).fetchone()
            if not row:
                self._conn.commit()
                return None
            accession = str(row["accession"])
            cur = self._conn.execute(
                """
                UPDATE filing_documents
                SET
                    status = 'fetching',
                    attempts = attempts + 1,
                    updated_at = ?
                WHERE accession = ? AND status = 'pending'
                """,
                (now, accession),
            )
            if cur.rowcount == 0:
                self._conn.commit()
                return None
            claimed = self._conn.execute("SELECT * FROM filing_documents WHERE accession = ?", (accession,)).fetchone()
            self._conn.commit()
            return dict(claimed) if claimed else None

        return self._retry_locked_write(op)

    def requeue_stale_filing_document_jobs(self, *, stale_after_seconds: int) -> int:
        """Return stale fetching jobs to pending after a worker restart or crash."""
        now = int(time.time())
        stale_before = now - max(1, int(stale_after_seconds))

        def op() -> int:
            cur = self._conn.execute(
                """
                UPDATE filing_documents
                SET status = 'pending', next_retry_at = NULL, updated_at = ?
                WHERE status = 'fetching' AND updated_at <= ?
                """,
                (now, stale_before),
            )
            self._conn.commit()
            return int(cur.rowcount or 0)

        return self._retry_locked_write(op)

    def claim_filing_document_job(self, *, accession: str, max_attempts: int) -> dict[str, Any] | None:
        """Claim a specific accession if it is eligible for processing."""
        accession = (accession or "").strip()
        if not accession:
            return None
        now = int(time.time())

        def op() -> dict[str, Any] | None:
            self._conn.execute("BEGIN IMMEDIATE")
            cur = self._conn.execute(
                """
                UPDATE filing_documents
                SET
                    status = 'fetching',
                    attempts = attempts + 1,
                    updated_at = ?
                WHERE
                    accession = ?
                    AND status = 'pending'
                    AND attempts < ?
                    AND (next_retry_at IS NULL OR next_retry_at <= ?)
                """,
                (now, accession, int(max_attempts), now),
            )
            if cur.rowcount == 0:
                self._conn.commit()
                return None
            claimed = self._conn.execute("SELECT * FROM filing_documents WHERE accession = ?", (accession,)).fetchone()
            self._conn.commit()
            return dict(claimed) if claimed else None

        return self._retry_locked_write(op)

    def mark_filing_document_ready(
        self,
        accession: str,
        *,
        raw_path: str,
        text_path: str | None,
        primary_doc_type: str | None,
        primary_doc_filename: str | None,
        fetched_at: int,
        size_bytes: int,
        sha256: str,
    ) -> None:
        now = int(time.time())
        self._write(
            """
            UPDATE filing_documents
            SET
                status = 'ready',
                raw_path = ?,
                text_path = ?,
                primary_doc_type = ?,
                primary_doc_filename = ?,
                fetched_at = ?,
                size_bytes = ?,
                sha256 = ?,
                next_retry_at = NULL,
                last_error = NULL,
                updated_at = ?
            WHERE accession = ?
            """,
            (
                raw_path,
                text_path,
                primary_doc_type,
                primary_doc_filename,
                int(fetched_at),
                int(size_bytes),
                sha256,
                now,
                accession,
            ),
        )

    def mark_filing_document_error(self, accession: str, *, error: str, backoff_seconds: int) -> None:
        now = int(time.time())
        next_retry_at = now + max(1, int(backoff_seconds))
        self._write(
            """
            UPDATE filing_documents
            SET
                status = 'pending',
                next_retry_at = ?,
                last_error = ?,
                updated_at = ?
            WHERE accession = ?
            """,
            (int(next_retry_at), error[:1000], now, accession),
        )

    def mark_filing_document_failed(self, accession: str, *, error: str) -> None:
        now = int(time.time())
        self._write(
            """
            UPDATE filing_documents
            SET
                status = 'error',
                next_retry_at = NULL,
                last_error = ?,
                updated_at = ?
            WHERE accession = ?
            """,
            (error[:1000], now, accession),
        )

    def count_ciks_needing_shares_enrichment(self) -> int:
        """Return the number of distinct issuers (CIKs) that still lack share facts.

        We scope this to rows that have a ticker because EQI's human-facing views
        (Hotlist, filters) are ticker-oriented.
        """
        row = self._conn.execute(
            """
            SELECT COUNT(DISTINCT cik) AS cnt
            FROM filing_events
            WHERE
                effective_until IS NULL
                AND ticker IS NOT NULL
                AND (shares_outstanding IS NULL OR shares_authorized IS NULL)
            """
        ).fetchone()
        if not row:
            return 0
        return int(row["cnt"] or 0)

    def shares_enrichment_coverage_summary(self) -> dict[str, int | float]:
        """Return coverage/gap metrics for current ticker-mapped filing event share facts."""
        row = self._conn.execute(
            """
            SELECT
                COUNT(*) AS total_rows,
                SUM(CASE WHEN shares_outstanding IS NOT NULL THEN 1 ELSE 0 END) AS rows_with_outstanding,
                SUM(CASE WHEN shares_authorized IS NOT NULL THEN 1 ELSE 0 END) AS rows_with_authorized,
                SUM(CASE WHEN shares_outstanding IS NOT NULL AND shares_authorized IS NOT NULL THEN 1 ELSE 0 END) AS rows_with_both,
                SUM(CASE WHEN shares_outstanding IS NULL OR shares_authorized IS NULL THEN 1 ELSE 0 END) AS rows_missing_any,
                COUNT(DISTINCT cik) AS distinct_ciks,
                COUNT(DISTINCT CASE WHEN shares_outstanding IS NOT NULL AND shares_authorized IS NOT NULL THEN cik END) AS ciks_with_both,
                COUNT(DISTINCT CASE WHEN shares_outstanding IS NULL OR shares_authorized IS NULL THEN cik END) AS ciks_missing_any
            FROM filing_events
            WHERE effective_until IS NULL AND ticker IS NOT NULL
            """
        ).fetchone()
        total_rows = int(row["total_rows"] or 0) if row else 0
        rows_with_both = int(row["rows_with_both"] or 0) if row else 0
        distinct_ciks = int(row["distinct_ciks"] or 0) if row else 0
        ciks_with_both = int(row["ciks_with_both"] or 0) if row else 0
        return {
            "total_rows": total_rows,
            "rows_with_outstanding": int(row["rows_with_outstanding"] or 0) if row else 0,
            "rows_with_authorized": int(row["rows_with_authorized"] or 0) if row else 0,
            "rows_with_both": rows_with_both,
            "rows_missing_any": int(row["rows_missing_any"] or 0) if row else 0,
            "row_complete_ratio": (rows_with_both / total_rows) if total_rows else 0.0,
            "distinct_ciks": distinct_ciks,
            "ciks_with_both": ciks_with_both,
            "ciks_missing_any": int(row["ciks_missing_any"] or 0) if row else 0,
            "cik_complete_ratio": (ciks_with_both / distinct_ciks) if distinct_ciks else 0.0,
        }

    def offering_fact_coverage_summary(self) -> dict[str, int | float]:
        """Return coverage metrics for extracted offering, warrant, and convertible facts."""
        rows = self._conn.execute(
            """
            SELECT cik, extracted_facts_json
            FROM filing_events
            WHERE effective_until IS NULL AND extracted_facts_json IS NOT NULL
            """
        ).fetchall()
        offering_keys = {"offering_shares", "offering_price", "gross_proceeds", "net_proceeds"}
        warrant_keys = {"warrant_exercise_price", "warrant_expiration", "shares_underlying", "warrants_amount", "exercise_price"}
        convertible_keys = {"convertible_principal", "convertible_conversion_price", "conversion_ratio", "maturity_date"}

        rows_with_offering = 0
        rows_with_warrant = 0
        rows_with_convertible = 0
        rows_with_any_tracked = 0
        ciks_with_offering: set[str] = set()
        ciks_with_warrant: set[str] = set()
        ciks_with_convertible: set[str] = set()
        extracted_ciks: set[str] = set()

        for row in rows:
            cik = str(row["cik"] or "").strip()
            if cik:
                extracted_ciks.add(cik)
            try:
                payload = json.loads(str(row["extracted_facts_json"] or "{}"))
            except json.JSONDecodeError:
                payload = {}
            facts: set[str] = set()
            raw_facts = payload.get("facts") if isinstance(payload, dict) else None
            if isinstance(raw_facts, list):
                for fact in raw_facts:
                    if isinstance(fact, dict) and fact.get("field"):
                        facts.add(str(fact["field"]))
            if isinstance(payload, dict):
                facts.update(str(key) for key in payload.keys())

            has_offering = bool(offering_keys & facts)
            has_warrant = bool(warrant_keys & facts)
            has_convertible = bool(convertible_keys & facts)
            if has_offering or has_warrant or has_convertible:
                rows_with_any_tracked += 1
            if has_offering:
                rows_with_offering += 1
                if cik:
                    ciks_with_offering.add(cik)
            if has_warrant:
                rows_with_warrant += 1
                if cik:
                    ciks_with_warrant.add(cik)
            if has_convertible:
                rows_with_convertible += 1
                if cik:
                    ciks_with_convertible.add(cik)

        table_counts = self._conn.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM offerings) AS offerings,
                (SELECT COUNT(*) FROM registrations) AS registrations,
                (SELECT COUNT(*) FROM warrants) AS warrants,
                (SELECT COUNT(*) FROM convertibles) AS convertibles
            """
        ).fetchone()
        extracted_rows = len(rows)
        return {
            "extracted_rows": extracted_rows,
            "distinct_extracted_ciks": len(extracted_ciks),
            "rows_with_offering_facts": rows_with_offering,
            "rows_with_warrant_facts": rows_with_warrant,
            "rows_with_convertible_facts": rows_with_convertible,
            "offering_fact_ratio": (rows_with_offering / extracted_rows) if extracted_rows else 0.0,
            "warrant_fact_ratio": (rows_with_warrant / extracted_rows) if extracted_rows else 0.0,
            "convertible_fact_ratio": (rows_with_convertible / extracted_rows) if extracted_rows else 0.0,
            "rows_with_any_tracked_fact": rows_with_any_tracked,
            "ciks_with_offering_facts": len(ciks_with_offering),
            "ciks_with_warrant_facts": len(ciks_with_warrant),
            "ciks_with_convertible_facts": len(ciks_with_convertible),
            "queryable_offerings": int(table_counts["offerings"] or 0) if table_counts else 0,
            "queryable_registrations": int(table_counts["registrations"] or 0) if table_counts else 0,
            "queryable_warrants": int(table_counts["warrants"] or 0) if table_counts else 0,
            "queryable_convertibles": int(table_counts["convertibles"] or 0) if table_counts else 0,
        }

    def offering_fact_counts_summary(self) -> dict[str, int | float]:
        """Return lightweight extracted/queryable fact counts for hot status paths."""
        row = self._conn.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM filing_events WHERE effective_until IS NULL AND extracted_facts_json IS NOT NULL) AS extracted_rows,
                (SELECT COUNT(*) FROM offerings) AS offerings,
                (SELECT COUNT(*) FROM registrations) AS registrations,
                (SELECT COUNT(*) FROM warrants) AS warrants,
                (SELECT COUNT(*) FROM convertibles) AS convertibles
            """
        ).fetchone()
        return {
            "extracted_rows": int(row["extracted_rows"] or 0) if row else 0,
            "queryable_offerings": int(row["offerings"] or 0) if row else 0,
            "queryable_registrations": int(row["registrations"] or 0) if row else 0,
            "queryable_warrants": int(row["warrants"] or 0) if row else 0,
            "queryable_convertibles": int(row["convertibles"] or 0) if row else 0,
        }

    def pit_dataset_manifest(
        self,
        *,
        source_start: str | None = None,
        source_end: str | None = None,
        extraction_version: str = "deterministic",
    ) -> dict[str, Any]:
        """Return a point-in-time dataset manifest with stop-the-line quality gates."""
        where = ["effective_until IS NULL"]
        params: list[Any] = []
        if source_start:
            where.append("filed_date >= ?")
            params.append(source_start)
        if source_end:
            where.append("filed_date <= ?")
            params.append(source_end)
        where_sql = " AND ".join(where)
        row = self._conn.execute(
            f"""
            SELECT
                COUNT(*) AS total_rows,
                MIN(filed_date) AS min_filed_date,
                MAX(filed_date) AS max_filed_date,
                SUM(CASE WHEN ticker IS NOT NULL THEN 1 ELSE 0 END) AS mapped_rows,
                SUM(CASE WHEN ticker IS NULL THEN 1 ELSE 0 END) AS rows_without_ticker,
                SUM(CASE WHEN shares_outstanding IS NOT NULL AND shares_authorized IS NOT NULL THEN 1 ELSE 0 END) AS rows_with_complete_shares,
                SUM(CASE WHEN shares_outstanding IS NULL OR shares_authorized IS NULL THEN 1 ELSE 0 END) AS rows_missing_shares,
                SUM(CASE WHEN extracted_facts_json IS NOT NULL THEN 1 ELSE 0 END) AS rows_with_extracted_facts,
                SUM(CASE WHEN extracted_facts_json IS NULL THEN 1 ELSE 0 END) AS rows_missing_extracted_facts,
                COUNT(DISTINCT cik) AS distinct_ciks,
                COUNT(DISTINCT ticker) AS distinct_tickers
            FROM filing_events
            WHERE {where_sql}
            """,
            tuple(params),
        ).fetchone()
        coverage_counts = self._conn.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM filing_documents WHERE status = 'ready') AS documents_ready,
                (SELECT COUNT(*) FROM filing_documents WHERE status != 'ready') AS documents_not_ready,
                (SELECT COUNT(*) FROM offerings) AS offerings,
                (SELECT COUNT(*) FROM registrations) AS registrations,
                (SELECT COUNT(*) FROM warrants) AS warrants,
                (SELECT COUNT(*) FROM convertibles) AS convertibles
            """
        ).fetchone()
        pit_counts = self._conn.execute(
            f"""
            WITH window_ciks AS (
                SELECT DISTINCT cik
                FROM filing_events
                WHERE {where_sql}
            )
            SELECT
                (SELECT COUNT(*) FROM dilution_scores WHERE cik IN (SELECT cik FROM window_ciks)) AS dilution_scores,
                (SELECT COUNT(*) FROM issuer_state WHERE cik IN (SELECT cik FROM window_ciks)) AS issuer_states
            """,
            tuple(params),
        ).fetchone()
        total_rows = int(row["total_rows"] or 0) if row else 0
        mapped_rows = int(row["mapped_rows"] or 0) if row else 0
        rows_with_complete_shares = int(row["rows_with_complete_shares"] or 0) if row else 0
        rows_with_extracted_facts = int(row["rows_with_extracted_facts"] or 0) if row else 0
        dilution_scores = int(pit_counts["dilution_scores"] or 0) if pit_counts else 0
        issuer_states = int(pit_counts["issuer_states"] or 0) if pit_counts else 0
        documents_not_ready = int(coverage_counts["documents_not_ready"] or 0) if coverage_counts else 0

        gates: list[dict[str, Any]] = []

        def add_gate(name: str, status: str, observed: int | float, threshold: int | float | str, message: str) -> None:
            gates.append({"name": name, "status": status, "observed": observed, "threshold": threshold, "message": message})

        add_gate(
            "source_rows_present",
            "PASS" if total_rows > 0 else "STOP",
            total_rows,
            ">0",
            "PIT manifests require at least one source filing event in the selected window.",
        )
        add_gate(
            "ticker_mapping_present",
            "PASS" if mapped_rows > 0 else "STOP",
            mapped_rows,
            ">0",
            "Research/live consumers need at least one mapped ticker in the selected window.",
        )
        add_gate(
            "pit_scores_present",
            "PASS" if dilution_scores > 0 else "STOP",
            dilution_scores,
            ">0",
            "Point-in-time dilution score rows must exist before PIT research/live use.",
        )
        add_gate(
            "issuer_state_present",
            "PASS" if issuer_states > 0 else "STOP",
            issuer_states,
            ">0",
            "Point-in-time issuer state rows must exist before PIT research/live use.",
        )
        add_gate(
            "share_fact_missingness",
            "PASS" if total_rows == 0 or rows_with_complete_shares == total_rows else "WARN",
            total_rows - rows_with_complete_shares,
            0,
            "Rows missing either shares outstanding or authorized remain visible as a quality warning.",
        )
        add_gate(
            "extracted_fact_missingness",
            "PASS" if total_rows == 0 or rows_with_extracted_facts == total_rows else "WARN",
            total_rows - rows_with_extracted_facts,
            0,
            "Rows missing extracted filing facts remain visible as a quality warning.",
        )
        add_gate(
            "filing_document_backlog",
            "PASS" if documents_not_ready == 0 else "WARN",
            documents_not_ready,
            0,
            "Filing documents not ready are allowed for research only with explicit gap awareness.",
        )
        if any(gate["status"] == "STOP" for gate in gates):
            quality_status = "STOP"
        elif any(gate["status"] == "WARN" for gate in gates):
            quality_status = "WARN"
        else:
            quality_status = "PASS"

        return {
            "dataset": "eqi_pit_dilution",
            "manifest_version": "1.0",
            "extraction_version": extraction_version,
            "generated_at": int(time.time()),
            "source_window": {
                "start": source_start or (str(row["min_filed_date"]) if row and row["min_filed_date"] else None),
                "end": source_end or (str(row["max_filed_date"]) if row and row["max_filed_date"] else None),
            },
            "counts": {
                "filing_events": total_rows,
                "mapped_rows": mapped_rows,
                "distinct_ciks": int(row["distinct_ciks"] or 0) if row else 0,
                "distinct_tickers": int(row["distinct_tickers"] or 0) if row else 0,
                "documents_ready": int(coverage_counts["documents_ready"] or 0) if coverage_counts else 0,
                "dilution_scores": dilution_scores,
                "issuer_states": issuer_states,
                "offerings": int(coverage_counts["offerings"] or 0) if coverage_counts else 0,
                "registrations": int(coverage_counts["registrations"] or 0) if coverage_counts else 0,
                "warrants": int(coverage_counts["warrants"] or 0) if coverage_counts else 0,
                "convertibles": int(coverage_counts["convertibles"] or 0) if coverage_counts else 0,
            },
            "missingness": {
                "rows_without_ticker": int(row["rows_without_ticker"] or 0) if row else 0,
                "rows_missing_shares": int(row["rows_missing_shares"] or 0) if row else 0,
                "rows_missing_extracted_facts": int(row["rows_missing_extracted_facts"] or 0) if row else 0,
                "documents_not_ready": documents_not_ready,
                "share_complete_ratio": (rows_with_complete_shares / total_rows) if total_rows else 0.0,
                "extracted_fact_ratio": (rows_with_extracted_facts / total_rows) if total_rows else 0.0,
            },
            "quality_status": quality_status,
            "stop_the_line": quality_status == "STOP",
            "quality_gates": gates,
        }

    def walk_forward_validation_evidence_pack(
        self,
        *,
        source_start: str | None = None,
        source_end: str | None = None,
        extraction_version: str = "deterministic",
        min_temporal_folds: int = 3,
    ) -> dict[str, Any]:
        """Return the EQI dilution-indicator research gate evidence pack.

        EQI owns point-in-time SEC/dilution indicators. It does not currently own
        return labels, execution prices, or slippage observations, so this pack is
        intentionally conservative: it documents the hypotheses and controls and
        rejects paper-trading eligibility until the missing labels/control runs
        are supplied by a deterministic research harness.
        """
        manifest = self.pit_dataset_manifest(
            source_start=source_start,
            source_end=source_end,
            extraction_version=extraction_version,
        )
        where = ["effective_until IS NULL", "filed_date IS NOT NULL"]
        params: list[Any] = []
        if source_start:
            where.append("filed_date >= ?")
            params.append(source_start)
        if source_end:
            where.append("filed_date <= ?")
            params.append(source_end)
        where_sql = " AND ".join(where)
        rows = self._conn.execute(
            f"""
            SELECT
                SUBSTR(filed_date, 1, 4) AS year,
                MIN(filed_date) AS fold_start,
                MAX(filed_date) AS fold_end,
                COUNT(*) AS filing_events,
                SUM(CASE WHEN ticker IS NOT NULL THEN 1 ELSE 0 END) AS mapped_rows,
                SUM(CASE WHEN shares_outstanding IS NOT NULL AND shares_authorized IS NOT NULL THEN 1 ELSE 0 END) AS rows_with_complete_shares,
                SUM(CASE WHEN extracted_facts_json IS NOT NULL THEN 1 ELSE 0 END) AS rows_with_extracted_facts
            FROM filing_events
            WHERE {where_sql}
            GROUP BY SUBSTR(filed_date, 1, 4)
            ORDER BY year ASC
            """,
            tuple(params),
        ).fetchall()
        temporal_folds = [
            {
                "validation_window": {"start": str(row["fold_start"]), "end": str(row["fold_end"])},
                "train_window": {"start": source_start, "end": str(rows[idx - 1]["fold_end"])} if idx > 0 else None,
                "filing_events": int(row["filing_events"] or 0),
                "mapped_rows": int(row["mapped_rows"] or 0),
                "rows_with_complete_shares": int(row["rows_with_complete_shares"] or 0),
                "rows_with_extracted_facts": int(row["rows_with_extracted_facts"] or 0),
                "result_status": "NOT_RUN_LABELS_UNAVAILABLE",
            }
            for idx, row in enumerate(rows)
        ]

        gates: list[dict[str, Any]] = []

        def add_gate(name: str, status: str, observed: int | float | str | bool, threshold: int | str, message: str) -> None:
            gates.append({"name": name, "status": status, "observed": observed, "threshold": threshold, "message": message})

        add_gate(
            "pit_manifest_usable",
            "STOP" if manifest["stop_the_line"] else "PASS",
            str(manifest["quality_status"]),
            "not STOP",
            "Walk-forward research requires a PIT manifest without stop-the-line data gaps.",
        )
        add_gate(
            "temporal_folds_present",
            "PASS" if len(temporal_folds) >= max(1, int(min_temporal_folds)) else "STOP",
            len(temporal_folds),
            max(1, int(min_temporal_folds)),
            "Walk-forward research requires enough dated filing windows to evaluate temporal stability.",
        )
        add_gate(
            "return_labels_present",
            "STOP",
            False,
            "forward return labels available",
            "EQI does not currently store forward-return labels needed to score indicator predictive value.",
        )
        add_gate(
            "negative_controls_run",
            "STOP",
            False,
            "negative controls completed",
            "Ticker-shuffle, date-shift, and random-score controls have not been run in a deterministic harness.",
        )
        add_gate(
            "cost_slippage_applied",
            "STOP",
            False,
            "cost model applied",
            "No execution-cost/slippage model has been applied to any simulated paper signal path.",
        )
        blockers = [str(gate["message"]) for gate in gates if gate["status"] == "STOP"]
        return {
            "pack_version": "1.0",
            "dataset": "eqi_pit_dilution",
            "generated_at": int(time.time()),
            "source_window": manifest["source_window"],
            "extraction_version": extraction_version,
            "hypotheses": [
                {
                    "id": "eqi-dilution-risk-forward-underperformance",
                    "feature": "Point-in-time EQI dilution composite score and sub-scores from SEC filings.",
                    "label": "Forward risk-adjusted return after filing timestamp over fixed horizons; not yet available in EQI.",
                    "expected_direction": "Higher dilution risk should underperform lower dilution risk after costs.",
                }
            ],
            "baselines": [
                "equal-weight mapped filing universe",
                "form-type-only classifier",
                "ticker-history persistence baseline",
            ],
            "negative_controls": [
                "shuffle dilution scores within validation window",
                "shift labels backward to detect leakage",
                "random ticker sample with matched form/date distribution",
            ],
            "leakage_checks": [
                "use filed_date/discovered_at as the earliest feature timestamp",
                "use only PIT dilution_scores, issuer_state, and filing_events current at as_of",
                "block same-day labels that include information before public filing discovery",
            ],
            "costs_slippage_assumptions": {
                "status": "DEFINED_NOT_APPLIED",
                "round_trip_bps": 50,
                "borrow_fee_bps_annualized": 0,
                "slippage_model": "fixed-bps placeholder until execution analytics provides measured microcap costs",
            },
            "walk_forward_results": {
                "status": "NOT_RUN_LABELS_UNAVAILABLE",
                "minimum_temporal_folds": max(1, int(min_temporal_folds)),
                "folds_available": len(temporal_folds),
                "folds": temporal_folds,
            },
            "quality_gates": gates,
            "paper_trading_eligibility": {
                "decision": "REJECTED",
                "reason": "EQI PIT indicators are queryable, but predictive labels, negative controls, and cost-adjusted walk-forward results are not yet available.",
                "blockers": blockers,
                "next_required": [
                    "join PIT indicators to forward-return labels without lookahead",
                    "run form-only, equal-weight, shuffled-score, date-shift, and random-ticker controls",
                    "apply explicit cost/slippage assumptions to every fold",
                    "publish fold metrics and promotion recommendation before paper trading",
                ],
            },
            "validation_status": "REJECTED",
            "stop_the_line": True,
        }

    def deterministic_signal_contract(
        self,
        *,
        source_start: str | None = None,
        source_end: str | None = None,
        extraction_version: str = "deterministic",
    ) -> dict[str, Any]:
        """Return the deterministic EQI dilution signal contract for paper/shadow consumers."""
        manifest = self.pit_dataset_manifest(
            source_start=source_start,
            source_end=source_end,
            extraction_version=extraction_version,
        )
        validation = self.walk_forward_validation_evidence_pack(
            source_start=source_start,
            source_end=source_end,
            extraction_version=extraction_version,
        )
        manifest_ref_payload = {
            "dataset": manifest["dataset"],
            "manifest_version": manifest["manifest_version"],
            "extraction_version": manifest["extraction_version"],
            "source_window": manifest["source_window"],
            "counts": manifest["counts"],
            "missingness": manifest["missingness"],
            "quality_status": manifest["quality_status"],
            "stop_the_line": manifest["stop_the_line"],
        }
        evidence_ref_payload = {
            "dataset": validation["dataset"],
            "pack_version": validation["pack_version"],
            "extraction_version": validation["extraction_version"],
            "source_window": validation["source_window"],
            "validation_status": validation["validation_status"],
            "paper_trading_eligibility": validation["paper_trading_eligibility"],
            "walk_forward_results": validation["walk_forward_results"],
            "stop_the_line": validation["stop_the_line"],
        }
        contract_body: dict[str, Any] = {
            "contract_version": "1.0",
            "contract_name": "eqi_dilution_signal_v1",
            "dataset": "eqi_pit_dilution",
            "run_modes": ["paper", "shadow"],
            "deterministic": True,
            "execution_path": {
                "llm_allowed": False,
                "agent_allowed": False,
                "order_generation_allowed": False,
                "description": "EQI emits numeric dilution signal payloads only; execution remains downstream and gated.",
            },
            "inputs": {
                "pit_manifest_ref": _canonical_json_sha256(manifest_ref_payload),
                "validation_evidence_ref": _canonical_json_sha256(evidence_ref_payload),
                "source_window": manifest["source_window"],
                "extraction_version": extraction_version,
                "manifest_lock": "quality_snapshot_ref_v1",
                "required_tables": ["filing_events", "dilution_scores", "issuer_state"],
            },
            "signal": {
                "id": "eqi.dilution.composite.v1",
                "entity_key": "ticker",
                "timestamp_key": "as_of",
                "score_fields": [
                    "composite_score",
                    "offering_ability",
                    "dilution_pct",
                    "offering_frequency",
                    "cash_need",
                    "warrant_exercise_risk",
                ],
                "rating_field": "rating",
                "direction": "higher_score_means_higher_dilution_risk",
            },
            "paper_shadow_gate": {
                "requires_locked_dataset_manifest": True,
                "requires_validation_evidence_ref": True,
                "requires_no_llm_or_agent_execution_path": True,
                "requires_validation_approval": True,
            },
        }
        return {
            **contract_body,
            "serialization": {
                "format": "canonical_json",
                "sort_keys": True,
                "separators": [",", ":"],
                "sha256": _canonical_json_sha256(contract_body),
            },
        }

    def paper_shadow_gate(
        self,
        *,
        validation_evidence_ref: str | None = None,
        validation_evidence: dict[str, Any] | None = None,
        source_start: str | None = None,
        source_end: str | None = None,
        extraction_version: str = "deterministic",
    ) -> dict[str, Any]:
        """Return a fail-closed paper/shadow gate for deterministic EQI signals."""
        contract = self.deterministic_signal_contract(
            source_start=source_start,
            source_end=source_end,
            extraction_version=extraction_version,
        )
        manifest = self.pit_dataset_manifest(
            source_start=source_start,
            source_end=source_end,
            extraction_version=extraction_version,
        )
        validation = self.walk_forward_validation_evidence_pack(
            source_start=source_start,
            source_end=source_end,
            extraction_version=extraction_version,
        )
        effective_validation = validation_evidence if validation_evidence is not None else validation
        evidence_ref_payload = {
            "dataset": effective_validation.get("dataset"),
            "pack_version": effective_validation.get("pack_version"),
            "extraction_version": effective_validation.get("extraction_version"),
            "source_window": effective_validation.get("source_window"),
            "validation_status": effective_validation.get("validation_status"),
            "paper_trading_eligibility": effective_validation.get("paper_trading_eligibility"),
            "walk_forward_results": effective_validation.get("walk_forward_results"),
            "stop_the_line": effective_validation.get("stop_the_line"),
        }
        computed_evidence_ref = _canonical_json_sha256(evidence_ref_payload)
        supplied_evidence_ref = (validation_evidence_ref or "").strip()
        if validation_evidence is not None and not supplied_evidence_ref:
            supplied_evidence_ref = computed_evidence_ref
        observed_validation_status = str(effective_validation.get("validation_status") or "").upper()
        eligibility = effective_validation.get("paper_trading_eligibility")
        if not isinstance(eligibility, dict):
            eligibility = {}
        observed_paper_decision = str(eligibility.get("decision") or "").upper()
        gates: list[dict[str, Any]] = []

        def add_gate(name: str, status: str, observed: Any, threshold: str, message: str) -> None:
            gates.append({"name": name, "status": status, "observed": observed, "threshold": threshold, "message": message})

        add_gate(
            "dataset_manifest_locked",
            "PASS" if not manifest["stop_the_line"] else "STOP",
            manifest["quality_status"],
            "manifest stop_the_line=false",
            "Paper/shadow signals require a locked PIT manifest without stop-the-line gaps.",
        )
        add_gate(
            "validation_evidence_ref_present",
            "PASS" if bool(supplied_evidence_ref) else "STOP",
            bool(supplied_evidence_ref),
            "non-empty validation evidence reference",
            "Paper/shadow promotion requires an immutable validation evidence reference.",
        )
        add_gate(
            "validation_evidence_ref_bound",
            "PASS" if bool(supplied_evidence_ref) and supplied_evidence_ref == computed_evidence_ref else "STOP",
            supplied_evidence_ref or None,
            "canonical evidence SHA-256",
            "The supplied evidence reference must match the canonical validation evidence payload.",
        )
        add_gate(
            "validation_evidence_approved",
            "PASS" if observed_validation_status == "APPROVED" else "STOP",
            observed_validation_status,
            "APPROVED",
            "Validation evidence must approve the signal before paper/shadow use.",
        )
        add_gate(
            "paper_trading_eligibility_approved",
            "PASS" if observed_paper_decision in {"APPROVED", "ELIGIBLE"} else "STOP",
            observed_paper_decision,
            "APPROVED or ELIGIBLE",
            "Paper-trading eligibility must be explicitly approved by validation evidence.",
        )
        add_gate(
            "no_llm_or_agent_execution_path",
            "PASS" if not contract["execution_path"]["llm_allowed"] and not contract["execution_path"]["agent_allowed"] else "STOP",
            contract["execution_path"],
            "llm_allowed=false and agent_allowed=false",
            "The signal contract must keep LLM/agent logic out of paper/shadow execution paths.",
        )
        stop = any(gate["status"] == "STOP" for gate in gates)
        return {
            "gate_version": "1.0",
            "contract_name": contract["contract_name"],
            "contract_sha256": contract["serialization"]["sha256"],
            "run_modes": contract["run_modes"],
            "decision": "REJECTED" if stop else "ACCEPTED",
            "stop_the_line": stop,
            "manifest_ref": contract["inputs"]["pit_manifest_ref"],
            "validation_evidence_ref": supplied_evidence_ref or None,
            "computed_validation_evidence_ref": computed_evidence_ref,
            "quality_gates": gates,
        }

    def set_signal_risk_disabled(self, *, disabled: bool, reason: str | None = None) -> None:
        """Persist the operator-visible EQI signal kill-switch state."""
        self.set_state(
            "risk.eqi_signal.disabled",
            {
                "disabled": bool(disabled),
                "reason": (reason or "").strip() or None,
                "updated_at": int(time.time()),
            },
        )

    def signal_risk_control_state(self) -> dict[str, Any]:
        """Return explicit risk metadata and observable disable state for EQI signals."""
        raw_state = self.get_state("risk.eqi_signal.disabled")
        state_present = isinstance(raw_state, dict)
        if not isinstance(raw_state, dict):
            raw_state = {}
        disabled = bool(raw_state.get("disabled", True))
        return {
            "control_version": "1.0",
            "state_present": state_present,
            "disabled": disabled,
            "disable_reason": raw_state.get("reason") if disabled and state_present else "risk control state missing",
            "updated_at": raw_state.get("updated_at"),
            "risk_metadata": {
                "owner_role": "portfolio-risk-manager",
                "signal_contract": "eqi_dilution_signal_v1",
                "allowed_without_risk_signoff": ["paper", "shadow"],
                "capital_at_risk_stages": ["live", "capital_at_risk"],
                "position_sizing": "downstream-only; EQI emits signal metadata and readiness gates, not orders",
            },
            "kill_criteria": [
                "operator disables EQI signal consumption",
                "PIT dataset manifest stop_the_line=true",
                "paper/shadow signal gate decision is not ACCEPTED",
                "validation evidence reference is missing or not bound",
                "capital-at-risk target lacks approved risk sign-off evidence",
                "signal contract allows LLM/agent/order generation in execution path",
            ],
        }

    def risk_readiness_gate(
        self,
        *,
        target_stage: str = "paper",
        validation_evidence: dict[str, Any] | None = None,
        risk_signoff_ref: str | None = None,
        risk_signoff: dict[str, Any] | None = None,
        source_start: str | None = None,
        source_end: str | None = None,
        extraction_version: str = "deterministic",
    ) -> dict[str, Any]:
        """Return fail-closed risk/kill-switch readiness for EQI signal consumption."""
        stage = (target_stage or "paper").strip().lower()
        if stage not in {"paper", "shadow", "live", "capital_at_risk"}:
            stage = "paper"
        risk_state = self.signal_risk_control_state()
        signal_gate = self.paper_shadow_gate(
            validation_evidence=validation_evidence,
            source_start=source_start,
            source_end=source_end,
            extraction_version=extraction_version,
        )
        contract = self.deterministic_signal_contract(
            source_start=source_start,
            source_end=source_end,
            extraction_version=extraction_version,
        )
        supplied_risk_ref = (risk_signoff_ref or "").strip()
        risk_payload = risk_signoff if risk_signoff is not None else {}
        if not isinstance(risk_payload, dict):
            risk_payload = {}
        risk_ref_payload = {
            "contract_sha256": risk_payload.get("contract_sha256"),
            "risk_status": risk_payload.get("risk_status"),
            "owner_role": risk_payload.get("owner_role"),
            "target_stage": risk_payload.get("target_stage"),
            "max_notional_usd": risk_payload.get("max_notional_usd"),
            "kill_criteria_acknowledged": risk_payload.get("kill_criteria_acknowledged"),
        }
        computed_risk_ref = _canonical_json_sha256(risk_ref_payload)
        if risk_signoff is not None and not supplied_risk_ref:
            supplied_risk_ref = computed_risk_ref
        capital_at_risk = stage in {"live", "capital_at_risk"}
        observed_risk_status = str(risk_payload.get("risk_status") or "").upper()
        observed_owner_role = str(risk_payload.get("owner_role") or "")
        observed_target_stage = str(risk_payload.get("target_stage") or "").lower()
        gates: list[dict[str, Any]] = []

        def add_gate(name: str, status: str, observed: Any, threshold: str, message: str) -> None:
            gates.append({"name": name, "status": status, "observed": observed, "threshold": threshold, "message": message})

        add_gate(
            "eqi_signal_not_disabled",
            "PASS" if not risk_state["disabled"] else "STOP",
            risk_state["disabled"],
            "disabled=false",
            "Operator kill-switch must be clear before EQI signal consumption.",
        )
        add_gate(
            "eqi_signal_disable_state_observable",
            "PASS" if risk_state["state_present"] else "STOP",
            risk_state["state_present"],
            "state_present=true",
            "EQI signal risk readiness requires an explicit observable disable-state record.",
        )
        add_gate(
            "paper_shadow_gate_accepted",
            "PASS" if signal_gate["decision"] == "ACCEPTED" and not signal_gate["stop_the_line"] else "STOP",
            signal_gate["decision"],
            "ACCEPTED",
            "Risk readiness requires the deterministic paper/shadow signal gate to pass first.",
        )
        add_gate(
            "no_llm_or_agent_execution_path",
            "PASS" if not contract["execution_path"]["llm_allowed"] and not contract["execution_path"]["agent_allowed"] else "STOP",
            contract["execution_path"],
            "llm_allowed=false and agent_allowed=false",
            "Risk controls require deterministic, non-agentic signal consumption.",
        )
        add_gate(
            "no_order_generation_execution_path",
            "PASS" if not contract["execution_path"].get("order_generation_allowed") else "STOP",
            contract["execution_path"].get("order_generation_allowed"),
            "order_generation_allowed=false",
            "EQI risk controls require signal metadata only; no order generation is allowed in EQI.",
        )
        if capital_at_risk:
            add_gate(
                "risk_signoff_ref_present",
                "PASS" if bool(supplied_risk_ref) else "STOP",
                bool(supplied_risk_ref),
                "non-empty risk sign-off reference",
                "Capital-at-risk promotion requires immutable risk sign-off evidence.",
            )
            add_gate(
                "risk_signoff_ref_bound",
                "PASS" if bool(supplied_risk_ref) and supplied_risk_ref == computed_risk_ref else "STOP",
                supplied_risk_ref or None,
                "canonical risk sign-off SHA-256",
                "Risk sign-off reference must match the canonical risk evidence payload.",
            )
            add_gate(
                "risk_signoff_approved",
                "PASS" if observed_risk_status == "APPROVED" else "STOP",
                observed_risk_status,
                "APPROVED",
                "Portfolio risk manager sign-off must approve capital-at-risk promotion.",
            )
            add_gate(
                "risk_owner_role_valid",
                "PASS" if observed_owner_role == "portfolio-risk-manager" else "STOP",
                observed_owner_role or None,
                "portfolio-risk-manager",
                "Risk sign-off must come from the portfolio-risk-manager role.",
            )
            add_gate(
                "risk_target_stage_matches",
                "PASS" if observed_target_stage == stage else "STOP",
                observed_target_stage or None,
                stage,
                "Risk sign-off must bind to the requested target stage.",
            )
            add_gate(
                "risk_contract_matches",
                "PASS" if risk_payload.get("contract_sha256") == contract["serialization"]["sha256"] else "STOP",
                risk_payload.get("contract_sha256"),
                "current contract SHA-256",
                "Risk sign-off must bind to the current deterministic signal contract.",
            )
            add_gate(
                "kill_criteria_acknowledged",
                "PASS" if bool(risk_payload.get("kill_criteria_acknowledged")) else "STOP",
                bool(risk_payload.get("kill_criteria_acknowledged")),
                "true",
                "Risk sign-off must acknowledge EQI kill criteria.",
            )
        else:
            add_gate(
                "capital_at_risk_signoff_not_required",
                "PASS",
                stage,
                "paper or shadow",
                "Paper/shadow may proceed with accepted signal gate and clear kill switch; live still requires risk sign-off.",
            )
        stop = any(gate["status"] == "STOP" for gate in gates)
        return {
            "gate_version": "1.0",
            "target_stage": stage,
            "decision": "REJECTED" if stop else "ACCEPTED",
            "stop_the_line": stop,
            "risk_control_state": risk_state,
            "signal_gate_decision": signal_gate["decision"],
            "contract_sha256": contract["serialization"]["sha256"],
            "risk_signoff_ref": supplied_risk_ref or None,
            "computed_risk_signoff_ref": computed_risk_ref if risk_signoff is not None else None,
            "quality_gates": gates,
        }

    def list_ciks_needing_shares_enrichment(self, *, limit: int) -> list[str]:
        """Return up to `limit` distinct CIKs that have missing share facts.

        Ordered by most recently discovered filings, so we prioritize the most
        relevant issuers first when running in a bounded batch.
        """
        rows = self._conn.execute(
            """
            SELECT cik
            FROM (
                SELECT cik, MAX(discovered_at) AS last_seen
                FROM filing_events
                WHERE
                    effective_until IS NULL
                    AND ticker IS NOT NULL
                    AND (shares_outstanding IS NULL OR shares_authorized IS NULL)
                GROUP BY cik
                ORDER BY last_seen DESC
                LIMIT ?
            )
            """,
            (limit,),
        ).fetchall()
        return [str(r["cik"]) for r in rows if r and r["cik"]]

    def update_missing_shares_for_cik(
        self,
        cik: str,
        *,
        shares_outstanding: float | None,
        shares_authorized: float | None,
        as_of_date: str | None,
        tag_used_outstanding: str | None,
        tag_used_authorized: str | None,
    ) -> int:
        """Fill missing share fields for all events of a given issuer."""
        rows = self._conn.execute(
            """
            SELECT *
            FROM filing_events
            WHERE
                cik = ?
                AND effective_until IS NULL
                AND ticker IS NOT NULL
                AND (shares_outstanding IS NULL OR shares_authorized IS NULL)
            ORDER BY discovered_at ASC, id ASC
            """,
            (cik,),
        ).fetchall()
        updated = 0
        for row in rows:
            event = dict(row)
            event["shares_outstanding"] = shares_outstanding
            event["shares_authorized"] = shares_authorized
            event["as_of_date"] = as_of_date
            event["tag_used_outstanding"] = tag_used_outstanding
            event["tag_used_authorized"] = tag_used_authorized
            if self.insert_filing_event_shares_version(event) is not None:
                updated += 1
        return updated

    def get_json(self, key: str) -> Any | None:
        now = int(time.time())
        row = self._conn.execute(
            "SELECT payload_json, expires_at FROM cache_entries WHERE cache_key = ?",
            (key,),
        ).fetchone()
        if not row:
            return None
        if row["expires_at"] < now:
            self._write("DELETE FROM cache_entries WHERE cache_key = ?", (key,))
            return None
        return json.loads(row["payload_json"])

    def cached_company_snapshots(self) -> list[dict[str, Any]]:
        now = int(time.time())
        rows = self._conn.execute(
            """
            SELECT payload_json
            FROM cache_entries
            WHERE cache_key LIKE 'company:%' AND expires_at >= ?
            """,
            (now,),
        ).fetchall()
        snapshots: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"])
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict):
                snapshots.append(payload)
        return snapshots

    def set_json(self, key: str, payload: Any, ttl_seconds: int) -> None:
        now = int(time.time())
        expires_at = now + ttl_seconds
        payload_json = json.dumps(payload)
        self._write(
            """
            INSERT INTO cache_entries (cache_key, payload_json, fetched_at, expires_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                payload_json = excluded.payload_json,
                fetched_at = excluded.fetched_at,
                expires_at = excluded.expires_at
            """,
            (key, payload_json, now, expires_at),
        )

    def insert_filing_event(self, event: dict[str, Any]) -> int | None:
        """Insert a filing event if it doesn't already exist.

        Returns the new row id if inserted, otherwise None.
        """
        now = int(time.time())
        accession = (event.get("accession") or "").strip()
        if not accession:
            return None
        existing = self._conn.execute("SELECT 1 FROM filing_events WHERE accession = ? LIMIT 1", (accession,)).fetchone()
        if existing:
            return None
        cur = self._write(
            """
            INSERT OR IGNORE INTO filing_events (
                accession,
                cik,
                ticker,
                form_type,
                filed_date,
                updated_at,
                index_url,
                company_name,
                title,
                discovered_at,
                version,
                effective_from,
                effective_until,
                superseded_by
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, NULL, NULL)
            """,
            (
                accession,
                event.get("cik"),
                event.get("ticker"),
                event.get("form_type"),
                event.get("filed_date"),
                event.get("updated_at"),
                event.get("index_url"),
                event.get("company_name"),
                event.get("title"),
                now,
                now,
            ),
        )
        if cur.rowcount == 0:
            return None
        return int(cur.lastrowid or 0)

    def insert_filing_event_version(self, event: dict[str, Any]) -> int | None:
        accession = (event.get("accession") or "").strip()
        if not accession:
            return None

        content_hash = _filing_event_content_hash(event)

        def op() -> int | None:
            now = int(time.time())
            self._conn.execute("BEGIN IMMEDIATE")
            current = self._conn.execute(
                """
                SELECT *
                FROM filing_events
                WHERE accession = ? AND effective_until IS NULL
                ORDER BY version DESC, id DESC
                LIMIT 1
                """,
                (accession,),
            ).fetchone()
            if current and content_hash and current["content_hash"] == content_hash:
                # Content-identical re-extract: no insert, no version bump.
                # Refresh updated_at on the live row only.
                self._conn.execute(
                    """
                    UPDATE filing_events
                    SET updated_at = COALESCE(NULLIF(?, ''), updated_at)
                    WHERE id = ?
                    """,
                    (event.get("updated_at"), int(current["id"])),
                )
                self._conn.commit()
                return int(current["id"])
            if current:
                # Legacy live rows carry content_hash='' so the first
                # post-deploy re-extract of each pair inserts once (a bounded
                # one-time burst of at most ~646k version rows, expected and
                # documented in the restructure spec step 1.1; the soak gate
                # must expect it and not read it as failure).
                version = int(current["version"] or 1) + 1
                discovered_at = int(current["discovered_at"] or now)
                effective_from = now
            else:
                prev = self._conn.execute(
                    "SELECT COALESCE(MAX(version), 0) AS max_version FROM filing_events WHERE accession = ?",
                    (accession,),
                ).fetchone()
                version = int(prev["max_version"] or 0) + 1 if prev else 1
                discovered_at = int(event.get("discovered_at") or now)
                effective_from = int(event.get("effective_from") or discovered_at)

            cur = self._conn.execute(
                """
                INSERT INTO filing_events (
                    accession,
                    cik,
                    ticker,
                    form_type,
                    filed_date,
                    updated_at,
                    index_url,
                    company_name,
                    title,
                    discovered_at,
                    shares_outstanding,
                    shares_authorized,
                    as_of_date,
                    tag_used_outstanding,
                    tag_used_authorized,
                    extracted_facts_json,
                    version,
                    effective_from,
                    effective_until,
                    superseded_by,
                    content_hash
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?)
                """,
                (
                    accession,
                    event.get("cik"),
                    event.get("ticker"),
                    event.get("form_type"),
                    event.get("filed_date"),
                    event.get("updated_at"),
                    event.get("index_url"),
                    event.get("company_name"),
                    event.get("title"),
                    discovered_at,
                    event.get("shares_outstanding"),
                    event.get("shares_authorized"),
                    event.get("as_of_date"),
                    event.get("tag_used_outstanding"),
                    event.get("tag_used_authorized"),
                    event.get("extracted_facts_json"),
                    version,
                    effective_from,
                    content_hash,
                ),
            )
            new_id = int(cur.lastrowid or 0)
            if current:
                self._conn.execute(
                    "UPDATE filing_events SET effective_until = ?, superseded_by = ? WHERE id = ?",
                    (effective_from, new_id, int(current["id"])),
                )
            self._conn.commit()
            return new_id

        return self._retry_locked_write(op)

    def insert_filing_event_shares_version(self, event: dict[str, Any]) -> int | None:
        accession = (event.get("accession") or "").strip()
        if not accession:
            return None
        current = self._conn.execute(
            """
            SELECT *
            FROM filing_events
            WHERE accession = ? AND effective_until IS NULL
            ORDER BY version DESC, id DESC
            LIMIT 1
            """,
            (accession,),
        ).fetchone()
        if not current:
            return None
        copy = dict(current)
        copy["shares_outstanding"] = event.get("shares_outstanding")
        copy["shares_authorized"] = event.get("shares_authorized")
        copy["as_of_date"] = event.get("as_of_date")
        copy["tag_used_outstanding"] = event.get("tag_used_outstanding")
        copy["tag_used_authorized"] = event.get("tag_used_authorized")
        copy["extracted_facts_json"] = event.get("extracted_facts_json")
        return self.insert_filing_event_version(copy)

    def update_filing_event_shares(
        self,
        accession: str,
        *,
        shares_outstanding: float | None,
        shares_authorized: float | None,
        as_of_date: str | None,
        tag_used_outstanding: str | None,
        tag_used_authorized: str | None,
    ) -> None:
        self.insert_filing_event_shares_version(
            {
                "accession": accession,
                "shares_outstanding": shares_outstanding,
                "shares_authorized": shares_authorized,
                "as_of_date": as_of_date,
                "tag_used_outstanding": tag_used_outstanding,
                "tag_used_authorized": tag_used_authorized,
            }
        )

    @staticmethod
    def _migrate_filing_events_extracted_facts_column_if_needed_on_conn(conn: sqlite3.Connection) -> None:
        cols = CacheStore._filing_events_columns_on_conn(conn)
        if not cols or "extracted_facts_json" in cols:
            return
        conn.execute("ALTER TABLE filing_events ADD COLUMN extracted_facts_json TEXT")

    @staticmethod
    def _migrate_filing_events_content_hash_column_if_needed_on_conn(conn: sqlite3.Connection) -> None:
        cols = CacheStore._filing_events_columns_on_conn(conn)
        if not cols or "content_hash" in cols:
            return
        conn.execute("ALTER TABLE filing_events ADD COLUMN content_hash TEXT NOT NULL DEFAULT ''")

    def insert_filing_event_extracted_facts_version(self, event: dict[str, Any]) -> int | None:
        accession = (event.get("accession") or "").strip()
        if not accession:
            return None
        current = self._conn.execute(
            """
            SELECT *
            FROM filing_events
            WHERE accession = ? AND effective_until IS NULL
            ORDER BY version DESC, id DESC
            LIMIT 1
            """,
            (accession,),
        ).fetchone()
        if not current:
            return None
        copy = dict(current)
        resolved = self.resolve_ticker_for_cik(current["cik"])
        if resolved is not None:
            copy["ticker"] = resolved
        copy["extracted_facts_json"] = event.get("extracted_facts_json")
        return self.insert_filing_event_version(copy)

    def update_filing_event_extracted_facts(self, accession: str, extracted_facts_json: str | None) -> None:
        self.insert_filing_event_extracted_facts_version(
            {
                "accession": accession,
                "extracted_facts_json": extracted_facts_json,
            }
        )

    def upsert_sec_trading_suspension(self, event: dict[str, Any]) -> bool:
        """Upsert an SEC trading suspension row.

        Returns True when a new row is inserted, False when an existing source event
        is refreshed.
        """
        event_key = str(event.get("event_key") or "").strip()
        if not event_key:
            return False
        existing = self._conn.execute(
            "SELECT 1 FROM sec_trading_suspensions WHERE event_key = ? LIMIT 1",
            (event_key,),
        ).fetchone()
        now = int(time.time())
        self._write(
            """
            INSERT INTO sec_trading_suspensions (
                event_key,
                source,
                source_id,
                symbol,
                cik,
                company_name,
                release_no,
                order_url,
                source_url,
                effective_at,
                observed_at,
                expires_at,
                reason_code,
                reason_text,
                mapping_confidence,
                raw_payload_sha256,
                created_at,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(event_key) DO UPDATE SET
                observed_at = excluded.observed_at,
                expires_at = excluded.expires_at,
                reason_text = excluded.reason_text,
                mapping_confidence = excluded.mapping_confidence,
                raw_payload_sha256 = excluded.raw_payload_sha256,
                updated_at = excluded.updated_at
            """,
            (
                event_key,
                event.get("source") or "sec",
                event.get("source_id") or event_key,
                event.get("symbol"),
                event.get("cik"),
                event.get("company_name") or "",
                event.get("release_no"),
                event.get("order_url"),
                event.get("source_url"),
                int(event.get("effective_at") or now),
                int(event.get("observed_at") or now),
                int(event.get("expires_at") or now),
                event.get("reason_code") or "H10",
                event.get("reason_text") or "",
                event.get("mapping_confidence") or "unmapped",
                event.get("raw_payload_sha256") or "",
                now,
                now,
            ),
        )
        return existing is None

    def list_sec_trading_suspensions(
        self,
        *,
        since_epoch: int | None = None,
        current_only: bool = False,
        now_epoch: int | None = None,
        symbols: list[str] | None = None,
        after_id: int = 0,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        where = ["id > ?"]
        params: list[Any] = [int(after_id)]
        if since_epoch is not None:
            where.append("effective_at >= ?")
            params.append(int(since_epoch))
        if current_only:
            where.append("expires_at >= ?")
            params.append(int(time.time()) if now_epoch is None else int(now_epoch))
        if symbols:
            normalized = [s.strip().upper() for s in symbols if s.strip()]
            if normalized:
                where.append("symbol IN ({})".format(",".join(["?"] * len(normalized))))
                params.extend(normalized)
        query = (
            "SELECT * FROM sec_trading_suspensions WHERE "
            + " AND ".join(where)
            + " ORDER BY effective_at DESC, id DESC LIMIT ?"
        )
        params.append(max(1, int(limit)))
        rows = self._conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def list_filing_events(
        self,
        *,
        since_epoch: int,
        limit: int,
        forms: list[str] | None = None,
        tickers: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        where = ["e.discovered_at >= ?", "e.effective_until IS NULL"]
        params: list[Any] = [since_epoch]
        if forms:
            # Support both exact matches and "prefix family" queries (e.g., S-1 matches S-1/A).
            # If the caller supplies a LIKE wildcard, honor it as-is.
            like_terms = [f if any(ch in f for ch in ("%","_")) else f"{f}%" for f in forms]
            where.append("(" + " OR ".join(["e.form_type LIKE ?"] * len(like_terms)) + ")")
            params.extend(like_terms)
        if tickers:
            where.append("e.ticker IN ({})".format(",".join(["?"] * len(tickers))))
            params.extend(tickers)

        query = (
            "SELECT e.*, d.status AS doc_status, d.fetched_at AS doc_fetched_at "
            "FROM filing_events e "
            "LEFT JOIN filing_documents d ON d.accession = e.accession "
            "WHERE "
            + " AND ".join(where)
            + " ORDER BY e.discovered_at DESC, e.id DESC LIMIT ?"
        )
        params.append(limit)
        rows = self._conn.execute(query, params).fetchall()
        out = []
        for row in rows:
            d = dict(row)
            d["company_name"] = _normalize_company_name(d.get("company_name"))
            out.append(d)
        return out

    def get_latest_cik_by_ticker(self, ticker: str) -> str | None:
        norm_ticker = (ticker or "").strip().upper()
        if not norm_ticker:
            return None
        row = self._conn.execute(
            """
            SELECT cik
            FROM filing_events
            WHERE ticker = ? AND effective_until IS NULL
            ORDER BY discovered_at DESC, id DESC
            LIMIT 1
            """,
            (norm_ticker,),
        ).fetchone()
        if not row:
            return None
        cik = str(row["cik"] or "").strip()
        return cik or None

    def list_filing_events_after_id(
        self,
        *,
        after_id: int,
        limit: int,
        forms: list[str] | None = None,
        tickers: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        where = ["e.id > ?", "e.effective_until IS NULL"]
        params: list[Any] = [after_id]
        if forms:
            like_terms = [f if any(ch in f for ch in ("%","_")) else f"{f}%" for f in forms]
            where.append("(" + " OR ".join(["e.form_type LIKE ?"] * len(like_terms)) + ")")
            params.extend(like_terms)
        if tickers:
            where.append("e.ticker IN ({})".format(",".join(["?"] * len(tickers))))
            params.extend(tickers)

        query = (
            "SELECT e.*, d.status AS doc_status, d.fetched_at AS doc_fetched_at "
            "FROM filing_events e "
            "LEFT JOIN filing_documents d ON d.accession = e.accession "
            "WHERE "
            + " AND ".join(where)
            + " ORDER BY e.id ASC LIMIT ?"
        )
        params.append(limit)
        rows = self._conn.execute(query, params).fetchall()
        out = []
        for row in rows:
            d = dict(row)
            d["company_name"] = _normalize_company_name(d.get("company_name"))
            out.append(d)
        return out

    def list_hotlist(
        self,
        *,
        since_epoch: int,
        limit: int,
        min_events: int = 1,
        forms: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        where = ["discovered_at >= ?", "ticker IS NOT NULL", "effective_until IS NULL"]
        params: list[Any] = [since_epoch]
        if forms:
            like_terms = [f if any(ch in f for ch in ("%","_")) else f"{f}%" for f in forms]
            where.append("(" + " OR ".join(["form_type LIKE ?"] * len(like_terms)) + ")")
            params.extend(like_terms)

        where_sql = " AND ".join(where)
        query = f"""
            WITH filtered AS (
                SELECT *
                FROM filing_events
                WHERE {where_sql}
            ),
            ranked AS (
                SELECT
                    *,
                    ROW_NUMBER() OVER (
                        PARTITION BY ticker
                        ORDER BY discovered_at DESC, id DESC
                    ) AS rn
                FROM filtered
            ),
            agg AS (
                SELECT
                    ticker,
                    COUNT(*) AS event_count,
                    MAX(discovered_at) AS last_discovered_at,
                    MAX(id) AS last_id,
                    SUM(CASE WHEN form_type LIKE 'S-1%' THEN 1 ELSE 0 END) AS s1_count,
                    SUM(CASE WHEN form_type LIKE 'S-3%' THEN 1 ELSE 0 END) AS s3_count,
                    SUM(CASE WHEN form_type LIKE '424B%' THEN 1 ELSE 0 END) AS b424_count,
                    SUM(CASE WHEN form_type LIKE '8-K%' THEN 1 ELSE 0 END) AS k8_count,
                    SUM(CASE WHEN form_type LIKE '10-Q%' THEN 1 ELSE 0 END) AS q10_count,
                    SUM(CASE WHEN form_type LIKE '10-K%' THEN 1 ELSE 0 END) AS k10_count,
                    SUM(CASE WHEN form_type LIKE 'S-8%' THEN 1 ELSE 0 END) AS s8_count,
                    SUM(
                        CASE
                            WHEN REPLACE(form_type, ' ', '') IN ('DEF14A','DEFA14A','PRE14A','PREM14A')
                            THEN 1
                            ELSE 0
                        END
                    ) AS proxy_count
                FROM filtered
                GROUP BY ticker
                HAVING COUNT(*) >= ?
            )
            SELECT
                a.ticker,
                a.event_count,
                a.last_discovered_at,
                a.last_id,
                a.s1_count,
                a.s3_count,
                a.b424_count,
                a.k8_count,
                a.q10_count,
                a.k10_count,
                a.s8_count,
                a.proxy_count,
                r.form_type AS last_form_type,
                r.filed_date AS last_filed_date,
                r.updated_at AS last_updated_at,
                r.index_url AS last_index_url,
                r.company_name,
                r.shares_outstanding,
                r.shares_authorized,
                r.as_of_date,
                r.tag_used_outstanding,
                r.tag_used_authorized,
                d.status AS last_doc_status,
                d.fetched_at AS last_doc_fetched_at
            FROM agg a
            JOIN ranked r
                ON r.ticker = a.ticker
               AND r.rn = 1
            LEFT JOIN filing_documents d
                ON d.accession = r.accession
            ORDER BY a.last_discovered_at DESC, a.last_id DESC, a.ticker ASC
            LIMIT ?
        """
        params_with_agg = params + [min_events, limit]
        rows = self._conn.execute(query, params_with_agg).fetchall()
        out = []
        for row in rows:
            d = dict(row)
            d["company_name"] = _normalize_company_name(d.get("company_name"))
            out.append(d)
        return out

    def close(self) -> None:
        self._conn.close()
