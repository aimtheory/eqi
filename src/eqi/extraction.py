from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
import json
import logging
import math
import re
import time
from typing import Any, Protocol

from eqi.ai_openai import OpenAIConfig, OpenAIError
from eqi.config import Settings, is_bearer_token_safe
from eqi.extraction_llm import (
    EXTRACTION_FIELDS,
    TIER1_MAX_OUTPUT_TOKENS,
    VERIFY_MAX_OUTPUT_TOKENS,
    VERIFY_WINDOW_CHARS,
    ChatTransport,
    chat_with_retry,
    parse_extraction_fields,
    parse_verified_gross_proceeds,
    tier1_messages,
    verify_messages,
)
from eqi.extraction_windows import PROCEEDS_ANCHORS, has_extraction_anchor, select_extraction_windows


LOGGER = logging.getLogger(__name__)

LLM_FORM_PREFIXES: tuple[str, ...] = ("S-1", "S-3", "424B", "8-K", "F-1", "F-3")
_CHECKED_FIELDS = ("offering_shares", "offering_price", "gross_proceeds")
_FIELD_ORDER = {name: index for index, name in enumerate(EXTRACTION_FIELDS)}
TIER1_CONFIDENCE = 0.7
VERIFIED_CONFIDENCE = 0.9
UNCONFIRMED_CONFIDENCE = 0.5
# Regex confidence never exceeds 0.95, so at this threshold the LLM extractor is always consulted.
_LLM_OWNED_GATE_THRESHOLD = 1.0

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


@dataclass(frozen=True)
class LLMExtractionConfig:
    """What the LLM tiers need beyond the OpenAI-compatible client config."""

    openai: OpenAIConfig
    verify_model: str = ""
    max_attempts: int = 3
    max_input_chars: int = 12_000

    def __post_init__(self) -> None:
        if not is_bearer_token_safe(self.openai.api_key):
            raise ValueError("api_key must be printable ASCII without spaces")
        if self.max_input_chars <= 0:
            raise ValueError("max_input_chars must be positive")
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        if not math.isfinite(self.openai.timeout_seconds) or self.openai.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be a finite number greater than 0")


def _is_llm_gross(fact: ExtractedFact) -> bool:
    return fact.field == "gross_proceeds" and fact.source == "llm"


def _cause_name(exc: OpenAIError) -> str | None:
    return type(exc.__cause__).__name__ if exc.__cause__ is not None else None


