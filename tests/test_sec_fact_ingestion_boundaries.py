import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from eqi.cache import CacheStore
from eqi.config import Settings
from eqi.filings_watcher import _fetch_companyfacts
from eqi.sec_client import SecClient
from eqi.sec_fact_history import FactHistory
from eqi.sec_fact_ingestion import InvalidCompanyFacts, RawJson, ingest_companyfacts

CIK = "0000123456"


def _entry(*, filed: RawJson = "2026-01-31") -> dict[str, RawJson]:
    return {
        "val": Decimal(100),
        "start": "2025-01-01",
        "end": "2025-12-31",
        "filed": filed,
        "accn": "0000123456-26-000001",
    }


def _payload(entries: list[RawJson]) -> dict[str, RawJson]:
    return {
        "cik": CIK,
        "facts": {"us-gaap": {"Assets": {"units": {"USD": entries}}}},
    }


def test_numeric_filed_date_rejects_refresh_before_mutation() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        history = FactHistory(connection, generation="companyfacts-v1")
        ingest_companyfacts(
            history=history,
            cik=CIK,
            payload=_payload([_entry()]),
            observed_at=datetime(2026, 2, 1, tzinfo=timezone.utc),
        )
        populated = history.checkpoint()

        with pytest.raises(InvalidCompanyFacts, match="filed"):
            ingest_companyfacts(
                history=history,
                cik=CIK,
                payload=_payload([_entry(filed=2026)]),
                observed_at=datetime(2026, 2, 2, tzinfo=timezone.utc),
            )

        assert history.checkpoint() == populated


def test_empty_concept_with_no_entries_cannot_authorize_absence() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        history = FactHistory(connection, generation="companyfacts-v1")
        ingest_companyfacts(
            history=history,
            cik=CIK,
            payload=_payload([_entry()]),
            observed_at=datetime(2026, 2, 1, tzinfo=timezone.utc),
        )
        populated = history.checkpoint()

        with pytest.raises(InvalidCompanyFacts, match="concept"):
            ingest_companyfacts(
                history=history,
                cik=CIK,
                payload={"cik": CIK, "facts": {"us-gaap": {"": {"units": {"USD": []}}}}},
                observed_at=datetime(2026, 2, 2, tzinfo=timezone.utc),
            )

        assert history.checkpoint() == populated


def test_non_ascii_cik_is_a_typed_ingestion_rejection() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        history = FactHistory(connection, generation="companyfacts-v1")
        origin = history.checkpoint()

        with pytest.raises(InvalidCompanyFacts, match="cik"):
            ingest_companyfacts(
                history=history,
                cik=CIK,
                payload={"cik": "²", "facts": {}},
                observed_at=datetime(2026, 2, 1, tzinfo=timezone.utc),
            )

        assert history.checkpoint() == origin


def test_invalid_response_bytes_are_a_typed_watcher_rejection(tmp_path: Path) -> None:
    database = tmp_path / "eqi.sqlite"
    cache = CacheStore(str(database))
    settings = Settings(
        sec_user_agent="test",
        cache_ttl_seconds=60,
        tickers_cache_ttl_seconds=60,
        cache_db_path=str(database),
        sec_timeout_seconds=5.0,
        sec_rate_limit_rps=10.0,
        enable_filing_watcher=False,
        edgar_poll_interval_seconds=1.0,
        edgar_atom_count=10,
        backfill_on_start=False,
        backfill_days=1,
        backfill_max_events=100,
    )

    def fetcher(url: str, **kwargs: RawJson) -> httpx.Response:
        return httpx.Response(
            200,
            request=httpx.Request("GET", url),
            headers={"Content-Type": "application/json; charset=utf-8"},
            content=b"\xff\xfe",
        )

    client = SecClient(settings=settings, cache=cache, fetcher=fetcher)
    history = cache.fact_history(generation="sec-companyfacts-v1")
    origin = history.checkpoint()

    with pytest.raises(InvalidCompanyFacts, match="source response"):
        _fetch_companyfacts(sec=client, cache=cache, cik=CIK)

    assert history.checkpoint() == origin
    cache.close()
