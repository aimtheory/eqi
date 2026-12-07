"""Observe persisted history, including rollback and restored-source divergence."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from eqi.sec_fact_history import (
    ActiveTransaction,
    Checkpoint,
    FactHistory,
    HistoryDiverged,
)
from eqi.sec_facts import (
    ChangeKind,
    FactCoordinates,
    Observation,
    PublicationEvidence,
    StructuredFact,
)


@pytest.fixture
def db() -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(":memory:")) as connection:
        yield connection


@pytest.fixture
def history(db: sqlite3.Connection) -> FactHistory:
    return FactHistory(db, generation="source-1")


def _fact(value: str = "100") -> StructuredFact:
    return StructuredFact(
        coordinates=FactCoordinates(
            cik="0000123456",
            accession="0000123456-26-000001",
            namespace="us-gaap",
            concept="CommonStockSharesOutstanding",
            unit="shares",
            period_end=date(2026, 1, 1),
        ),
        value=Decimal(value),
    )


def _observation(hour: int) -> Observation:
    return Observation(
        scope="companyfacts:0000123456",
        observed_at=datetime(2026, 1, 2, hour, tzinfo=timezone.utc),
        response_digest=f"response-{hour}",
        complete=True,
    )


def test_unchanged_refresh_reuses_content_and_original_observation(
    db: sqlite3.Connection, history: FactHistory,
) -> None:
    origin = history.checkpoint()
    fact = _fact()
    history.observe(fact, _observation(1))

    result = history.observe(fact, _observation(2))

    assert result is None
    assert db.execute("SELECT COUNT(*) FROM sec_fact_contents").fetchone()[0] == 1
    assert len(history.changes_after(origin)) == 1
    assert history.read_fact(fact.content_id).first_observed_at == _observation(1).observed_at


def test_return_to_old_value_records_transition_without_copying_content(
    db: sqlite3.Connection, history: FactHistory,
) -> None:
    origin = history.checkpoint()
    history.observe(_fact("100"), _observation(1))
    history.observe(_fact("200"), _observation(2))

    history.observe(_fact("100"), _observation(3))

    events = history.changes_after(origin)
    assert [event.content_id for event in events] == [
        _fact("100").content_id, _fact("200").content_id, _fact("100").content_id,
    ]
    assert [event.kind for event in events] == [ChangeKind.PRESENT] * 3
    assert db.execute("SELECT COUNT(*) FROM sec_fact_contents").fetchone()[0] == 2


def test_reappearance_records_presence_without_copying_content(
    db: sqlite3.Connection, history: FactHistory,
) -> None:
    origin = history.checkpoint()
    fact = _fact()
    history.observe(fact, _observation(1))
    history.observe_absence(fact.coordinates, _observation(2))

    history.observe(fact, _observation(3))

    events = history.changes_after(origin)
    assert [event.kind for event in events] == [ChangeKind.PRESENT, ChangeKind.ABSENT, ChangeKind.PRESENT]
    assert [event.content_id for event in events] == [fact.content_id, None, fact.content_id]
    assert db.execute("SELECT COUNT(*) FROM sec_fact_contents").fetchone()[0] == 1


def test_partial_response_cannot_establish_absence(history: FactHistory) -> None:
    fact = _fact()
    history.observe(fact, _observation(1))
    checkpoint = history.checkpoint()

    result = history.observe_absence(fact.coordinates, replace(_observation(2), complete=False))

    assert result is None
    assert history.checkpoint() == checkpoint


def test_source_scopes_have_independent_state_without_copying_content(
    db: sqlite3.Connection, history: FactHistory,
) -> None:
    origin = history.checkpoint()
    fact = _fact()
    history.observe(fact, _observation(1))

    history.observe(fact, replace(_observation(2), scope="filing:0000123456-26-000001"))

    assert [event.scope for event in history.changes_after(origin)] == [
        "companyfacts:0000123456", "filing:0000123456-26-000001",
    ]
    assert db.execute("SELECT COUNT(*) FROM sec_fact_contents").fetchone()[0] == 1


def test_later_evidence_is_a_separate_event_without_backdating_observation(
    db: sqlite3.Connection, history: FactHistory,
) -> None:
    fact = _fact()
    history.observe(fact, _observation(1))
    checkpoint = history.checkpoint()
    evidence = PublicationEvidence(
        reference="filing-proof-1",
        public_available_at=datetime(2026, 1, 1, 18, tzinfo=timezone.utc),
    )

    history.observe(fact, replace(_observation(2), evidence=evidence))

    events = history.changes_after(checkpoint)
    assert [(event.kind, event.observed_at, event.evidence) for event in events] == [
        (ChangeKind.EVIDENCE, _observation(2).observed_at, evidence),
    ]
    assert history.read_fact(fact.content_id).first_observed_at == _observation(1).observed_at
    assert db.execute("SELECT COUNT(*) FROM sec_fact_contents").fetchone()[0] == 1


def test_failed_event_write_rolls_back_new_content_and_checkpoint(
    db: sqlite3.Connection, history: FactHistory,
) -> None:
    checkpoint = history.checkpoint()
    db.execute(
        """CREATE TRIGGER reject_event BEFORE INSERT ON sec_fact_events
        BEGIN SELECT RAISE(ABORT, 'forced event failure'); END"""
    )

    with pytest.raises(sqlite3.IntegrityError, match="forced event failure"):
        history.observe(_fact(), _observation(1))

    assert db.execute("SELECT COUNT(*) FROM sec_fact_contents").fetchone()[0] == 0
    assert history.checkpoint() == checkpoint


def test_reopening_preserves_history_and_checkpoint(tmp_path: Path) -> None:
    database = tmp_path / "facts.sqlite"
    with closing(sqlite3.connect(database)) as connection:
        original = FactHistory(connection, generation="source-1")
        origin = original.checkpoint()
        original.observe(_fact(), _observation(1))
        checkpoint = original.checkpoint()
        events = original.changes_after(origin)

    with closing(sqlite3.connect(database)) as connection:
        reopened = FactHistory(connection, generation="source-1")

        assert reopened.checkpoint() == checkpoint
        assert reopened.changes_after(origin) == events


def test_restore_divergence_is_detected_after_passing_old_checkpoint(
    db: sqlite3.Connection, history: FactHistory,
) -> None:
    history.observe(_fact("100"), _observation(1))
    with closing(sqlite3.connect(":memory:")) as restored_connection:
        db.backup(restored_connection)
        history.observe(_fact("200"), _observation(2))
        exported_checkpoint = history.checkpoint()
        history.observe(_fact("300"), _observation(3))
        history.verify_checkpoint(exported_checkpoint)
        restored = FactHistory(restored_connection, generation="source-1")
        restored.observe(_fact("400"), _observation(2))
        restored.observe(_fact("500"), _observation(3))

        with pytest.raises(HistoryDiverged):
            restored.verify_checkpoint(exported_checkpoint)

        assert restored.checkpoint().sequence == 3


def test_borrowed_caller_transaction_is_not_rolled_back(
    db: sqlite3.Connection, history: FactHistory,
) -> None:
    db.execute("CREATE TABLE caller_work (value INTEGER)")
    db.execute("INSERT INTO caller_work VALUES (7)")

    with pytest.raises(ActiveTransaction):
        history.observe(_fact(), _observation(1))

    assert db.in_transaction
    assert db.execute("SELECT value FROM caller_work").fetchone()[0] == 7
    db.rollback()
    assert db.execute("SELECT COUNT(*) FROM caller_work").fetchone()[0] == 0


@pytest.mark.parametrize("limit", [-1, 0, 1001])
def test_invalid_page_limit_cannot_request_unbounded_history(
    history: FactHistory, limit: int,
) -> None:
    with pytest.raises(ValueError, match="limit"):
        history.changes_after(history.checkpoint(), limit=limit)


def test_empty_generation_cannot_create_ambiguous_source_identity(db: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="generation"):
        FactHistory(db, generation="")


def test_ordinary_refresh_does_not_erase_previously_observed_evidence(history: FactHistory) -> None:
    fact = _fact()
    proof = PublicationEvidence(reference="filing-proof-1")
    history.observe(fact, replace(_observation(1), evidence=proof))
    checkpoint = history.checkpoint()

    result = history.observe(fact, _observation(2))

    assert result is None
    assert history.checkpoint() == checkpoint


@pytest.mark.parametrize("replacement", [None, Decimal(200)], ids=["absent", "different-value"])
def test_evidence_for_old_content_does_not_change_current_presence(
    db: sqlite3.Connection, history: FactHistory, replacement: Decimal | None,
) -> None:
    fact = _fact()
    history.observe(fact, _observation(1))
    if replacement is None:
        history.observe_absence(fact.coordinates, _observation(2))
    else:
        history.observe(replace(fact, value=replacement), _observation(2))
    checkpoint = history.checkpoint()
    proof = PublicationEvidence(reference="filing-proof-1")

    history.record_evidence(fact.content_id, replace(_observation(3), evidence=proof))

    events = history.changes_after(checkpoint)
    assert [(event.kind, event.content_id, event.evidence) for event in events] == [
        (ChangeKind.EVIDENCE, fact.content_id, proof),
    ]
    if replacement is None:
        assert history.observe_absence(fact.coordinates, _observation(4)) is None
    else:
        assert history.observe(replace(fact, value=replacement), _observation(4)) is None
    assert history.record_evidence(fact.content_id, replace(_observation(5), evidence=proof)) is None
    assert history.read_fact(fact.content_id).first_observed_at == _observation(1).observed_at
    assert db.execute("SELECT COUNT(*) FROM sec_fact_contents").fetchone()[0] == (
        1 if replacement is None else 2
    )


def test_bounded_pages_resume_after_last_returned_event(history: FactHistory) -> None:
    cursor = history.checkpoint()
    for hour, value in enumerate(["100", "200", "100"], start=1):
        history.observe(_fact(value), _observation(hour))

    for sequence in [1, 2, 3]:
        page = history.changes_after(cursor, limit=1)
        assert [event.sequence for event in page] == [sequence]
        cursor = Checkpoint(cursor.generation, page[0].sequence, page[0].digest)

    assert history.changes_after(cursor, limit=1) == ()
