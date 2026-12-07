import json
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
import httpx

from eqi.cache import CacheStore
from eqi.config import Settings
from eqi.sec_client import SecClient
from eqi.sec_fact_history import FactHistory
from eqi.sec_fact_ingestion import (
    IngestionReceipt,
    InvalidCompanyFacts,
    RawJson,
    ingest_companyfacts,
)
from eqi.sec_facts import ChangeKind

CIK = "0000123456"
FIXTURES = Path(__file__).parent / "fixtures"


def _observed_at(hour: int) -> datetime:
    return datetime(2026, 2, 1, hour, tzinfo=timezone.utc)


def _entry(
    value: Decimal | str,
    *,
    accession: str = "0000123456-26-000001",
    end: str = "2025-12-31",
) -> dict[str, RawJson]:
    return {
        "val": value,
        "start": "2025-01-01",
        "end": end,
        "filed": "2026-01-31",
        "accn": accession,
        "form": "10-K",
        "fy": "2025",
        "fp": "FY",
    }


def _payload(
    *entries: dict[str, RawJson],
    liabilities: Sequence[dict[str, RawJson]] = (),
) -> dict[str, RawJson]:
    concepts: dict[str, RawJson] = {"Assets": {"units": {"USD": list(entries)}}}
    if liabilities:
        concepts["Liabilities"] = {"units": {"USD": list(liabilities)}}
    return {
        "cik": CIK,
        "entityName": "Issuer without a ticker or universe membership",
        "facts": {"us-gaap": concepts},
    }


def _ingest(
    history: FactHistory,
    payload: RawJson,
    hour: int,
    complete: bool = True,
) -> IngestionReceipt:
    return ingest_companyfacts(
        history=history,
        cik=CIK,
        payload=payload,
        observed_at=_observed_at(hour),
        complete=complete,
    )


def test_identical_refresh_does_not_version_facts_when_response_metadata_changes() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        history = FactHistory(connection, generation="companyfacts-v1")
        origin = history.checkpoint()
        first = _payload(_entry(Decimal("100.00")))
        _ingest(history, first, 1)
        changed_envelope = dict(first)
        changed_envelope["entityName"] = "A changed display name"

        result = _ingest(history, changed_envelope, 2)

        assert result.events == ()
        assert result.response_digest != history.changes_after(origin)[0].response_digest
        assert connection.execute("SELECT COUNT(*) FROM sec_fact_contents").fetchone()[0] == 1
        assert len(history.changes_after(origin)) == 1


def test_corrections_and_amendments_replay_with_identical_history() -> None:
    payloads = [
        _payload(_entry(Decimal("100"))),
        _payload(_entry(Decimal("200"))),
        _payload(_entry(Decimal("200"), accession="0000123456-26-000002")),
    ]
    with closing(sqlite3.connect(":memory:")) as original_db, closing(sqlite3.connect(":memory:")) as replay_db:
        original = FactHistory(original_db, generation="companyfacts-v1")
        replay = FactHistory(replay_db, generation="companyfacts-v1")
        origin = original.checkpoint()

        for hour, payload in enumerate(payloads, start=1):
            _ingest(original, payload, hour)
            _ingest(replay, payload, hour)

        original_events = original.changes_after(origin)
        assert [event.kind for event in original_events] == [
            ChangeKind.PRESENT,
            ChangeKind.PRESENT,
            ChangeKind.PRESENT,
            ChangeKind.ABSENT,
        ]
        assert len({event.coordinates_id for event in original_events}) == 2
        assert original_db.execute("SELECT COUNT(*) FROM sec_fact_contents").fetchone()[0] == 3
        assert replay.changes_after(origin) == original_events
        assert replay.checkpoint() == original.checkpoint()


