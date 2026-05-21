from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Sequence

from eqi.financing_terms_hydration import FinancingTermsExtractor


ExtractionLabel = Literal["offering_terms", "registration_capacity", "warrant_underlying"]


_TRIGGERS: dict[ExtractionLabel, tuple[str, ...]] = {
    "offering_terms": (
        "aggregate offering price",
        "gross proceeds",
        "issue price",
        "offering proceeds",
        "offer and sale",
        "offered by selling shareholders",
        "offering consists",
        "principal amount",
        "public offering price",
        "total public offering price",
    ),
    "registration_capacity": (
        "calculation of filing fee",
        "calculation of registration fee",
        "maximum aggregate offering",
        "registered for resale",
        "registered hereunder",
        "registration statement",
        "shelf registration",
        "total primary offering",
    ),
    "warrant_underlying": (
        "exercisable for up to",
        "issuable upon exercise",
        "underlying warrants",
        "warrants to purchase",
    ),
}


@dataclass(frozen=True)
class EvidenceSpan:
    label: ExtractionLabel
    start: int
    end: int
    quote: str
    trigger: str

    def validates_against(self, text: str) -> bool:
        return 0 <= self.start <= self.end <= len(text) and text[self.start : self.end] == self.quote


@dataclass(frozen=True)
class LightweightCandidate:
    label: ExtractionLabel
    span: EvidenceSpan
    fields: dict[str, float]
    confidence: float
    matched_snippets: tuple[str, ...]


@dataclass(frozen=True)
class LightweightExtractionResult:
    candidates: tuple[LightweightCandidate, ...]

    def accepted_fields(self) -> dict[str, float]:
        """Return non-conflicting extracted fields only.

        This mirrors the desired fail-closed model-assisted contract: a field is
        accepted only when all candidate windows that emit that field agree on
        the same value. Conflicting candidates are intentionally omitted.
        """

        values_by_field: dict[str, set[float]] = {}
        for candidate in self.candidates:
            for field_name, value in candidate.fields.items():
                values_by_field.setdefault(field_name, set()).add(value)
        return {
            field_name: next(iter(values))
            for field_name, values in values_by_field.items()
            if len(values) == 1
        }


@dataclass(frozen=True)
class ExtractionEvaluationCase:
    case_id: str
    text: str
    expected_fields: dict[str, float | None]


@dataclass(frozen=True)
class ExtractionEvaluationSummary:
    cases: int
    true_positive: int
    true_negative: int
    false_positive: int
    false_negative: int

    @property
    def precision(self) -> float:
        denominator = self.true_positive + self.false_positive
        return 1.0 if denominator == 0 else self.true_positive / denominator

    @property
    def recall(self) -> float:
        denominator = self.true_positive + self.false_negative
        return 1.0 if denominator == 0 else self.true_positive / denominator


class LightweightSpanExtractor:
    """Experimental span-first extraction shell for issue #108 research.

    The class intentionally does not add an ML dependency. It provides the
    auditable contract a small model would need to satisfy: find source spans,
    run extraction only inside those spans, keep exact quotes, and fail closed
    on conflicts.
    """

    def __init__(self, *, window_radius: int = 360, parser: FinancingTermsExtractor | None = None) -> None:
        if window_radius <= 0:
            raise ValueError("window_radius must be positive")
        self._window_radius = window_radius
        self._parser = parser or FinancingTermsExtractor()

    def extract(self, text: str) -> LightweightExtractionResult:
        candidates: list[LightweightCandidate] = []
        for label in _TRIGGERS:
            for span in self._find_spans(text, label):
                if not span.validates_against(text):
                    continue
                candidate = self._extract_from_span(span)
                if candidate is not None:
                    candidates.append(candidate)
        return LightweightExtractionResult(candidates=tuple(candidates))

    def _find_spans(self, text: str, label: ExtractionLabel) -> tuple[EvidenceSpan, ...]:
        lower_text = text.lower()
        spans: list[EvidenceSpan] = []
        used_ranges: list[tuple[int, int]] = []
        for trigger in _TRIGGERS[label]:
            start_at = 0
            trigger_lower = trigger.lower()
            while True:
                trigger_index = lower_text.find(trigger_lower, start_at)
                if trigger_index < 0:
                    break
                start = max(0, trigger_index - self._window_radius)
                end = min(len(text), trigger_index + len(trigger) + self._window_radius)
                if not _overlaps_any((start, end), used_ranges):
                    spans.append(
                        EvidenceSpan(
                            label=label,
                            start=start,
                            end=end,
                            quote=text[start:end],
                            trigger=trigger,
                        )
                    )
                    used_ranges.append((start, end))
                start_at = trigger_index + len(trigger_lower)
        return tuple(sorted(spans, key=lambda span: (span.start, span.end, span.trigger)))

    def _extract_from_span(self, span: EvidenceSpan) -> LightweightCandidate | None:
        if span.label == "offering_terms":
            parsed = self._parser.extract_offering_terms(span.quote)
            fields = {
                "offering.shares_offered": parsed.shares_offered,
                "offering.price_per_share": parsed.price_per_share,
                "offering.gross_proceeds": parsed.gross_proceeds,
            }
            confidence = parsed.confidence
            snippets = parsed.matched_snippets
        elif span.label == "registration_capacity":
            parsed = self._parser.extract_registration_capacity(span.quote)
            fields = {
                "registration.total_shares_registered": parsed.total_shares_registered,
                "registration.total_dollar_registered": parsed.total_dollar_registered,
                "registration.dollar_remaining": parsed.dollar_remaining,
            }
            confidence = parsed.confidence
            snippets = parsed.matched_snippets
        else:
            parsed = self._parser.extract_warrant_underlying(span.quote)
            fields = {"warrant.shares_underlying": parsed.shares_underlying}
            confidence = parsed.confidence
            snippets = parsed.matched_snippets

        emitted_fields = {name: value for name, value in fields.items() if value is not None}
        if confidence <= 0.0 or not emitted_fields:
            return None
        return LightweightCandidate(
            label=span.label,
            span=span,
            fields=emitted_fields,
            confidence=confidence,
            matched_snippets=tuple(snippets or ()),
        )


def evaluate_lightweight_extractor(
    cases: Sequence[ExtractionEvaluationCase],
    *,
    extractor: LightweightSpanExtractor | None = None,
) -> ExtractionEvaluationSummary:
    runner = extractor or LightweightSpanExtractor()
    true_positive = 0
    true_negative = 0
    false_positive = 0
    false_negative = 0

    for case in cases:
        accepted_fields = runner.extract(case.text).accepted_fields()
        for field_name, expected_value in case.expected_fields.items():
            actual_value = accepted_fields.get(field_name)
            if expected_value is None:
                if actual_value is None:
                    true_negative += 1
                else:
                    false_positive += 1
            elif actual_value == expected_value:
                true_positive += 1
            else:
                false_negative += 1

    return ExtractionEvaluationSummary(
        cases=len(cases),
        true_positive=true_positive,
        true_negative=true_negative,
        false_positive=false_positive,
        false_negative=false_negative,
    )


def _overlaps_any(candidate: tuple[int, int], ranges: Sequence[tuple[int, int]]) -> bool:
    start, end = candidate
    return any(start < existing_end and end > existing_start for existing_start, existing_end in ranges)
