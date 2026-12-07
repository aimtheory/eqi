from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Final, TypeAlias

from eqi.sec_fact_history import FactHistory, HistoryEvent
from eqi.sec_facts import (
    FactCoordinates,
    FactValue,
    JsonValue,
    Observation,
    StructuredFact,
    assert_never,
    canonical_json,
)

COMPANYFACTS_GENERATION: Final = "sec-companyfacts-v1"
MAX_CIK: Final = 9_999_999_999
RawJson: TypeAlias = (
    None | bool | str | int | float | Decimal | list["RawJson"] | dict[str, "RawJson"]
)


class InvalidCompanyFacts(ValueError):
    def __init__(self, path: str) -> None:
        self.path = path
        super().__init__(f"Invalid companyfacts field: {path}")


@dataclass(frozen=True, slots=True)
class IngestionReceipt:
    scope: str
    response_digest: str
    complete: bool
    fact_count: int
    events: tuple[HistoryEvent, ...]


def _mapping(value: RawJson, path: str) -> dict[str, RawJson]:
    match value:
        case dict():
            return value
        case None | bool() | str() | int() | float() | Decimal() | list():
            raise InvalidCompanyFacts(path)
        case unreachable:
            assert_never(unreachable)


def _sequence(value: RawJson, path: str) -> list[RawJson]:
    match value:
        case list():
            return value
        case None | bool() | str() | int() | float() | Decimal() | dict():
            raise InvalidCompanyFacts(path)
        case unreachable:
            assert_never(unreachable)


def _normalize(value: RawJson, path: str) -> JsonValue:
    match value:
        case None | bool() | str() | Decimal():
            return value
        case int() | float():
            return Decimal(str(value))
        case list():
            return [_normalize(item, f"{path}[{index}]") for index, item in enumerate(value)]
        case dict():
            return {key: _normalize(item, f"{path}.{key}") for key, item in value.items()}
        case unreachable:
            assert_never(unreachable)


def _optional_date(entry: dict[str, RawJson], key: str, path: str) -> date | None:
    value = entry.get(key)
    match value:
        case None:
            return None
        case str():
            try:
                return date.fromisoformat(value)
            except ValueError:
                raise InvalidCompanyFacts(f"{path}.{key}") from None
        case bool() | int() | float() | Decimal() | list() | dict():
            raise InvalidCompanyFacts(f"{path}.{key}")
        case unreachable:
            assert_never(unreachable)


def _accession(entry: dict[str, RawJson], path: str) -> str | None:
    value = entry.get("accn")
    match value:
        case None:
            return None
        case str() if value:
            return value
        case str() | bool() | int() | float() | Decimal() | list() | dict():
            raise InvalidCompanyFacts(f"{path}.accn")
        case unreachable:
            assert_never(unreachable)


def _normalize_cik(value: RawJson, path: str) -> str:
    match value:
        case str() if (
            value.strip().isascii()
            and value.strip().isdigit()
            and 0 < len(value.strip().lstrip("0")) <= 10
        ):
            return value.strip().lstrip("0")
        case int() if not isinstance(value, bool) and 0 < value <= MAX_CIK:
            return str(value)
        case Decimal() if (
            value.is_finite()
            and value == value.to_integral_value()
            and 0 < value <= MAX_CIK
        ):
            return str(int(value))
        case None | bool() | str() | int() | float() | Decimal() | list() | dict():
            raise InvalidCompanyFacts(path)
        case unreachable:
            assert_never(unreachable)


def _fact_value(entry: dict[str, RawJson], path: str) -> FactValue:
    if "val" not in entry:
        raise InvalidCompanyFacts(f"{path}.val")
    value = _normalize(entry["val"], f"{path}.val")
    match value:
        case None | bool() | str() | Decimal():
            return value
        case list() | dict():
            raise InvalidCompanyFacts(f"{path}.val")
        case unreachable:
            assert_never(unreachable)


def parse_companyfacts(cik: str, payload: RawJson) -> tuple[StructuredFact, ...]:
    canonical_cik = _normalize_cik(cik, "cik")
    root = _mapping(payload, "companyfacts")
    if "cik" not in root:
        raise InvalidCompanyFacts("companyfacts.cik")
    if _normalize_cik(root["cik"], "companyfacts.cik") != canonical_cik:
        raise InvalidCompanyFacts("companyfacts.cik")
    namespaces = _mapping(root.get("facts"), "companyfacts.facts")
    facts: list[StructuredFact] = []
    for namespace in sorted(namespaces):
        if not namespace:
            raise InvalidCompanyFacts("companyfacts.facts.namespace")
        raw_concepts = namespaces[namespace]
        concepts = _mapping(raw_concepts, f"companyfacts.facts.{namespace}")
        for concept in sorted(concepts):
            if not concept:
                raise InvalidCompanyFacts(f"companyfacts.facts.{namespace}.concept")
            raw_concept = concepts[concept]
            concept_path = f"companyfacts.facts.{namespace}.{concept}"
            units = _mapping(_mapping(raw_concept, concept_path).get("units"), f"{concept_path}.units")
            for unit in sorted(units):
                raw_entries = units[unit]
                entries = _sequence(raw_entries, f"{concept_path}.units.{unit}")
                for index, raw_entry in enumerate(entries):
                    path = f"{concept_path}.units.{unit}[{index}]"
                    entry = _mapping(raw_entry, path)
                    _optional_date(entry, "filed", path)
                    attributes = {
                        key: _normalize(value, f"{path}.{key}")
                        for key, value in entry.items()
                        if key not in {"start", "end", "val", "accn"}
                    }
                    facts.append(StructuredFact(
                        coordinates=FactCoordinates(
                            cik=canonical_cik.zfill(10),
                            accession=_accession(entry, path),
                            namespace=namespace,
                            concept=concept,
                            unit=unit,
                            period_start=_optional_date(entry, "start", path),
                            period_end=_optional_date(entry, "end", path),
                        ),
                        value=_fact_value(entry, path),
                        attributes_json=canonical_json(attributes),
                    ))
    return tuple(facts)


def ingest_companyfacts(
    *,
    history: FactHistory,
    cik: str,
    payload: RawJson,
    observed_at: datetime,
    complete: bool = True,
) -> IngestionReceipt:
    facts = parse_companyfacts(cik, payload)
    normalized = _normalize(payload, "companyfacts")
    response_digest = hashlib.sha256(canonical_json(normalized).encode()).hexdigest()
    scope = f"companyfacts:{_normalize_cik(cik, 'cik').zfill(10)}"
    observation = Observation(
        scope=scope,
        observed_at=observed_at,
        response_digest=response_digest,
        complete=complete,
    )
    events = history.observe_refresh(facts, observation)
    return IngestionReceipt(scope, response_digest, complete, len(facts), events)
