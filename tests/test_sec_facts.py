"""Canonical fact identity must preserve source distinctions and precision."""

import json
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from eqi.sec_facts import (
    FactCoordinates,
    InvalidFact,
    PublicationEvidence,
    StructuredFact,
)


def _fact() -> StructuredFact:
    return StructuredFact(
        coordinates=FactCoordinates(
            cik="0000123456",
            accession="0000123456-26-000001",
            namespace="us-gaap",
            concept="CommonStockSharesOutstanding",
            unit="shares",
            period_end=date(2026, 1, 1),
        ),
        value=Decimal("123456789012345678901234567890.123456789"),
    )


def test_decimal_json_preserves_every_source_digit() -> None:
    fact = _fact()

    decoded = json.loads(fact.canonical_json, parse_float=Decimal, parse_int=Decimal)

    assert decoded["value"] == Decimal("123456789012345678901234567890.123456789")


@pytest.mark.parametrize(
    "coordinates",
    [
        replace(_fact().coordinates, accession="0000123456-26-000002"),
        replace(_fact().coordinates, unit="USD"),
        replace(_fact().coordinates, dimensions_json='{"ClassAxis":"PreferredMember"}'),
        replace(_fact().coordinates, period_end=date(2025, 12, 31)),
    ],
    ids=["amendment", "unit", "context", "period"],
)
def test_distinct_source_coordinates_do_not_collapse(coordinates: FactCoordinates) -> None:
    original = _fact()

    different = replace(original, coordinates=coordinates)

    assert different.content_id != original.content_id
    assert different.coordinates.identity != original.coordinates.identity


def test_reordered_fields_and_equivalent_decimals_share_content_identity() -> None:
    original = replace(_fact(), value=Decimal("100.00"), attributes_json='{"fy":2025,"form":"10-K"}')

    equivalent = replace(original, value=Decimal("1E+2"), attributes_json='{"form":"10-K","fy":2025.0}')

    assert equivalent.content_id == original.content_id


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
def test_nonfinite_values_are_rejected(value: str) -> None:
    with pytest.raises(InvalidFact):
        replace(_fact(), value=Decimal(value))


@pytest.mark.parametrize("reference", ["", " \t"], ids=["empty", "whitespace"])
@pytest.mark.parametrize("has_timestamp", [False, True], ids=["undated", "dated"])
def test_empty_publication_reference_is_rejected(reference: str, has_timestamp: bool) -> None:
    available_at = datetime(2026, 1, 1, tzinfo=timezone.utc) if has_timestamp else None

    with pytest.raises(InvalidFact) as error:
        PublicationEvidence(reference=reference, public_available_at=available_at)

    assert error.value.field_name == "publication evidence reference"
