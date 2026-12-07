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
from eqi.sec_facts import ChangeKind

CIK = "0000123456"
OBSERVED_AT = datetime(2026, 2, 1, tzinfo=timezone.utc)


def _settings(database: Path, *, enable_shares: bool = False) -> Settings:
    return Settings(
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
        enable_shares_enrichment=enable_shares,
        shares_enrichment_batch_ciks=10,
        shares_enrichment_interval_seconds=1.0,
    )


def _entry(value: RawJson, *, end: str = "2025-12-31") -> dict[str, RawJson]:
    return {
        "val": value,
        "start": "2025-01-01",
        "end": end,
        "filed": "2026-01-31",
        "accn": "0000123456-26-000001",
        "form": "10-K",
    }


def _concept(entries: list[RawJson]) -> dict[str, RawJson]:
    return {"units": {"USD": entries}}


def _payload(*entries: RawJson) -> dict[str, RawJson]:
    return {
        "cik": CIK,
        "facts": {"us-gaap": {"Assets": _concept(list(entries))}},
    }


def _ingest(history: FactHistory, payload: RawJson, complete: bool = True):
    return ingest_companyfacts(
        history=history,
        cik=CIK,
        payload=payload,
        observed_at=OBSERVED_AT,
        complete=complete,
    )


def test_simultaneous_conflicts_are_idempotent_and_resolution_is_a_transition() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        history = FactHistory(connection, generation="companyfacts-v1")
        conflict = _payload(_entry(Decimal(10)), _entry(Decimal(11)))
        origin = history.checkpoint()
        first = _ingest(history, conflict)
        conflict_count = connection.execute(
            "SELECT alternative_count FROM sec_fact_refresh_heads",
        ).fetchone()[0]

        repeated = _ingest(history, _payload(_entry(Decimal(11)), _entry(Decimal(10))))
        resolved = _ingest(history, _payload(_entry(Decimal(11))))

        assert [event.kind for event in first.events] == [ChangeKind.PRESENT] * 2
        assert len({event.content_id for event in first.events}) == 2
        assert len({event.response_digest for event in first.events}) == 1
        assert conflict_count == 2
        assert repeated.events == ()
        assert [event.kind for event in resolved.events] == [ChangeKind.PRESENT]
        assert connection.execute(
            "SELECT alternative_count FROM sec_fact_refresh_heads",
        ).fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM sec_fact_contents").fetchone()[0] == 2
        conflict_members = tuple(sorted(
            event.content_id for event in first.events if event.content_id is not None
        ))
        historical = history.changes_after(origin)
        assert all(event.alternatives == conflict_members for event in historical[:2])
        assert historical[-1].alternatives == (resolved.events[0].content_id,)


def test_partial_conflict_cannot_change_presence_or_alternative_state() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        history = FactHistory(connection, generation="companyfacts-v1")
        conflict = _payload(_entry(Decimal(10)), _entry(Decimal(11)))
        _ingest(history, conflict)
        populated = history.checkpoint()

        partial = _ingest(history, _payload(_entry(Decimal(10))), complete=False)

        assert partial.events == ()
        assert history.checkpoint() == populated
        assert connection.execute(
            "SELECT alternative_count FROM sec_fact_refresh_heads",
        ).fetchone()[0] == 2
        assert _ingest(history, conflict).events == ()


def test_watcher_rejects_http_206_without_absence_but_accepts_complete_empty_200(tmp_path: Path) -> None:
    database = tmp_path / "eqi.sqlite"
    cache = CacheStore(str(database))
    settings = _settings(database)
    full = b'{"cik":123456,"facts":{"us-gaap":{"Assets":{"units":{"USD":[{"val":100}]}}}}}'
    empty = b'{"cik":123456,"facts":{}}'
    responses = iter([
        httpx.Response(200, content=full),
        httpx.Response(206, headers={"Content-Range": "bytes 0-20/21"}, content=empty),
        httpx.Response(200, content=empty),
    ])

    def fetcher(url: str, **kwargs: RawJson) -> httpx.Response:
        response = next(responses)
        response.request = httpx.Request("GET", url)
        return response

    client = SecClient(settings=settings, cache=cache, fetcher=fetcher)
    history = cache.fact_history(generation="sec-companyfacts-v1")
    origin = history.checkpoint()
    _fetch_companyfacts(sec=client, cache=cache, cik=CIK)
    populated = history.checkpoint()

    with pytest.raises(httpx.HTTPStatusError):
        _fetch_companyfacts(sec=client, cache=cache, cik=CIK)

    assert history.checkpoint() == populated
    _fetch_companyfacts(sec=client, cache=cache, cik=CIK)
    events = history.changes_after(origin)
    assert [event.kind for event in events] == [ChangeKind.PRESENT, ChangeKind.ABSENT]
    cache.close()


def test_wrong_issuer_response_cannot_reconcile_requested_scope() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        history = FactHistory(connection, generation="companyfacts-v1")
        _ingest(history, _payload(_entry(Decimal(100))))
        populated = history.checkpoint()
        equivalent_identity = _payload(_entry(Decimal(100)))
        equivalent_identity["cik"] = 123456

        assert _ingest(history, equivalent_identity).events == ()
        with pytest.raises(InvalidCompanyFacts, match="cik"):
            _ingest(history, {"cik": 999999, "facts": {}})

        assert history.checkpoint() == populated


def test_missing_returned_cik_cannot_authorize_absence() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        history = FactHistory(connection, generation="companyfacts-v1")
        _ingest(history, _payload(_entry(Decimal(100))))
        populated = history.checkpoint()

        with pytest.raises(InvalidCompanyFacts, match="cik"):
            _ingest(history, {"facts": {}})

        assert history.checkpoint() == populated


def test_missing_value_member_rejects_entire_refresh() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        history = FactHistory(connection, generation="companyfacts-v1")
        origin = history.checkpoint()
        malformed = _entry(Decimal(200), end="2025-09-30")
        del malformed["val"]

        with pytest.raises(InvalidCompanyFacts, match="val"):
            _ingest(history, _payload(_entry(Decimal(100)), malformed))

        assert history.checkpoint() == origin
        assert connection.execute("SELECT COUNT(*) FROM sec_fact_contents").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM sec_fact_heads").fetchone()[0] == 0


def test_explicit_null_value_is_distinct_from_missing_member() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        history = FactHistory(connection, generation="companyfacts-v1")

        result = _ingest(history, _payload(_entry(None)))

        assert len(result.events) == 1
        content_id = result.events[0].content_id
        assert content_id is not None
        assert '"value":null' in history.read_fact(content_id).canonical_json


def test_object_key_order_does_not_change_replayed_checkpoint() -> None:
    assets = {"Assets": _concept([_entry(Decimal(100))])}
    liabilities = {"Liabilities": _concept([_entry(Decimal(50))])}
    forward = {"cik": CIK, "facts": {"us-gaap": {**assets, **liabilities}}}
    reversed_concepts = {"cik": CIK, "facts": {"us-gaap": {**liabilities, **assets}}}
    with closing(sqlite3.connect(":memory:")) as first_db, closing(sqlite3.connect(":memory:")) as second_db:
        first = FactHistory(first_db, generation="companyfacts-v1")
        second = FactHistory(second_db, generation="companyfacts-v1")
        origin = first.checkpoint()

        first_receipt = _ingest(first, forward)
        second_receipt = _ingest(second, reversed_concepts)

        assert first_receipt.response_digest == second_receipt.response_digest
        assert first.changes_after(origin) == second.changes_after(origin)
        assert first.checkpoint() == second.checkpoint()
