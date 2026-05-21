from __future__ import annotations

from dataclasses import dataclass
from html import unescape
import re
from time import perf_counter
from typing import Literal, Sequence

from eqi.financing_terms_hydration import FinancingTermsExtractor, _has_merger_proxy_capacity_context


ExtractionLabel = Literal["offering_terms", "registration_capacity", "warrant_underlying"]
ExtractionBenchmarkVariant = Literal["full_text", "span_window", "table_section"]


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
class ReconstructedTableCell:
    start: int
    end: int
    quote: str
    text: str

    def validates_against(self, source: str) -> bool:
        return 0 <= self.start <= self.end <= len(source) and source[self.start : self.end] == self.quote


@dataclass(frozen=True)
class ReconstructedTable:
    start: int
    end: int
    quote: str
    rows: tuple[tuple[ReconstructedTableCell, ...], ...]

    def validates_against(self, source: str) -> bool:
        return 0 <= self.start <= self.end <= len(source) and source[self.start : self.end] == self.quote

    def flattened_text(self) -> str:
        return "\n".join(" | ".join(cell.text for cell in row if cell.text) for row in self.rows)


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


@dataclass(frozen=True)
class ExtractionBenchmarkSummary:
    variant: ExtractionBenchmarkVariant
    cases: int
    true_positive: int
    true_negative: int
    false_positive: int
    false_negative: int
    abstention: int
    provenance_validated: int
    validator_pass: int
    p95_runtime_ms: float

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
        suppress_registration_capacity = _has_merger_proxy_capacity_context(text[:30_000])
        for label in _TRIGGERS:
            for span in self._find_spans(text, label):
                if label == "registration_capacity" and suppress_registration_capacity:
                    continue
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
        if span.label == "registration_capacity" and _looks_like_registration_table(span.quote):
            emitted_fields = _safe_registration_table_fields(emitted_fields, snippets or ())
        if confidence <= 0.0 or not emitted_fields:
            return None
        return LightweightCandidate(
            label=span.label,
            span=span,
            fields=emitted_fields,
            confidence=confidence,
            matched_snippets=tuple(snippets or ()),
        )


