from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import json
import logging
import re
from typing import Any, Protocol


LOGGER = logging.getLogger(__name__)

_SHARES_RE = re.compile(r"(?i)(?:offer(?:ing)?|selling|issuing)(?:\s+of)?\s+(?:up\s+to\s+)?([\d,]+)\s+shares")
_PRICE_RE = re.compile(r"(?i)(?:price|offering\s+price|per\s+share)(?:\s+is|\s+at|\s+of)?\s*:?\s*\$?([\d.]+)")
_GROSS_RE = re.compile(r"(?i)(?:gross\s+proceeds|aggregate\s+offering\s+price)(?:\s+is|\s+at|\s+of)?\s*:?\s*\$?([\d,.]+)\s*(million|billion)?")
_WARRANT_EXERCISE_RE = re.compile(r"(?i)(?:exercise\s+price|warrant\s+price)(?:\s+is|\s+at|\s+of)?\s*:?\s*\$?([\d.]+)")
_WARRANT_EXPIRATION_RE = re.compile(r"(?i)(?:expiration\s+date|expires?)(?:\s+on|\s+at)?\s*:?\s*(\w+\s+\d{1,2},?\s+\d{4})")
_PRINCIPAL_RE = re.compile(r"(?i)(?:principal\s+amount|aggregate\s+principal)(?:\s+is|\s+at|\s+of)?\s*:?\s*\$?([\d,.]+)\s*(million|billion)?")
_CONVERSION_PRICE_RE = re.compile(r"(?i)(?:conversion\s+price|convertible\s+at)(?:\s+is|\s+at|\s+of)?\s*:?\s*\$?([\d.]+)")


@dataclass(frozen=True)
class ExtractedFact:
    field: str
    value: Any
    confidence: float
    source: str
    validation_passed: bool


@dataclass(frozen=True)
class ExtractionResult:
    accession: str
    form_type: str
    facts: list[ExtractedFact]
    overall_confidence: float
    extraction_method: str


def serialize_extraction_result(result: ExtractionResult) -> str:
    return json.dumps(asdict(result), ensure_ascii=False, sort_keys=True)


def _parse_numeric(value: str, unit: str | None = None) -> float:
    number = float((value or "").replace(",", ""))
    multiplier = 1.0
    if (unit or "").lower() == "million":
        multiplier = 1_000_000.0
    elif (unit or "").lower() == "billion":
        multiplier = 1_000_000_000.0
    return number * multiplier


def _coerce_whole_number(value: float) -> int | float:
    rounded = round(value)
    if abs(value - rounded) < 1e-9:
        return int(rounded)
    return value


def _compute_overall_confidence(facts: list[ExtractedFact]) -> float:
    if not facts:
        return 0.0
    average = sum(fact.confidence for fact in facts) / len(facts)
    coverage = min(0.95, 0.5 + 0.15 * len(facts))
    return round(min(average, coverage), 4)


class ValidationLayer:
    def validate(self, result: ExtractionResult) -> ExtractionResult:
        facts = list(result.facts)
        lookup = {fact.field: fact for fact in facts}
        checked_fields = {"offering_shares", "offering_price", "gross_proceeds"}

        validation_failed = False
        share_fact = lookup.get("offering_shares")
        price_fact = lookup.get("offering_price")
        gross_fact = lookup.get("gross_proceeds")
        if share_fact and price_fact and gross_fact:
            try:
                expected = float(share_fact.value) * float(price_fact.value)
                actual = float(gross_fact.value)
                if expected > 0:
                    validation_failed = abs(expected - actual) / expected > 0.2
            except (TypeError, ValueError):
                validation_failed = True

        if validation_failed:
            adjusted: list[ExtractedFact] = []
            for fact in facts:
                if fact.field in checked_fields:
                    adjusted.append(replace(fact, confidence=max(0.0, fact.confidence * 0.5), validation_passed=False))
                else:
                    adjusted.append(fact)
            facts = adjusted
        elif checked_fields & lookup.keys():
            facts = [replace(fact, validation_passed=True) for fact in facts]

        return replace(result, facts=facts, overall_confidence=_compute_overall_confidence(facts))


