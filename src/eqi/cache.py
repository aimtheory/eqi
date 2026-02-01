from __future__ import annotations

import json
import re
import sqlite3
import time
from typing import Any

_STATE_SUFFIX_RE = re.compile(r"\s*[\\/]{1}([A-Z]{2})[\\/]{1}\s*$")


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
    def __init__(self, db_path: str) -> None:
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        # Allow concurrent readers while the background watcher writes.
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cache_entries (
                cache_key TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL,
                fetched_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS app_state (
                state_key TEXT PRIMARY KEY,
                state_value_json TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS filing_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                accession TEXT UNIQUE NOT NULL,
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
                tag_used_authorized TEXT
            )
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_filing_events_discovered_at ON filing_events(discovered_at DESC)"
        )
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_filing_events_ticker ON filing_events(ticker)")
        self._conn.commit()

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
        self._conn.execute(
            """
            INSERT INTO app_state (state_key, state_value_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(state_key) DO UPDATE SET
                state_value_json = excluded.state_value_json,
                updated_at = excluded.updated_at
            """,
            (key, payload_json, now),
        )
        self._conn.commit()

    def count_filing_events(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) AS cnt FROM filing_events").fetchone()
        if not row:
            return 0
        return int(row["cnt"] or 0)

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
                ticker IS NOT NULL
                AND (shares_outstanding IS NULL OR shares_authorized IS NULL)
            """
        ).fetchone()
        if not row:
            return 0
        return int(row["cnt"] or 0)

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
                    ticker IS NOT NULL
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
        cur = self._conn.execute(
            """
            UPDATE filing_events
            SET
                shares_outstanding = ?,
                shares_authorized = ?,
                as_of_date = ?,
                tag_used_outstanding = ?,
                tag_used_authorized = ?
            WHERE
                cik = ?
                AND ticker IS NOT NULL
                AND (shares_outstanding IS NULL OR shares_authorized IS NULL)
            """,
            (
                shares_outstanding,
                shares_authorized,
                as_of_date,
                tag_used_outstanding,
                tag_used_authorized,
                cik,
            ),
        )
        self._conn.commit()
        return int(cur.rowcount or 0)

    def get_json(self, key: str) -> Any | None:
        now = int(time.time())
        row = self._conn.execute(
            "SELECT payload_json, expires_at FROM cache_entries WHERE cache_key = ?",
            (key,),
        ).fetchone()
        if not row:
            return None
        if row["expires_at"] < now:
            self._conn.execute("DELETE FROM cache_entries WHERE cache_key = ?", (key,))
            self._conn.commit()
            return None
        return json.loads(row["payload_json"])

    def set_json(self, key: str, payload: Any, ttl_seconds: int) -> None:
        now = int(time.time())
        expires_at = now + ttl_seconds
        payload_json = json.dumps(payload)
        self._conn.execute(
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
        self._conn.commit()

    def insert_filing_event(self, event: dict[str, Any]) -> int | None:
        """Insert a filing event if it doesn't already exist.

        Returns the new row id if inserted, otherwise None.
        """
        now = int(time.time())
        cur = self._conn.execute(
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
                discovered_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.get("accession"),
                event.get("cik"),
                event.get("ticker"),
                event.get("form_type"),
                event.get("filed_date"),
                event.get("updated_at"),
                event.get("index_url"),
                event.get("company_name"),
                event.get("title"),
                now,
            ),
        )
        self._conn.commit()
        if cur.rowcount == 0:
            return None
        return int(cur.lastrowid)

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
        self._conn.execute(
            """
            UPDATE filing_events
            SET
                shares_outstanding = ?,
                shares_authorized = ?,
                as_of_date = ?,
                tag_used_outstanding = ?,
                tag_used_authorized = ?
            WHERE accession = ?
            """,
            (
                shares_outstanding,
                shares_authorized,
                as_of_date,
                tag_used_outstanding,
                tag_used_authorized,
                accession,
            ),
        )
        self._conn.commit()

    def list_filing_events(
        self,
        *,
        since_epoch: int,
        limit: int,
        forms: list[str] | None = None,
        tickers: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        where = ["discovered_at >= ?"]
        params: list[Any] = [since_epoch]
        if forms:
            # Support both exact matches and "prefix family" queries (e.g., S-1 matches S-1/A).
            # If the caller supplies a LIKE wildcard, honor it as-is.
            like_terms = [f if any(ch in f for ch in ("%","_")) else f"{f}%" for f in forms]
            where.append("(" + " OR ".join(["form_type LIKE ?"] * len(like_terms)) + ")")
            params.extend(like_terms)
        if tickers:
            where.append("ticker IN ({})".format(",".join(["?"] * len(tickers))))
            params.extend(tickers)

        query = (
            "SELECT * FROM filing_events WHERE "
            + " AND ".join(where)
            + " ORDER BY discovered_at DESC, id DESC LIMIT ?"
        )
        params.append(limit)
        rows = self._conn.execute(query, params).fetchall()
        out = []
        for row in rows:
            d = dict(row)
            d["company_name"] = _normalize_company_name(d.get("company_name"))
            out.append(d)
        return out

    def list_filing_events_after_id(
        self,
        *,
        after_id: int,
        limit: int,
        forms: list[str] | None = None,
        tickers: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        where = ["id > ?"]
        params: list[Any] = [after_id]
        if forms:
            like_terms = [f if any(ch in f for ch in ("%","_")) else f"{f}%" for f in forms]
            where.append("(" + " OR ".join(["form_type LIKE ?"] * len(like_terms)) + ")")
            params.extend(like_terms)
        if tickers:
            where.append("ticker IN ({})".format(",".join(["?"] * len(tickers))))
            params.extend(tickers)

        query = "SELECT * FROM filing_events WHERE " + " AND ".join(where) + " ORDER BY id ASC LIMIT ?"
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
        where = ["discovered_at >= ?", "ticker IS NOT NULL"]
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
                r.tag_used_authorized
            FROM agg a
            JOIN ranked r
                ON r.ticker = a.ticker
               AND r.rn = 1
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