class LLMExtractor:
    """LLM fallback over the regex result.

    Unconfigured, this is the legacy no-op that only relabels the regex result. Configured,
    Tier 1 extracts the known fields from offering-type filings that mention an offering
    term, and Tier 2 verifies gross proceeds. It never raises: any failure leaves the
    regex facts in place, stamped ``llm_error``.
    """

    def __init__(
        self,
        config: LLMExtractionConfig | None = None,
        *,
        transport: ChatTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._config = config
        self._transport = transport
        self._sleep = sleep

    def extract(self, deterministic_result: ExtractionResult, *, confidence_threshold: float, text: str) -> ExtractionResult:  # noqa: ARG002
        if self._config is None:
            return replace(deterministic_result, extraction_method="llm_fallback")
        form_type = (deterministic_result.form_type or "").strip().upper()
        if not form_type.startswith(LLM_FORM_PREFIXES) or not has_extraction_anchor(text):
            return deterministic_result

        try:
            windows = select_extraction_windows(text, max_chars=self._config.max_input_chars)
            content = chat_with_retry(
                cfg=self._config.openai,
                messages=tier1_messages(form_type=form_type, windows=windows),
                max_attempts=self._config.max_attempts,
                transport=self._transport,
                sleep=self._sleep,
            )
            fields = parse_extraction_fields(content)
        except OpenAIError as exc:
            LOGGER.warning(
                "LLM extraction failed (accession=%s form_type=%s status=%s cause=%s)",
                deterministic_result.accession,
                form_type,
                exc.status_code,
                _cause_name(exc),
            )
            return replace(deterministic_result, extraction_method="llm_error")

        facts = _merged_facts(deterministic_result, fields)
        if self._config.verify_model and any(_is_llm_gross(fact) for fact in facts):
            facts, method = self._verify(deterministic_result.accession, facts, text)
        else:
            method = "llm"
        return _reconciled(deterministic_result, facts, method)

    def _verify(self, accession: str, facts: list[ExtractedFact], text: str) -> tuple[list[ExtractedFact], str]:
        """Ask Tier 2 for gross proceeds once; a failed check leaves Tier 1's value alone."""
        try:
            windows = select_extraction_windows(text, max_chars=VERIFY_WINDOW_CHARS, anchors=PROCEEDS_ANCHORS)
            content = chat_with_retry(
                cfg=replace(self._config.openai, model=self._config.verify_model, max_output_tokens=VERIFY_MAX_OUTPUT_TOKENS),
                messages=verify_messages(windows=windows),
                max_attempts=1,
                transport=self._transport,
                sleep=self._sleep,
            )
            verified = parse_verified_gross_proceeds(content)
        except OpenAIError as exc:
            LOGGER.warning("LLM gross-proceeds verification failed (accession=%s status=%s cause=%s)", accession, exc.status_code, _cause_name(exc))
            return facts, "llm"

        if verified is None:
            return [replace(fact, confidence=UNCONFIRMED_CONFIDENCE) if _is_llm_gross(fact) else fact for fact in facts], "llm"
        return [replace(fact, value=verified, confidence=VERIFIED_CONFIDENCE, source="llm_verified") if _is_llm_gross(fact) else fact for fact in facts], "llm_verified"


def _merged_facts(deterministic_result: ExtractionResult, fields: dict[str, float | str]) -> list[ExtractedFact]:
    """Replace regex facts with model values.

    A model abstention keeps the regex fact, with one exception: when the model returns none
    of shares, price and gross proceeds (a priced field whose value cannot be used counts as
    not returned), the regex facts for those three are dropped, because
    on a filing that states no price the regex reads a par value or a shelf capacity as one.
    """
    model_priced = any(name in fields for name in _CHECKED_FIELDS)
    llm_facts = [
        ExtractedFact(field=name, value=value, confidence=TIER1_CONFIDENCE, source="llm", validation_passed=True)
        for name, value in fields.items()
    ]
    kept = [
        fact
        for fact in deterministic_result.facts
        if fact.field not in fields and (model_priced or fact.field not in _CHECKED_FIELDS)
    ]
    return _in_field_order(kept + llm_facts)


def _reconciled(regex_result: ExtractionResult, facts: list[ExtractedFact], method: str) -> ExtractionResult:
    """Cross-check shares x price against gross proceeds.

    When the model breaks a shares/price/gross triple the regex found consistent,
    the regex triple is restored.
    """
    merged = ValidationLayer().validate(replace(regex_result, facts=facts, extraction_method=method))
    if _has_consistent_triple(regex_result) and not _has_consistent_triple(merged):
        restored = [fact for fact in merged.facts if fact.field not in _CHECKED_FIELDS]
        restored += [fact for fact in regex_result.facts if fact.field in _CHECKED_FIELDS]
        merged = ValidationLayer().validate(replace(merged, facts=_in_field_order(restored), extraction_method="llm"))
    return merged


def _has_consistent_triple(result: ExtractionResult) -> bool:
    checked = [fact for fact in result.facts if fact.field in _CHECKED_FIELDS]
    return len(checked) == len(_CHECKED_FIELDS) and all(fact.validation_passed for fact in checked)


def _in_field_order(facts: list[ExtractedFact]) -> list[ExtractedFact]:
    return sorted(facts, key=lambda fact: (_FIELD_ORDER.get(fact.field, len(_FIELD_ORDER)), fact.field))


def extraction_pipeline_for_settings(settings: Settings) -> ExtractionPipeline:
    """Build the extraction pipeline the settings select.

    Without the LLM this is the regex-only pipeline with its legacy no-op fallback.
    With the LLM the extractor owns gating by form type and offering terms, so the
    regex confidence short-circuit is bypassed: the regex can be confidently wrong.
    """
    if not settings.extraction_llm_enabled:
        return ExtractionPipeline(confidence_threshold=float(settings.extraction_confidence_threshold))
    llm = LLMExtractor(
        LLMExtractionConfig(
            openai=OpenAIConfig(
                api_key=settings.extraction_llm_api_key,
                model=settings.extraction_llm_model,
                max_output_tokens=TIER1_MAX_OUTPUT_TOKENS,
                temperature=0.0,
                timeout_seconds=settings.extraction_llm_timeout_seconds,
                base_url=settings.extraction_llm_base_url,
            ),
            verify_model=settings.extraction_llm_verify_model,
            max_attempts=settings.extraction_llm_max_attempts,
            max_input_chars=settings.extraction_llm_max_input_chars,
        )
    )
    return ExtractionPipeline(confidence_threshold=_LLM_OWNED_GATE_THRESHOLD, llm_extractor=llm)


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
