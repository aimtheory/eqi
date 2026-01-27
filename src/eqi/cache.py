from __future__ import annotations

import json
import sqlite3
import time
from typing import Any


class CacheStore:
    def __init__(self, db_path: str) -> None:
        self._conn = sqlite3.connect(db_path)
        self._conn.row_factory = sqlite3.Row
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
        self._conn.commit()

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

    def close(self) -> None:
        self._conn.close()