class DeterministicExtractor:
    def extract(self, *, accession: str, form_type: str, text: str) -> ExtractionResult:
        facts: list[ExtractedFact] = []
        s = text or ""

        for field, pattern, confidence, parser in [
            ("offering_shares", _SHARES_RE, 0.9, self._parse_shares),
            ("offering_price", _PRICE_RE, 0.9, self._parse_price),
            ("gross_proceeds", _GROSS_RE, 0.9, self._parse_gross),
            ("warrant_exercise_price", _WARRANT_EXERCISE_RE, 0.85, self._parse_price),
            ("warrant_expiration", _WARRANT_EXPIRATION_RE, 0.85, self._parse_text),
            ("convertible_principal", _PRINCIPAL_RE, 0.9, self._parse_principal),
            ("convertible_conversion_price", _CONVERSION_PRICE_RE, 0.9, self._parse_price),
        ]:
            match = pattern.search(s)
            if not match:
                continue
            value = parser(match)
            if value is None:
                continue
            facts.append(
                ExtractedFact(
                    field=field,
                    value=value,
                    confidence=confidence,
                    source="regex",
                    validation_passed=True,
                )
            )

        result = ExtractionResult(
            accession=accession,
            form_type=form_type,
            facts=facts,
            overall_confidence=_compute_overall_confidence(facts),
            extraction_method="deterministic",
        )
        return ValidationLayer().validate(result)

    def _parse_shares(self, match: re.Match[str]) -> int | float | None:
        try:
            return _coerce_whole_number(float((match.group(1) or "").replace(",", "")))
        except (TypeError, ValueError):
            return None

    def _parse_price(self, match: re.Match[str]) -> float | None:
        try:
            return float(match.group(1))
        except (TypeError, ValueError):
            return None

    def _parse_gross(self, match: re.Match[str]) -> float | None:
        try:
            return _parse_numeric(match.group(1), match.group(2))
        except (TypeError, ValueError):
            return None

    def _parse_principal(self, match: re.Match[str]) -> float | None:
        try:
            return _parse_numeric(match.group(1), match.group(2))
        except (TypeError, ValueError):
            return None

    def _parse_text(self, match: re.Match[str]) -> str | None:
        value = (match.group(1) or "").strip()
        return value or None


class LLMExtractor:
    def extract(self, deterministic_result: ExtractionResult, *, confidence_threshold: float, text: str) -> ExtractionResult:  # noqa: ARG002
        return replace(deterministic_result, extraction_method="llm_fallback")


class _LLMExtractor(Protocol):
    def extract(self, deterministic_result: ExtractionResult, *, confidence_threshold: float, text: str) -> ExtractionResult: ...


class ExtractionPipeline:
    def __init__(
        self,
        *,
        confidence_threshold: float = 0.7,
        deterministic_extractor: DeterministicExtractor | None = None,
        validation_layer: ValidationLayer | None = None,
        llm_extractor: _LLMExtractor | None = None,
    ) -> None:
        self._confidence_threshold = float(confidence_threshold)
        self._deterministic_extractor = deterministic_extractor or DeterministicExtractor()
        self._validation_layer = validation_layer or ValidationLayer()
        self._llm_extractor = llm_extractor or LLMExtractor()

    def extract(self, *, accession: str, form_type: str, text: str) -> ExtractionResult:
        result = self._deterministic_extractor.extract(accession=accession, form_type=form_type, text=text)
        result = self._validation_layer.validate(result)
        if result.overall_confidence >= self._confidence_threshold:
            return result

        LOGGER.debug(
            "Low-confidence deterministic extraction (accession=%s form_type=%s confidence=%.3f threshold=%.3f)",
            accession,
            form_type,
            result.overall_confidence,
            self._confidence_threshold,
        )
        return self._llm_extractor.extract(result, confidence_threshold=self._confidence_threshold, text=text)
