"""Immutable source facts and explicit observation/evidence values."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Final, NewType, NoReturn, TypeAlias

JsonValue: TypeAlias = bool | str | Decimal | None | list["JsonValue"] | dict[str, "JsonValue"]
FactValue: TypeAlias = Decimal | str | bool | None
UTC: Final = timezone.utc
ContentId = NewType("ContentId", str)
CoordinatesId = NewType("CoordinatesId", str)


class InvalidFact(ValueError):
    """A fact boundary rejected a field before it reached persistence."""

    def __init__(self, field_name: str) -> None:
        self.field_name = field_name
        super().__init__(f"Invalid fact field: {field_name}")


def assert_never(value: NoReturn) -> NoReturn:
    """Enforce exhaustive matching on the project's Python 3.10 baseline."""
    raise AssertionError(f"Unreachable JSON variant: {type(value).__name__}")


def _reject_constant(value: str) -> NoReturn:
    raise InvalidFact(value)


def _canonical(value: JsonValue) -> str:
    match value:
        case None:
            return "null"
        case bool():
            return "true" if value else "false"
        case str():
            return json.dumps(value, ensure_ascii=True)
        case Decimal():
            if not value.is_finite():
                raise InvalidFact("nonfinite number")
            if value.is_zero():
                return "0"
            rendered = format(value, "f")
            return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered
        case list():
            return "[" + ",".join(_canonical(item) for item in value) + "]"
        case dict():
            return "{" + ",".join(
                json.dumps(key, ensure_ascii=True) + ":" + _canonical(value[key])
                for key in sorted(value)
            ) + "}"
        case unreachable:
            assert_never(unreachable)


def canonical_json(value: JsonValue) -> str:
    """Serialize supported JSON values with deterministic decimal identity."""
    return _canonical(value)


def _object(text: str) -> dict[str, JsonValue]:
    value: JsonValue = json.loads(
        text, parse_int=Decimal, parse_float=Decimal, parse_constant=_reject_constant,
    )
    match value:
        case dict():
            return value
        case None | bool() | str() | Decimal() | list():
            raise InvalidFact("JSON object")
        case unreachable:
            assert_never(unreachable)


def utc_text(value: datetime) -> str:
    """Serialize an aware instant without confusing local and public time."""
    if value.utcoffset() is None:
        raise InvalidFact("timezone-aware instant")
    return value.astimezone(UTC).isoformat(timespec="microseconds")


@dataclass(frozen=True, slots=True)
class FactCoordinates:
    cik: str
    accession: str | None
    namespace: str
    concept: str
    unit: str | None
    period_start: date | None = None
    period_end: date | None = None
    dimensions_json: str = "{}"
    canonical_json: str = field(init=False, repr=False)
    identity: CoordinatesId = field(init=False)

    def __post_init__(self) -> None:
        if not self.cik or not self.namespace or not self.concept:
            raise InvalidFact("source coordinates")
        value: dict[str, JsonValue] = {
            "cik": self.cik,
            "accession": self.accession,
            "namespace": self.namespace,
            "concept": self.concept,
            "unit": self.unit,
            "period_start": self.period_start.isoformat() if self.period_start else None,
            "period_end": self.period_end.isoformat() if self.period_end else None,
            "dimensions": _object(self.dimensions_json),
        }
        canonical = _canonical(value)
        object.__setattr__(self, "canonical_json", canonical)
        object.__setattr__(self, "identity", CoordinatesId(hashlib.sha256(canonical.encode()).hexdigest()))


@dataclass(frozen=True, slots=True)
class StructuredFact:
    coordinates: FactCoordinates
    value: FactValue
    attributes_json: str = "{}"
    canonical_json: str = field(init=False, repr=False)
    content_id: ContentId = field(init=False)

    def __post_init__(self) -> None:
        canonical = _canonical({
            "coordinates": _object(self.coordinates.canonical_json),
            "value": self.value,
            "attributes": _object(self.attributes_json),
        })
        object.__setattr__(self, "canonical_json", canonical)
        object.__setattr__(self, "content_id", ContentId(hashlib.sha256(canonical.encode()).hexdigest()))


@dataclass(frozen=True, slots=True)
class PublicationEvidence:
    reference: str | None = None
    public_available_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.reference is not None and not self.reference.strip():
            raise InvalidFact("publication evidence reference")
        if self.public_available_at is not None:
            utc_text(self.public_available_at)
            if self.reference is None:
                raise InvalidFact("publication evidence reference")

    @property
    def canonical_json(self) -> str:
        return _canonical({
            "reference": self.reference,
            "public_available_at": (
                utc_text(self.public_available_at) if self.public_available_at is not None else None
            ),
        })

    @classmethod
    def from_json(cls, text: str) -> PublicationEvidence:
        value = _object(text)
        reference = value["reference"]
        available = value["public_available_at"]
        match reference:
            case str() | None:
                pass
            case bool() | Decimal() | list() | dict():
                raise InvalidFact("publication evidence reference")
            case unreachable:
                assert_never(unreachable)
        match available:
            case None:
                instant = None
            case str():
                instant = datetime.fromisoformat(available)
            case bool() | Decimal() | list() | dict():
                raise InvalidFact("publication evidence instant")
            case unreachable:
                assert_never(unreachable)
        return cls(reference=reference, public_available_at=instant)


@dataclass(frozen=True, slots=True)
class Observation:
    scope: str
    observed_at: datetime
    response_digest: str
    complete: bool
    evidence: PublicationEvidence = PublicationEvidence()

    def __post_init__(self) -> None:
        if not self.scope or not self.response_digest:
            raise InvalidFact("observation source")
        utc_text(self.observed_at)


class ChangeKind(str, Enum):
    PRESENT = "present"
    ABSENT = "absent"
    EVIDENCE = "evidence"