class TableSectionSpanExtractor(LightweightSpanExtractor):
    """Span extractor variant that also evaluates reconstructed filing tables.

    The reconstructed table text is only an extraction aid. Every candidate still
    carries the original table source span so provenance can be validated against
    the unmodified filing text.
    """

    def extract(self, text: str) -> LightweightExtractionResult:
        candidates = list(super().extract(text).candidates)
        for table in reconstruct_tables(text):
            if not table.validates_against(text):
                continue
            table_text = table.flattened_text()
            surrounding_text = _document_context_text(text, table)
            for label in ("offering_terms", "registration_capacity"):
                candidate = self._extract_from_table(table, table_text, label, surrounding_text)
                if candidate is not None:
                    candidates.append(candidate)
        return LightweightExtractionResult(candidates=tuple(candidates))

    def _extract_from_table(
        self,
        table: ReconstructedTable,
        table_text: str,
        label: ExtractionLabel,
        surrounding_text: str,
    ) -> LightweightCandidate | None:
        span = EvidenceSpan(
            label=label,
            start=table.start,
            end=table.end,
            quote=table.quote,
            trigger="reconstructed-table",
        )
        if label == "offering_terms":
            parsed = self._parser.extract_offering_terms(table_text)
            fields = {
                "offering.shares_offered": parsed.shares_offered,
                "offering.price_per_share": parsed.price_per_share,
                "offering.gross_proceeds": parsed.gross_proceeds,
            }
            confidence = parsed.confidence
            snippets = parsed.matched_snippets
        elif label == "registration_capacity":
            parsed = self._parser.extract_registration_capacity(
                f"{surrounding_text} Calculation of filing fee table {table_text}"
            )
            fields = {
                "registration.total_shares_registered": parsed.total_shares_registered,
                "registration.total_dollar_registered": parsed.total_dollar_registered,
                "registration.dollar_remaining": parsed.dollar_remaining,
            }
            confidence = parsed.confidence
            snippets = parsed.matched_snippets
        else:
            return None

        emitted_fields = {name: value for name, value in fields.items() if value is not None}
        if label == "registration_capacity":
            emitted_fields = _safe_registration_table_fields(emitted_fields, snippets or ())
        if confidence <= 0.0 or not emitted_fields:
            return None
        return LightweightCandidate(
            label=label,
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


def reconstruct_tables(text: str) -> tuple[ReconstructedTable, ...]:
    tables: list[ReconstructedTable] = []
    for table_match in re.finditer(r"(?is)<table\b[^>]*>.*?</table>", text):
        table_quote = table_match.group(0)
        rows: list[tuple[ReconstructedTableCell, ...]] = []
        for row_match in re.finditer(r"(?is)<tr\b[^>]*>.*?</tr>", table_quote):
            row_quote = row_match.group(0)
            cells: list[ReconstructedTableCell] = []
            for cell_match in re.finditer(r"(?is)<t[dh]\b[^>]*>.*?</t[dh]>", row_quote):
                relative_start = row_match.start() + cell_match.start()
                relative_end = row_match.start() + cell_match.end()
                absolute_start = table_match.start() + relative_start
                absolute_end = table_match.start() + relative_end
                cell_quote = text[absolute_start:absolute_end]
                cells.append(
                    ReconstructedTableCell(
                        start=absolute_start,
                        end=absolute_end,
                        quote=cell_quote,
                        text=_cell_text(cell_quote),
                    )
                )
            if cells:
                rows.append(tuple(cells))
        if rows:
            tables.append(
                ReconstructedTable(
                    start=table_match.start(),
                    end=table_match.end(),
                    quote=table_quote,
                    rows=tuple(rows),
                )
            )
    return tuple(tables)


def evaluate_extraction_benchmark(
    cases: Sequence[ExtractionEvaluationCase],
    *,
    variant: ExtractionBenchmarkVariant,
) -> ExtractionBenchmarkSummary:
    parser = FinancingTermsExtractor()
    extractor: LightweightSpanExtractor | TableSectionSpanExtractor
    extractor = TableSectionSpanExtractor() if variant == "table_section" else LightweightSpanExtractor()
    true_positive = 0
    true_negative = 0
    false_positive = 0
    false_negative = 0
    abstention = 0
    provenance_validated = 0
    validator_pass = 0
    runtimes_ms: list[float] = []

    for case in cases:
        started = perf_counter()
        if variant == "full_text":
            accepted_fields = _extract_full_text_fields(parser, case.text)
            candidate_spans: tuple[EvidenceSpan, ...] = ()
        else:
            result = extractor.extract(case.text)
            accepted_fields = result.accepted_fields()
            candidate_spans = tuple(candidate.span for candidate in result.candidates)
        runtimes_ms.append((perf_counter() - started) * 1000.0)

        if candidate_spans and all(span.validates_against(case.text) for span in candidate_spans):
            provenance_validated += 1

        for field_name, expected_value in case.expected_fields.items():
            actual_value = accepted_fields.get(field_name)
            if expected_value is None:
                if actual_value is None:
                    true_negative += 1
                else:
                    false_positive += 1
            elif actual_value == expected_value:
                true_positive += 1
                validator_pass += 1
            else:
                false_negative += 1
                if actual_value is None:
                    abstention += 1

    return ExtractionBenchmarkSummary(
        variant=variant,
        cases=len(cases),
        true_positive=true_positive,
        true_negative=true_negative,
        false_positive=false_positive,
        false_negative=false_negative,
        abstention=abstention,
        provenance_validated=provenance_validated,
        validator_pass=validator_pass,
        p95_runtime_ms=_percentile_95(runtimes_ms),
    )


def _overlaps_any(candidate: tuple[int, int], ranges: Sequence[tuple[int, int]]) -> bool:
    start, end = candidate
    return any(start < existing_end and end > existing_start for existing_start, existing_end in ranges)


def _cell_text(cell_html: str) -> str:
    without_tags = re.sub(r"(?is)<[^>]+>", " ", cell_html)
    return re.sub(r"\s+", " ", unescape(without_tags)).strip()


def _surrounding_text(text: str, table: ReconstructedTable, *, radius: int = 240) -> str:
    start = max(0, table.start - radius)
    end = min(len(text), table.end + radius)
    return _plain_html_text(text[start:end])


def _document_context_text(text: str, table: ReconstructedTable, *, preamble_chars: int = 30_000) -> str:
    preamble = _plain_html_text(text[: min(len(text), preamble_chars)])
    return f"{preamble} {_surrounding_text(text, table)}".strip()


def _plain_html_text(text: str) -> str:
    without_tags = re.sub(r"(?is)<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", unescape(without_tags)).strip()


def _extract_full_text_fields(parser: FinancingTermsExtractor, text: str) -> dict[str, float]:
    offering = parser.extract_offering_terms(text)
    registration = parser.extract_registration_capacity(text)
    fields = {
        "offering.shares_offered": offering.shares_offered,
        "offering.price_per_share": offering.price_per_share,
        "offering.gross_proceeds": offering.gross_proceeds,
        "registration.total_shares_registered": registration.total_shares_registered,
        "registration.total_dollar_registered": registration.total_dollar_registered,
        "registration.dollar_remaining": registration.dollar_remaining,
    }
    return {name: value for name, value in fields.items() if value is not None}


def _safe_registration_table_fields(fields: dict[str, float], snippets: Sequence[str]) -> dict[str, float]:
    """Return registration table fields that are safe enough for benchmark review.

    The table-section benchmark is not a production hydrator. These guardrails
    prevent it from overstating review candidates when generic text rules capture
    par values, proposed per-unit prices, or exclusion footnotes as registration
    capacity.
    """

    joined_snippets = " ".join(snippets).lower()
    if "excludes" in joined_snippets:
        return {
            name: value
            for name, value in fields.items()
            if name != "registration.total_shares_registered"
        }

    dollar_registered = fields.get("registration.total_dollar_registered")
    if dollar_registered is not None and dollar_registered < 1_000.0:
        return {
            name: value
            for name, value in fields.items()
            if name != "registration.total_dollar_registered"
        }
    return fields


def _looks_like_registration_table(text: str) -> bool:
    lower_text = text.lower()
    return (
        "calculation of filing fee" in lower_text
        or "calculation of registration fee" in lower_text
        or "maximum aggregate offering price" in lower_text
        or "maximum aggregate offering amount" in lower_text
        or "common stock offered by us" in lower_text
    )


def _percentile_95(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    sorted_values = sorted(values)
    index = min(len(sorted_values) - 1, int(len(sorted_values) * 0.95))
    return sorted_values[index]
