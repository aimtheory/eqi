from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass, replace
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from eqi.ai_openai import DEEPINFRA_CHAT_URL, OpenAIConfig, OpenAIError, create_response
from eqi.config import load_settings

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


class _GrossProceeds(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, allow_inf_nan=False)

    gross_proceeds: float | None = Field(default=None, gt=0)


class _OfferingTerms(_GrossProceeds):
    offering_shares: int | None = Field(default=None, gt=0)
    offering_price: float | None = Field(default=None, gt=0)
    warrant_exercise_price: float | None = Field(default=None, gt=0)
    warrant_expiration: str | None = Field(default=None, min_length=1, pattern=r"\S")
    convertible_principal: float | None = Field(default=None, gt=0)
    convertible_conversion_price: float | None = Field(default=None, gt=0)


_EXTRACTION_PROMPT = (
    "You are extracting structured data from SEC filing excerpts. Look for offering terms. "
    "Output ONLY a JSON object with these optional fields if found: offering_shares (integer), "
    "offering_price (float), gross_proceeds (float), warrant_exercise_price (float), "
    "warrant_expiration (string), convertible_principal (float), convertible_conversion_price (float). "
    "Omit fields not found. Output only valid JSON."
)
_Terms = TypeVar("_Terms", bound=BaseModel)


class LLMExtractor:
    def __init__(self, *, text: str = "") -> None:
        self._text = text

    def extract(self, deterministic_result: ExtractionResult, *, confidence_threshold: float) -> ExtractionResult:
        fallback = replace(deterministic_result, extraction_method="llm_fallback")
        settings = load_settings()
        if not settings.llm_extraction_enabled or not settings.deepinfra_api_key or not self._text or settings.llm_max_text_chars <= 0:
            return fallback
        messages = [
            {"role": "system", "content": _EXTRACTION_PROMPT},
            {"role": "user", "content": f"Extract offering terms from this SEC filing excerpt (form_type: {fallback.form_type}):\n\n{self._text[:settings.llm_max_text_chars]}"},
        ]
        cfg = OpenAIConfig(api_key=settings.deepinfra_api_key, model=settings.llm_tier1_model,
            max_output_tokens=512, temperature=0, timeout_seconds=30, api_url=DEEPINFRA_CHAT_URL)
        try:
            terms = self._parse_terms(create_response(cfg=cfg, messages=messages), _OfferingTerms)
            if terms.gross_proceeds is not None:
                verified = self._parse_terms(create_response(cfg=replace(cfg, model=settings.llm_tier2_model), messages=messages), _GrossProceeds)
                if verified.gross_proceeds is None:
                    return fallback
                terms = terms.model_copy(update={"gross_proceeds": verified.gross_proceeds})
        except (OpenAIError, ValidationError):
            return fallback
        existing = {fact.field for fact in fallback.facts}
        facts = list(fallback.facts)
        for field, value in (
            ("offering_shares", terms.offering_shares),
            ("offering_price", terms.offering_price),
            ("gross_proceeds", terms.gross_proceeds),
            ("warrant_exercise_price", terms.warrant_exercise_price),
            ("warrant_expiration", terms.warrant_expiration),
            ("convertible_principal", terms.convertible_principal),
            ("convertible_conversion_price", terms.convertible_conversion_price),
        ):
            if value is not None and field not in existing:
                source = "llm_tier2" if field == "gross_proceeds" else "llm_tier1"
                facts.append(ExtractedFact(field=field, value=value, confidence=0.85, source=source, validation_passed=False))
        if len(facts) == len(fallback.facts):
            return fallback
        return ValidationLayer().validate(replace(fallback, facts=facts))

    @staticmethod
    def _parse_terms(text: str, model: type[_Terms]) -> _Terms:
        start, end = text.find("{"), text.rfind("}")
        return model.model_validate_json(text[start:end + 1] if start >= 0 and end >= start else text)


class _LLMExtractor(Protocol):
    def extract(self, deterministic_result: ExtractionResult, *, confidence_threshold: float) -> ExtractionResult: ...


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
        self._llm_extractor = llm_extractor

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
        llm_extractor = self._llm_extractor or LLMExtractor(text=text)
        return llm_extractor.extract(result, confidence_threshold=self._confidence_threshold)