def test_only_complete_omissions_establish_absence_and_reappearance() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        history = FactHistory(connection, generation="companyfacts-v1")
        liability = _entry(Decimal("50"), accession="0000123456-26-000009", end="2025-09-30")
        both = _payload(_entry(Decimal("100")), liabilities=[liability])
        only_assets = _payload(_entry(Decimal("100")))
        initial = _ingest(history, both, 1)
        liability_content_id = next(
            event.content_id for event in initial.events
            if event.content_id is not None
            and '"concept":"Liabilities"' in history.read_fact(event.content_id).canonical_json
        )
        origin = history.checkpoint()

        partial = _ingest(history, only_assets, 2, complete=False)
        assert partial.events == ()
        assert history.checkpoint() == origin

        complete = _ingest(history, only_assets, 3)
        restored = _ingest(history, both, 4)

        assert [event.kind for event in (*complete.events, *restored.events)] == [
            ChangeKind.ABSENT,
            ChangeKind.PRESENT,
        ]
        assert complete.events[0].content_id is None
        assert restored.events[0].content_id == liability_content_id


def test_invalid_later_entry_cannot_leave_a_partial_refresh() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        history = FactHistory(connection, generation="companyfacts-v1")
        origin = history.checkpoint()
        invalid = _entry(
            Decimal("50"),
            accession="0000123456-26-000009",
            end="not-a-date",
        )
        payload = _payload(_entry(Decimal("100")), liabilities=[invalid])

        with pytest.raises(InvalidCompanyFacts, match="end"):
            _ingest(history, payload, 1)

        assert history.checkpoint() == origin
        assert connection.execute("SELECT COUNT(*) FROM sec_fact_contents").fetchone()[0] == 0


def test_source_decimal_precision_is_retained_without_float_rounding() -> None:
    precise = Decimal("12345678901234567890.123456789")
    with closing(sqlite3.connect(":memory:")) as connection:
        history = FactHistory(connection, generation="companyfacts-v1")

        result = _ingest(history, _payload(_entry(precise)), 1)

        content_id = result.events[0].content_id
        assert content_id is not None
        assert str(precise) in history.read_fact(content_id).canonical_json


def test_recorded_fixture_facts_have_observation_but_unknown_public_availability() -> None:
    payload = json.loads(
        (FIXTURES / "companyfacts_sample.json").read_text(),
        parse_float=Decimal,
        parse_int=Decimal,
    )
    with closing(sqlite3.connect(":memory:")) as connection:
        history = FactHistory(connection, generation="companyfacts-v1")

        result = _ingest(history, payload, 1)

        assert len(result.events) == 5
        assert all(event.kind is ChangeKind.PRESENT for event in result.events)
        assert all(event.observed_at == _observed_at(1) for event in result.events)
        assert all(event.evidence.reference is None for event in result.events)
        assert all(event.evidence.public_available_at is None for event in result.events)


def test_companyfacts_transport_decodes_numbers_as_decimal(tmp_path: Path) -> None:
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
            content=b'{"facts":{"us-gaap":{"Assets":{"units":{"USD":[{"val":12345678901234567890.123456789}]}}}}}',
        )

    client = SecClient(settings=settings, cache=cache, fetcher=fetcher)
    payload = client.fetch_companyfacts(CIK)

    value = payload["facts"]["us-gaap"]["Assets"]["units"]["USD"][0]["val"]
    assert value == Decimal("12345678901234567890.123456789")
    assert isinstance(value, Decimal)
    cache.close()


def test_failed_refresh_transaction_rolls_back_earlier_facts() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        history = FactHistory(connection, generation="companyfacts-v1")
        origin = history.checkpoint()
        connection.execute(
            """CREATE TRIGGER reject_second_event BEFORE INSERT ON sec_fact_events
            WHEN (SELECT COUNT(*) FROM sec_fact_events) = 1
            BEGIN SELECT RAISE(ABORT, 'forced refresh failure'); END""",
        )
        payload = _payload(
            _entry(Decimal("100")),
            liabilities=[_entry(Decimal("50"), accession="0000123456-26-000009")],
        )

        with pytest.raises(sqlite3.IntegrityError, match="forced refresh failure"):
            _ingest(history, payload, 1)

        assert history.checkpoint() == origin
        assert connection.execute("SELECT COUNT(*) FROM sec_fact_contents").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM sec_fact_heads").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM sec_fact_refresh_heads").fetchone()[0] == 0
