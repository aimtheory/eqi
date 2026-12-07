# noqa: SIZE_OK — the event chain and current-state index share one transaction invariant.
"""Transactional, source-scoped history over immutable SEC fact content."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from eqi.sec_facts import (
    ChangeKind,
    ContentId,
    CoordinatesId,
    FactCoordinates,
    Observation,
    PublicationEvidence,
    StructuredFact,
    assert_never,
    utc_text,
)

MAX_PAGE_SIZE: Final = 1000


@dataclass(frozen=True, slots=True)
class Checkpoint:
    generation: str
    sequence: int
    digest: str


@dataclass(frozen=True, slots=True)
class StoredFact:
    content_id: ContentId
    coordinates_id: CoordinatesId
    canonical_json: str
    first_observed_at: datetime


@dataclass(frozen=True, slots=True)
class HistoryEvent:
    sequence: int
    scope: str
    coordinates_id: CoordinatesId
    content_id: ContentId | None
    kind: ChangeKind
    observed_at: datetime
    response_digest: str
    evidence: PublicationEvidence
    previous_digest: str
    digest: str
    alternatives: tuple[ContentId, ...] = ()


@dataclass(frozen=True, slots=True)
class _Transition:
    coordinates_id: CoordinatesId
    content_id: ContentId | None
    kind: ChangeKind
    observation: Observation
    alternatives: tuple[ContentId, ...] = ()


class HistoryDiverged(RuntimeError):
    def __init__(self, expected: Checkpoint, actual: Checkpoint | None) -> None:
        self.expected = expected
        self.actual = actual
        super().__init__(f"Source history differs at sequence {expected.sequence}")


class ActiveTransaction(RuntimeError):
    """The injected connection already has a transaction owned by its caller."""


class InvalidGeneration(ValueError):
    def __init__(self, generation: str) -> None:
        self.generation = generation
        super().__init__("Source generation must be nonempty")


class InvalidPageSize(ValueError):
    def __init__(self, limit: int) -> None:
        self.limit = limit
        super().__init__(f"History page limit must be between 1 and {MAX_PAGE_SIZE}")


class MissingFact(LookupError):
    def __init__(self, content_id: ContentId) -> None:
        self.content_id = content_id
        super().__init__(f"Unknown fact content: {content_id}")


class FactHistory:
    def __init__(self, connection: sqlite3.Connection, *, generation: str) -> None:
        if not generation:
            raise InvalidGeneration(generation)
        self._conn = connection
        self._generation = generation
        self._origin = hashlib.sha256(json.dumps(["sec-fact-history-v1", generation]).encode()).hexdigest()
        with self._transaction():
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS sec_fact_meta "
                "(singleton INTEGER PRIMARY KEY CHECK(singleton=1), generation TEXT NOT NULL)"
            )
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS sec_fact_contents (
                content_id TEXT PRIMARY KEY, coordinates_id TEXT NOT NULL,
                canonical_json TEXT NOT NULL, first_observed_at TEXT NOT NULL)"""
            )
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS sec_fact_events (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL, coordinates_id TEXT NOT NULL, content_id TEXT,
                alternatives_json TEXT NOT NULL DEFAULT '[]',
                kind TEXT NOT NULL, observed_at TEXT NOT NULL, response_digest TEXT NOT NULL,
                evidence_json TEXT NOT NULL, previous_digest TEXT NOT NULL, digest TEXT NOT NULL)"""
            )
            event_columns = {
                str(row[1]) for row in self._conn.execute("PRAGMA table_info(sec_fact_events)").fetchall()
            }
            if "alternatives_json" not in event_columns:
                self._conn.execute(
                    "ALTER TABLE sec_fact_events ADD COLUMN alternatives_json TEXT NOT NULL DEFAULT '[]'",
                )
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS sec_fact_heads (
                scope TEXT NOT NULL, coordinates_id TEXT NOT NULL,
                content_id TEXT, PRIMARY KEY(scope, coordinates_id))"""
            )
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS sec_fact_refresh_heads (
                scope TEXT NOT NULL, coordinates_id TEXT NOT NULL,
                state_digest TEXT NOT NULL, alternative_count INTEGER NOT NULL,
                PRIMARY KEY(scope, coordinates_id))"""
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sec_fact_proof "
                "ON sec_fact_events(scope, content_id, evidence_json)"
            )
            self._conn.execute(
                "INSERT INTO sec_fact_meta VALUES (1, ?) ON CONFLICT(singleton) DO NOTHING", (generation,),
            )
            actual = self._conn.execute("SELECT generation FROM sec_fact_meta WHERE singleton=1").fetchone()[0]
            if actual != generation:
                raise HistoryDiverged(Checkpoint(generation, 0, self._origin), None)

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        if self._conn.in_transaction:
            raise ActiveTransaction()
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            yield

    def checkpoint(self) -> Checkpoint:
        row = self._conn.execute(
            "SELECT sequence, digest FROM sec_fact_events ORDER BY sequence DESC LIMIT 1",
        ).fetchone()
        return Checkpoint(self._generation, int(row[0]), str(row[1])) if row else Checkpoint(
            self._generation, 0, self._origin,
        )

    def verify_checkpoint(self, expected: Checkpoint) -> None:
        if expected.generation != self._generation:
            raise HistoryDiverged(expected, None)
        actual = Checkpoint(self._generation, 0, self._origin)
        if expected.sequence != 0:
            row = self._conn.execute(
                "SELECT digest FROM sec_fact_events WHERE sequence=?", (expected.sequence,),
            ).fetchone()
            if row is None:
                raise HistoryDiverged(expected, None)
            actual = Checkpoint(self._generation, expected.sequence, str(row[0]))
        if actual != expected:
            raise HistoryDiverged(expected, actual)

    def read_fact(self, content_id: ContentId) -> StoredFact:
        row = self._conn.execute(
            "SELECT content_id, coordinates_id, canonical_json, first_observed_at "
            "FROM sec_fact_contents WHERE content_id=?", (content_id,),
        ).fetchone()
        if row is None:
            raise MissingFact(content_id)
        return StoredFact(
            ContentId(str(row[0])), CoordinatesId(str(row[1])), str(row[2]), datetime.fromisoformat(row[3]),
        )

    def observe(self, fact: StructuredFact, observation: Observation) -> HistoryEvent | None:
        with self._transaction():
            previous = self._current_state_digest(observation.scope, fact.coordinates.identity)
            event = self._observe(fact, observation)
            state = self._state_digest([fact.content_id])
            if event is None and previous != state:
                event = self._append(
                    _Transition(fact.coordinates.identity, fact.content_id, ChangeKind.PRESENT, observation),
                )
            self._set_refresh_state(observation.scope, fact.coordinates.identity, [fact.content_id])
            return event

    def _observe(
        self, fact: StructuredFact, observation: Observation,
        alternatives: tuple[ContentId, ...] = (),
    ) -> HistoryEvent | None:
        head = self._conn.execute(
            "SELECT content_id FROM sec_fact_heads WHERE scope=? AND coordinates_id=?",
            (observation.scope, fact.coordinates.identity),
        ).fetchone()
        if head is not None and head[0] == fact.content_id:
            return self._record_evidence(
                _Transition(fact.coordinates.identity, fact.content_id, ChangeKind.EVIDENCE, observation),
            )
        self._conn.execute(
            "INSERT INTO sec_fact_contents VALUES (?, ?, ?, ?) ON CONFLICT(content_id) DO NOTHING",
            (fact.content_id, fact.coordinates.identity, fact.canonical_json, utc_text(observation.observed_at)),
        )
        return self._append(
            _Transition(
                fact.coordinates.identity, fact.content_id, ChangeKind.PRESENT, observation, alternatives,
            ),
        )

    def record_evidence(self, content_id: ContentId, observation: Observation) -> HistoryEvent | None:
        """Record newly obtained proof without asserting that content is present."""
        with self._transaction():
            fact = self.read_fact(content_id)
            return self._record_evidence(
                _Transition(fact.coordinates_id, content_id, ChangeKind.EVIDENCE, observation),
            )

    def _record_evidence(self, transition: _Transition) -> HistoryEvent | None:
        observation = transition.observation
        if observation.evidence.reference is None:
            return None
        known = self._conn.execute(
            "SELECT 1 FROM sec_fact_events WHERE scope=? AND content_id=? AND evidence_json=? LIMIT 1",
            (observation.scope, transition.content_id, observation.evidence.canonical_json),
        ).fetchone()
        return None if known is not None else self._append(transition)

    def observe_absence(self, coordinates: FactCoordinates, observation: Observation) -> HistoryEvent | None:
        if not observation.complete:
            return None
        with self._transaction():
            event = self._observe_absence(coordinates.identity, observation)
            self._set_refresh_state(observation.scope, coordinates.identity, [])
            return event

    def _observe_absence(
        self, coordinates_id: CoordinatesId, observation: Observation,
    ) -> HistoryEvent | None:
        head = self._conn.execute(
            "SELECT content_id FROM sec_fact_heads WHERE scope=? AND coordinates_id=?",
            (observation.scope, coordinates_id),
        ).fetchone()
        if head is None or head[0] is None:
            return None
        return self._append(_Transition(coordinates_id, None, ChangeKind.ABSENT, observation))

    def observe_refresh(
        self, facts: Iterable[StructuredFact], observation: Observation,
    ) -> tuple[HistoryEvent, ...]:
        """Atomically reconcile supplied facts with one source-scope response."""
        if not observation.complete:
            return ()
        groups: dict[CoordinatesId, dict[ContentId, StructuredFact]] = {}
        for fact in facts:
            groups.setdefault(fact.coordinates.identity, {})[fact.content_id] = fact
        events: list[HistoryEvent] = []
        with self._transaction():
            for coordinates_id in sorted(groups):
                alternatives = groups[coordinates_id]
                content_ids = sorted(alternatives)
                state = self._state_digest(content_ids)
                previous = self._current_state_digest(observation.scope, coordinates_id)
                group_events: list[HistoryEvent] = []
                if previous == state:
                    for content_id in content_ids:
                        event = self._record_evidence(
                            _Transition(coordinates_id, content_id, ChangeKind.EVIDENCE, observation),
                        )
                        if event is not None:
                            group_events.append(event)
                else:
                    for content_id in content_ids:
                        event = self._observe(
                            alternatives[content_id], observation, tuple(content_ids),
                        )
                        if event is not None:
                            group_events.append(event)
                    if not group_events:
                        group_events.append(self._append(
                            _Transition(
                                coordinates_id, ContentId(content_ids[-1]), ChangeKind.PRESENT, observation,
                                tuple(content_ids),
                            ),
                        ))
                    self._set_refresh_state(observation.scope, coordinates_id, content_ids)
                events.extend(group_events)
            if observation.complete:
                rows = self._conn.execute(
                    "SELECT coordinates_id FROM sec_fact_heads WHERE scope=? ORDER BY coordinates_id",
                    (observation.scope,),
                ).fetchall()
                for row in rows:
                    coordinates_id = CoordinatesId(str(row[0]))
                    if coordinates_id not in groups:
                        event = self._observe_absence(coordinates_id, observation)
                        if event is not None:
                            events.append(event)
                        self._set_refresh_state(observation.scope, coordinates_id, [])
        return tuple(events)

    @staticmethod
    def _state_digest(content_ids: Iterable[ContentId]) -> str:
        serialized = json.dumps(sorted(content_ids), ensure_ascii=True, separators=(",", ":"))
        return hashlib.sha256(serialized.encode()).hexdigest()

    def _current_state_digest(self, scope: str, coordinates_id: CoordinatesId) -> str:
        row = self._conn.execute(
            "SELECT state_digest FROM sec_fact_refresh_heads WHERE scope=? AND coordinates_id=?",
            (scope, coordinates_id),
        ).fetchone()
        if row is not None:
            return str(row[0])
        head = self._conn.execute(
            "SELECT content_id FROM sec_fact_heads WHERE scope=? AND coordinates_id=?",
            (scope, coordinates_id),
        ).fetchone()
        content_ids = [] if head is None or head[0] is None else [ContentId(str(head[0]))]
        return self._state_digest(content_ids)

    def _set_refresh_state(
        self, scope: str, coordinates_id: CoordinatesId, content_ids: Iterable[ContentId],
    ) -> None:
        alternatives = tuple(content_ids)
        self._conn.execute(
            """INSERT INTO sec_fact_refresh_heads VALUES (?, ?, ?, ?)
            ON CONFLICT(scope, coordinates_id) DO UPDATE SET
            state_digest=excluded.state_digest, alternative_count=excluded.alternative_count""",
            (scope, coordinates_id, self._state_digest(alternatives), len(alternatives)),
        )

    def _append(self, transition: _Transition) -> HistoryEvent:
        observation = transition.observation
        previous = self.checkpoint()
        evidence_json = observation.evidence.canonical_json
        alternatives = transition.alternatives
        if not alternatives and transition.kind is ChangeKind.PRESENT and transition.content_id is not None:
            alternatives = (transition.content_id,)
        alternatives_json = json.dumps(alternatives, ensure_ascii=True, separators=(",", ":"))
        values = (
            observation.scope, transition.coordinates_id, transition.content_id, alternatives_json,
            transition.kind.value, utc_text(observation.observed_at), observation.response_digest,
            evidence_json, previous.digest,
        )
        cursor = self._conn.execute(
            "INSERT INTO sec_fact_events "
            "(scope, coordinates_id, content_id, alternatives_json, kind, observed_at, "
            "response_digest, evidence_json, previous_digest, digest) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '')", values,
        )
        sequence = cursor.lastrowid
        assert sequence is not None
        digest = hashlib.sha256(json.dumps(
            [self._generation, sequence, *values], ensure_ascii=True, separators=(",", ":"),
        ).encode()).hexdigest()
        self._conn.execute("UPDATE sec_fact_events SET digest=? WHERE sequence=?", (digest, sequence))
        match transition.kind:
            case ChangeKind.PRESENT | ChangeKind.ABSENT:
                self._conn.execute(
                    """INSERT INTO sec_fact_heads VALUES (?, ?, ?)
                    ON CONFLICT(scope, coordinates_id) DO UPDATE SET content_id=excluded.content_id""",
                    (observation.scope, transition.coordinates_id, transition.content_id),
                )
            case ChangeKind.EVIDENCE:
                pass
            case unreachable:
                assert_never(unreachable)
        return HistoryEvent(
            sequence, observation.scope, transition.coordinates_id, transition.content_id, transition.kind,
            datetime.fromisoformat(utc_text(observation.observed_at)), observation.response_digest,
            observation.evidence, previous.digest, digest, alternatives,
        )

    def changes_after(self, checkpoint: Checkpoint, *, limit: int = MAX_PAGE_SIZE) -> tuple[HistoryEvent, ...]:
        if not 1 <= limit <= MAX_PAGE_SIZE:
            raise InvalidPageSize(limit)
        self.verify_checkpoint(checkpoint)
        rows = self._conn.execute(
            """SELECT sequence, scope, coordinates_id, content_id, alternatives_json, kind, observed_at,
            response_digest, evidence_json, previous_digest, digest
            FROM sec_fact_events WHERE sequence > ? ORDER BY sequence LIMIT ?""",
            (checkpoint.sequence, limit),
        ).fetchall()
        return tuple(
            HistoryEvent(
                int(row[0]), str(row[1]), CoordinatesId(str(row[2])),
                None if row[3] is None else ContentId(str(row[3])),
                ChangeKind(row[5]), datetime.fromisoformat(row[6]), str(row[7]),
                PublicationEvidence.from_json(row[8]), str(row[9]), str(row[10]),
                tuple(ContentId(str(content_id)) for content_id in json.loads(row[4]))
                or (
                    (ContentId(str(row[3])),)
                    if row[3] is not None and ChangeKind(row[5]) is ChangeKind.PRESENT
                    else ()
                ),
            )
            for row in rows
        )
