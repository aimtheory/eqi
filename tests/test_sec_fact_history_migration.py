import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timezone
from decimal import Decimal

from eqi.sec_fact_history import Checkpoint, FactHistory
from eqi.sec_facts import ContentId, FactCoordinates, Observation, StructuredFact


def test_existing_event_table_gains_alternative_membership_without_losing_checkpoint() -> None:
    generation = "companyfacts-v1"
    origin = hashlib.sha256(json.dumps(["sec-fact-history-v1", generation]).encode()).hexdigest()
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute(
            "CREATE TABLE sec_fact_meta "
            "(singleton INTEGER PRIMARY KEY CHECK(singleton=1), generation TEXT NOT NULL)",
        )
        connection.execute("INSERT INTO sec_fact_meta VALUES (1, ?)", (generation,))
        connection.execute(
            """CREATE TABLE sec_fact_events (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT,
            scope TEXT NOT NULL, coordinates_id TEXT NOT NULL, content_id TEXT,
            kind TEXT NOT NULL, observed_at TEXT NOT NULL, response_digest TEXT NOT NULL,
            evidence_json TEXT NOT NULL, previous_digest TEXT NOT NULL, digest TEXT NOT NULL)""",
        )
        connection.execute(
            """INSERT INTO sec_fact_events VALUES (
            1, 'companyfacts:0000123456', 'old-coordinates', 'old-content', 'present',
            '2026-01-01T00:00:00+00:00', 'old-response',
            '{\"reference\":null,\"public_available_at\":null}', ?, 'old-digest')""",
            (origin,),
        )
        connection.commit()

        history = FactHistory(connection, generation=generation)

        assert history.checkpoint() == Checkpoint(generation, 1, "old-digest")
        history.verify_checkpoint(Checkpoint(generation, 1, "old-digest"))
        migrated = history.changes_after(Checkpoint(generation, 0, origin))
        assert migrated[0].alternatives == (ContentId("old-content"),)
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(sec_fact_events)").fetchall()
        }
        assert "alternatives_json" in columns
        fact = StructuredFact(
            coordinates=FactCoordinates(
                cik="0000123456",
                accession="0000123456-26-000001",
                namespace="us-gaap",
                concept="Assets",
                unit="USD",
                period_end=date(2025, 12, 31),
            ),
            value=Decimal(100),
        )
        event = history.observe(fact, Observation(
            scope="companyfacts:0000123456",
            observed_at=datetime(2026, 2, 1, tzinfo=timezone.utc),
            response_digest="new-response",
            complete=True,
        ))
        assert event is not None
        assert event.alternatives == (fact.content_id,)
        assert event.previous_digest == "old-digest"
