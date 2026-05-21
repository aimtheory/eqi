from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import logging
import re
import time
from typing import Any, Protocol

from eqi.cache import CacheStore
from eqi.dilution_schema import DilutionSchema


LOGGER = logging.getLogger(__name__)

# Parser version identifiers for provenance tracking
_FINANCING_TERMS_PARSER_VERSION = "financing_terms_hydrator_v1"
_WARRANT_UNDERLYING_PARSER_VERSION = "warrant_underlying_hydrator_v1"

# Regex patterns for offerings and registrations
_SHARES_OFFERED_RE = re.compile(
    r"(?:offering\s+(?:of|consists\s+of)|offering|shares?\s+offered)\s+(?:are\s+)?(?:up\s+to\s+)?([\d,]+)\s+(?:common\s+)?shares",
    re.IGNORECASE
)
_OFFER_AND_SALE_SHARES_RE = re.compile(
    r"offer\s+and\s+sale(?:\s+from\s+time\s+to\s+time)?\s+of\s+(?:up\s+to\s+)?([\d,]+)\s+shares?\s+of\s+(?:class\s+[a-z]\s+)?common\s+stock",
    re.IGNORECASE,
)
_COMMON_STOCK_OFFERED_BY_SELLING_SHAREHOLDERS_RE = re.compile(
    r"([\d,]+)\s+shares?\s+of\s+common\s+stock\s+offered\s+by\s+selling\s+shareholders",
    re.IGNORECASE,
)
_AGGREGATE_OFFERING_PRICE_RE = re.compile(
    r"aggregate\s+offering\s+price\s+(?:is|of|at)?\s*:?\s*\$?([\d,]+(?:\.\d+)?)\s*(million|billion)?",
    re.IGNORECASE
)
_TOTAL_PUBLIC_OFFERING_PRICE_RE = re.compile(
    r"total\s+public\s+offering\s+prices?(?:\s*\([^)]*\))?\s+(?:(?:\d{1,3}(?:\.\d+)?\s*%\s*)+)?\$\s*([\d,]+(?:\.\d+)?)\s*(million|billion)?",
    re.IGNORECASE,
)
_PROCEEDS_TO_ISSUER_BEFORE_EXPENSES_RE = re.compile(
    r"proceeds(?:\s*,\s*before\s+expenses\s*,)?\s+to\s+(?:us|the\s+company|[A-Z][A-Za-z0-9&.,'\-\s]{0,80})(?:\s*\([^)]*before\s+expenses[^)]*\))?(?:\s*\(\d+\))?\s+(?:(?:\d{1,3}(?:\.\d+)?\s*%\s*)+)?\$\s*([\d,]+(?:\.\d+)?)\s*(million|billion)?",
    re.IGNORECASE,
)
_UP_TO_OFFERING_PRICE_WITH_CONTEXT_RE = re.compile(
    r"up\s+to\s+\$([\d,]+(?:\.\d+)?)\s*(million|billion)?\s+(?:in\s+)?(?:securities|offering|aggregate\s+offering\s+price)",
    re.IGNORECASE
)
_PRICE_PER_SHARE_RE = re.compile(
    r"(?:offering\s+price\s+(?:is|of|at)?\s*\$(\d+(?:\.\d{1,4})?)\s+per\s+share|price\s+per\s+share\s+of\s+\$(\d+(?:\.\d{1,4})?)|offered\s+at\s+\$(\d+(?:\.\d{1,4})?)\s+per\s+share)",
    re.IGNORECASE
)
_GENERIC_PER_SHARE_PRICE_RE = re.compile(r"\$(\d+(?:\.\d{1,4})?)\s+per\s+share", re.IGNORECASE)
_TOTAL_SHARES_REGISTERED_RE = re.compile(
    r"(?:a\s+total\s+of\s+)?([\d,]+)\s+(?:common\s+)?shares\s+(?:are\s+)?registered",
    re.IGNORECASE
)
_MAXIMUM_AGGREGATE_OFFERING_RE = re.compile(
    r"maximum\s+aggregate\s+offering\s+price\s+(?:is|of|at)?\s*:?\s*\$?([\d,]+(?:\.\d+)?)\s*(million|billion)?",
    re.IGNORECASE
)
_AGGREGATE_PUBLIC_OFFERING_PRICE_UP_TO_RE = re.compile(
    r"aggregate\s+public\s+offering\s+price\s+of\s+up\s+to\s+\$([\d,]+(?:\.\d+)?)\s*(million|billion)?",
    re.IGNORECASE,
)
_AGGREGATE_OFFERING_VALUE_UP_TO_RE = re.compile(
    r"aggregate\s+offering\s+value\s+of\s+up\s+to\s+\$?([\d,]+(?:\.\d+)?)\s*(million|billion)?",
    re.IGNORECASE,
)
_AGGREGATE_RIGHTS_OFFERING_VALUE_UP_TO_RE = re.compile(
    r"aggregate\s+rights\s+offering\s+value\s+of\s+up\s+to\s+\$?([\d,]+(?:\.\d+)?)\s*(million|billion)?",
    re.IGNORECASE,
)
_GROSS_PROCEEDS_APPROXIMATELY_RE = re.compile(
    r"(?:expect\s+to\s+receive\s+|receive\s+)?gross\s+proceeds\s+(?:of|equal\s+to|of\s+approximately|approximately)?\s*\$?([\d,]+(?:\.\d+)?)\s*(million|billion)?\s+(?:before\s+expenses|in\s+connection\s+with\s+the\s+offering|from\s+the\s+offering|from\s+this\s+offering)",
    re.IGNORECASE,
)
_PRINCIPAL_AMOUNT_ISSUE_PRICE_RE = re.compile(
    r"principal\s+amount\s*:\s*(?:USD|US\$|\$)?\s*([\d,]+(?:\.\d+)?)\s*(million|billion)?[^.\n]{0,180}?issue\s+price\s*:\s*([\d,]+(?:\.\d+)?)\s*%",
    re.IGNORECASE,
)
_PUBLIC_OFFERING_PRICE_NOTE_TOTAL_RE = re.compile(
    r"\b(?:[A-Za-z0-9.%-]+\s+){0,8}notes?\s+total\s+\$\s*([\d,]+(?:\.\d+)?)\s+\$\s*[\d,]+(?:\.\d+)?\s+\$\s*[\d,]+(?:\.\d+)?",
    re.IGNORECASE,
)
_FEE_TABLE_TOTAL_AGGREGATE_OFFERING_PRICE_RE = re.compile(
    r"calculation\s+of\s+(?:registration|filing)\s+fee(?:\s+tables?)?[\s\S]{0,900}?maximum\s+aggregate\s+offering\s+price[\s\S]{0,1600}?\btotal\b\s+\$\s*[\d,]+(?:\.\d+)?\s+[—-]\s+\$\s*([\d,]+(?:\.\d+)?)\s+\$\s*[\d,]+(?:\.\d+)?",
    re.IGNORECASE,
)
_TOTAL_PRIMARY_OFFERING_RE = re.compile(
    r"total\s+primary\s+offering\s+\$?\s*([\d,]+(?:\.\d+)?)\s*(million|billion)?",
    re.IGNORECASE,
)
_FEE_TABLE_MAX_AGGREGATE_OFFERING_PRICE_RE = re.compile(
    r"calculation\s+of\s+(?:registration|filing)\s+fee(?:\s+tables?)?[^$]{0,500}?maximum\s+aggregate\s+offering\s+(?:price|amount)[^$]{0,250}?\$\s*([\d,]+(?:\.\d+)?)\s*(million|billion)?",
    re.IGNORECASE,
)
_FEE_TABLE_TOTAL_CAPACITY_RE = re.compile(
    r"calculation\s+of\s+(?:registration|filing)\s+fee(?:\s+tables?)?[^$]{0,900}?\btotal\b[^$]{0,120}?\$\s*([\d,]+(?:\.\d+)?)\s*(million|billion)?\s+\$\s*[\d,]+(?:\.\d+)?",
    re.IGNORECASE,
)
_SHELF_TOTAL_VALUE_UP_TO_RE = re.compile(
    r"shelf\s+registration\s+(?:statement\s+)?process[^.]{0,350}?with\s+a\s+total\s+value\s+of\s+up\s+to\s+\$\s*([\d,]+(?:\.\d+)?)\s*(million|billion)?",
    re.IGNORECASE,
)
_DOLLAR_REMAINS_AVAILABLE_RE = re.compile(
    r"\$([\d,]+(?:\.\d+)?)\s+remains\s+available",
    re.IGNORECASE,
)
_RESALE_SHELF_SHARES_RE = re.compile(
    r"([\d,]+)\s+(?:common\s+)?shares\s+(?:issuable\s+upon\s+exercise|for\s+resale)",
    re.IGNORECASE
)
_RESALE_BASIS_AGGREGATE_SHARES_RE = re.compile(
    r"resale\s+basis\s+an\s+aggregate\s+of\s+(?:up\s+to\s+)?([\d,]+(?:\.\d+)?)\s+shares?\s+of\s+(?:common\s+stock|common\s+shares)",
    re.IGNORECASE,
)
_REGISTRATION_STATEMENT_SHARES_RE = re.compile(
    r"(?:up\s+to\s+)?([\d,]+(?:\.\d+)?)\s+shares?\s+of\s+(?:the\s+registrant[’']s\s+)?(?:common\s+stock|common\s+shares)[^.\n]{0,180}?(?:registered\s+hereunder|registered\s+hereby|pursuant\s+to\s+this\s+registration\s+statement|may\s+be\s+sold\s+pursuant\s+to\s+this\s+registration\s+statement)",
    re.IGNORECASE,
)
_COVER_COMMON_STOCK_SHARES_RE = re.compile(
    r"(?:prospectus\s+supplement[^.\n]{0,240}?|registration\s+no\.[^.\n]{0,240}?)([\d,]+)\s+shares?\s+(?:of\s+)?common\s+stock",
    re.IGNORECASE,
)
_WARRANTS_TO_PURCHASE_RE = re.compile(
    r"warrants?\s+to\s+purchase\s+(?:up\s+to\s+)?([\d,]+)\s+(?:common\s+)?shares?",
    re.IGNORECASE,
)
_TITLECASE_WARRANTS_TO_PURCHASE_UP_TO_COMMON_SHARES_RE = re.compile(
    r"Warrants\s+to\s+Purchase\s+(?:up\s+to\s+)?([\d,]+)\s+(?:Common\s+Shares|Shares\s+of\s+Common\s+Stock)",
)
_ISSUED_WARRANTS_TO_PURCHASE_AGGREGATE_COMMON_STOCK_RE = re.compile(
    r"issued[^.\n]{0,120}warrants?\s+to\s+purchase\s+an\s+aggregate\s+of\s+([\d,]+)\s+shares?\s+of\s+common\s+stock",
    re.IGNORECASE,
)
_WARRANTS_OFFERED_BY_US_TO_PURCHASE_RE = re.compile(
    r"warrants\s+offered\s+by\s+us[^.\n]*warrants?\s+to\s+purchase\s+(?:up\s+to\s+)?([\d,]+)\s+(?:common\s+)?shares?",
    re.IGNORECASE,
)
_WARRANTS_EXERCISABLE_FOR_UP_TO_RE = re.compile(
    r"warrants?[^.\n]*exercisable\s+for\s+up\s+to\s+([\d,]+)\s+shares?\s+of\s+(?:our\s+)?common\s+stock",
    re.IGNORECASE,
)
_WARRANTS_TO_PURCHASE_AGGREGATE_RE = re.compile(
    r"warrants?[^.\n]*to\s+purchase\s+an\s+aggregate\s+of\s+([\d,]+)\s+shares?\s+of\s+(?:our\s+)?common\s+stock",
    re.IGNORECASE,
)
_SHARES_ISSUABLE_UPON_EXERCISE_RE = re.compile(
    r"([\d,]+)\s+(?:common\s+)?shares?\s+issuable\s+upon\s+exercise\s+of\s+warrants?",
    re.IGNORECASE,
)
_SHARES_OF_COMMON_STOCK_ISSUABLE_UPON_EXERCISE_RE = re.compile(
    r"([\d,]+)\s+shares?\s+of\s+(?:our\s+)?common\s+stock\s+issuable\s+upon\s+(?:the\s+)?exercise\s+of\s+warrants?(?:\s+outstanding)?",
    re.IGNORECASE,
)
_SHARES_ISSUABLE_UPON_IMMEDIATE_EXERCISE_RE = re.compile(
    r"([\d,]+)\s+shares?\s+issuable\s+upon\s+the\s+immediate\s+exercise\s+of\s+existing\s+warrants?",
    re.IGNORECASE,
)
_SHARES_UNDERLYING_WARRANTS_RE = re.compile(
    r"([\d,]+)\s+shares?\s+of\s+(?:our\s+)?common\s+stock\s+underlying\s+(?:the\s+)?(?:common\s+)?warrants?",
    re.IGNORECASE,
)
_INVISIBLE_TEXT_CHARS_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
_MONEY_VALUE_RE = re.compile(r"\$\s*([\d,]+(?:\.\d+)?)\s*(million|billion)?", re.IGNORECASE)
_AGGREGATE_FEE_TABLE_LABEL_RE = re.compile(
    r"\b(?:proposed\s+)?maximum\s+aggregate\s+offering\s+(?:price|amount)\b",
    re.IGNORECASE,
)
_PER_UNIT_FEE_TABLE_LABEL_RE = re.compile(
    r"\bproposed\s+maximum\s+offering\s+price\s+per\s+(?:unit|share|security)\b",
    re.IGNORECASE,
)
_FEE_TABLE_TITLE_RE = re.compile(
    r"\bcalculation\s+of\s+(?:registration|filing)\s+fee(?:\s+tables?)?\b",
    re.IGNORECASE,
)
_MERGER_PROXY_CONTEXT_RE = re.compile(
    r"\b(?:schedule\s+14a|proxy\s+statement|merger|transaction\s+valuation|"
    r"aggregate\s+value\s+of\s+transaction|merger\s+consideration|"
    r"exchange\s+ratio|assumed\s+(?:awards|equity\s+awards))\b",
    re.IGNORECASE,
)


def _normalize_extraction_text(text: str) -> str:
    return _INVISIBLE_TEXT_CHARS_RE.sub(" ", text)


def _has_merger_proxy_capacity_context(text: str) -> bool:
    return _MERGER_PROXY_CONTEXT_RE.search(text) is not None


def _has_per_unit_fee_table_header(text: str) -> bool:
    return (
        _FEE_TABLE_TITLE_RE.search(text) is not None
        and _PER_UNIT_FEE_TABLE_LABEL_RE.search(text) is not None
        and _AGGREGATE_FEE_TABLE_LABEL_RE.search(text) is not None
    )


def _is_skip_fee_table_row(row_text: str) -> bool:
    lower_row = row_text.lower()
    return any(
        token in lower_row
        for token in (
            "fees previously paid",
            "fee offset",
            "no separate fee",
            "included as part of",
            "included in the units",
        )
    )


def _money_values(text: str) -> list[float]:
    values: list[float] = []
    for match in _MONEY_VALUE_RE.finditer(text):
        try:
            values.append(FinancingTermsExtractor._parse_number_with_multiplier(match.group(1), match.group(2)))
        except (ValueError, TypeError):
            continue
    return values


def _pipe_cells(row_text: str) -> list[str]:
    cells = [cell.strip() for cell in row_text.split("|")]
    while cells and not cells[0]:
        cells.pop(0)
    while cells and not cells[-1]:
        cells.pop()
    return cells


def _extract_pipe_fee_table_aggregate_capacity(text: str) -> tuple[float, str] | None:
    lines = [line.strip() for line in text.splitlines() if "|" in line]
    for header_index, line in enumerate(lines):
        header_cells = _pipe_cells(line)
        aggregate_index = next(
            (
                index
                for index, cell in enumerate(header_cells)
                if _AGGREGATE_FEE_TABLE_LABEL_RE.search(cell)
            ),
            None,
        )
        if aggregate_index is None:
            continue

        row_values: list[tuple[float, str, bool]] = []
        for row in lines[header_index + 1 :]:
            if _is_skip_fee_table_row(row):
                continue
            cells = _pipe_cells(row)
            if aggregate_index >= len(cells):
                continue
            values = _money_values(cells[aggregate_index])
            if not values:
                continue
            value = values[0]
            if value < 1_000.0:
                continue
            row_values.append((value, row[:160], cells[0].lower() == "total"))

        total_rows = [entry for entry in row_values if entry[2]]
        if total_rows:
            return total_rows[-1][0], total_rows[-1][1]
        if len(row_values) == 1:
            return row_values[0][0], row_values[0][1]
        if row_values:
            return sum(value for value, _, _ in row_values), "; ".join(snippet for _, snippet, _ in row_values)[:160]
    return None


def _extract_flat_fee_table_aggregate_capacity(text: str) -> tuple[float, str] | None:
    if _AGGREGATE_FEE_TABLE_LABEL_RE.search(text) is None:
        return None
    if not (_FEE_TABLE_TITLE_RE.search(text) or _PER_UNIT_FEE_TABLE_LABEL_RE.search(text)):
        return None

    total_match = _FEE_TABLE_TOTAL_AGGREGATE_OFFERING_PRICE_RE.search(text)
    if total_match:
        try:
            return (
                FinancingTermsExtractor._parse_number_with_multiplier(total_match.group(1), None),
                total_match.group(0)[:160],
            )
        except (ValueError, TypeError):
            return None

    label_match = _AGGREGATE_FEE_TABLE_LABEL_RE.search(text)
    if label_match is None:
        return None
    tail = text[label_match.end() : label_match.end() + 1200]
    if _is_skip_fee_table_row(tail):
        return None
    values = [value for value in _money_values(tail) if value >= 1_000.0]
    if not values:
        return None
    value = max(values)
    snippet_start = max(0, label_match.start() - 80)
    snippet_end = min(len(text), label_match.end() + 240)
    return value, text[snippet_start:snippet_end]


def _extract_fee_table_aggregate_capacity(text: str) -> tuple[float, str] | None:
    if _has_merger_proxy_capacity_context(text):
        return None
    pipe_result = _extract_pipe_fee_table_aggregate_capacity(text)
    if pipe_result is not None:
        return pipe_result
    return _extract_flat_fee_table_aggregate_capacity(text)


class TextProvider(Protocol):
    """Protocol for fetching filing text by accession."""
    def fetch_text(self, accession: str) -> str | None: ...


@dataclass(frozen=True)
class ParsedOfferingTerms:
    """Extracted offering terms from filing text."""
    shares_offered: float | None = None
    price_per_share: float | None = None
    gross_proceeds: float | None = None
    confidence: float = 0.0
    matched_snippets: list[str] | None = None


@dataclass(frozen=True)
class ParsedRegistrationCapacity:
    """Extracted registration capacity from filing text."""
    total_shares_registered: float | None = None
    total_dollar_registered: float | None = None
    dollar_remaining: float | None = None
    confidence: float = 0.0
    matched_snippets: list[str] | None = None


@dataclass(frozen=True)
class ParsedWarrantUnderlying:
    """Extracted warrant-underlying shares from filing text."""
    shares_underlying: float | None = None
    confidence: float = 0.0
    matched_snippets: list[str] | None = None


@dataclass(frozen=True)
class FinancingTermsProvenance:
    """Provenance metadata for financing terms extraction."""
    parser_version: str
    source_accession: str
    source_form: str | None
    source_filed_date: str | None
    source_type: str
    matched_snippets: list[str]
    extracted_fields: dict[str, Any]
    confidence: float


class FinancingTermsExtractor:
    """Deterministic extractor for financing terms from filing text."""
    
    def extract_offering_terms(self, text: str) -> ParsedOfferingTerms:
        """Extract offering shares, price per share, and gross proceeds."""
        if not text:
            return ParsedOfferingTerms()
        text = _normalize_extraction_text(text)
        
        snippets: list[str] = []
        shares_offered = None
        price_per_share = None
        gross_proceeds = None
        
        # Try to extract shares offered
        shares_match = _SHARES_OFFERED_RE.search(text)
        if not shares_match:
            shares_match = _OFFER_AND_SALE_SHARES_RE.search(text)
        if not shares_match:
            shares_match = _COMMON_STOCK_OFFERED_BY_SELLING_SHAREHOLDERS_RE.search(text)
        if shares_match:
            try:
                shares_offered = self._parse_number(shares_match.group(1))
                snippets.append(shares_match.group(0)[:100])
            except (ValueError, TypeError):
                pass
        
        # Try to extract price per share
        price_match = _PRICE_PER_SHARE_RE.search(text)
        if not price_match:
            generic_price_match = _GENERIC_PER_SHARE_PRICE_RE.search(text)
            if generic_price_match and self._is_offering_price_context(text, generic_price_match.start(), generic_price_match.end()):
                price_match = generic_price_match
        if price_match and self._is_offering_price_context(text, price_match.start(), price_match.end()):
            try:
                # Handle multiple groups (different pattern variations)
                price_str = next((group for group in price_match.groups() if group), None)
                if price_str:
                    price_per_share = float(price_str)
                    snippets.append(price_match.group(0)[:100])
            except (ValueError, TypeError):
                pass
        
        # Try to extract gross proceeds (aggregate offering price)
        # First try explicit aggregate offering price, then context-aware "up to" with securities/shares context
        gross_match = _AGGREGATE_OFFERING_PRICE_RE.search(text)
        if not gross_match:
            # Only use "up to $X" if it has explicit securities/shares context (not bare share count)
            gross_match = _UP_TO_OFFERING_PRICE_WITH_CONTEXT_RE.search(text)
        if not gross_match:
            for gross_pattern in (
                _TOTAL_PUBLIC_OFFERING_PRICE_RE,
                _PROCEEDS_TO_ISSUER_BEFORE_EXPENSES_RE,
                _AGGREGATE_OFFERING_VALUE_UP_TO_RE,
                _AGGREGATE_RIGHTS_OFFERING_VALUE_UP_TO_RE,
                _GROSS_PROCEEDS_APPROXIMATELY_RE,
                _FEE_TABLE_TOTAL_AGGREGATE_OFFERING_PRICE_RE,
            ):
                gross_match = gross_pattern.search(text)
                if gross_match:
                    break

        if gross_match:
            try:
                gross_proceeds = self._parse_number_with_multiplier(
                    gross_match.group(1),
                    gross_match.group(2) if gross_match.lastindex and gross_match.lastindex >= 2 else None,
                )
                snippets.append(gross_match.group(0)[:100])
            except (ValueError, TypeError):
                pass

        if gross_proceeds is None:
            principal_match = _PRINCIPAL_AMOUNT_ISSUE_PRICE_RE.search(text)
            if principal_match:
                try:
                    principal_amount = self._parse_number_with_multiplier(
                        principal_match.group(1),
                        principal_match.group(2),
                    )
                    issue_price_pct = float(principal_match.group(3))
                    gross_proceeds = principal_amount * issue_price_pct / 100.0
                    snippets.append(principal_match.group(0)[:160])
                except (ValueError, TypeError):
                    pass

        if gross_proceeds is None:
            note_total_matches = list(_PUBLIC_OFFERING_PRICE_NOTE_TOTAL_RE.finditer(text))
            lower_text = text.lower()
            if note_total_matches and "public offering price" in lower_text and "offering proceeds" in lower_text:
                try:
                    gross_proceeds = sum(self._parse_number(match.group(1)) for match in note_total_matches)
                    snippets.extend(match.group(0)[:160] for match in note_total_matches[:3])
                except (ValueError, TypeError):
                    gross_proceeds = None
        
        # Compute confidence based on completeness
        confidence = 0.0
        fields_found = sum(1 for v in [shares_offered, price_per_share, gross_proceeds] if v is not None)
        if fields_found > 0:
            confidence = 0.5 + (0.15 * fields_found)
        
        return ParsedOfferingTerms(
            shares_offered=shares_offered,
            price_per_share=price_per_share,
            gross_proceeds=gross_proceeds,
            confidence=confidence,
            matched_snippets=snippets if snippets else None
        )
    
    def extract_registration_capacity(self, text: str) -> ParsedRegistrationCapacity:
        """Extract total shares registered or registration capacity."""
        if not text:
            return ParsedRegistrationCapacity()
        text = _normalize_extraction_text(text)
        
        snippets: list[str] = []
        total_shares_registered = None
        total_dollar_registered = None
        dollar_remaining = None
        blocks_fee_table_capacity = _has_merger_proxy_capacity_context(text)
        
        # Try maximum aggregate offering price first (shelf capacity)
        max_match = None if blocks_fee_table_capacity else _MAXIMUM_AGGREGATE_OFFERING_RE.search(text)
        if max_match:
            try:
                total_dollar_registered = self._parse_number_with_multiplier(
                    max_match.group(1),
                    max_match.group(2) if max_match.lastindex and max_match.lastindex >= 2 else None,
                )
                snippets.append(max_match.group(0)[:100])
            except (ValueError, TypeError):
                pass

        if total_dollar_registered is None:
            aggregate_public_match = _AGGREGATE_PUBLIC_OFFERING_PRICE_UP_TO_RE.search(text)
            if aggregate_public_match:
                try:
                    total_dollar_registered = self._parse_number_with_multiplier(
                        aggregate_public_match.group(1),
                        aggregate_public_match.group(2) if aggregate_public_match.lastindex and aggregate_public_match.lastindex >= 2 else None,
                    )
                    snippets.append(aggregate_public_match.group(0)[:100])
                except (ValueError, TypeError):
                    pass

        if total_dollar_registered is None:
            fee_table_match = _extract_fee_table_aggregate_capacity(text)
            if fee_table_match:
                total_dollar_registered = fee_table_match[0]
                snippets.append(fee_table_match[1][:160])

        if total_dollar_registered is None and not blocks_fee_table_capacity:
            skip_legacy_fee_table_patterns = _has_per_unit_fee_table_header(text)
            for dollar_pattern in (
                *((
                    _FEE_TABLE_MAX_AGGREGATE_OFFERING_PRICE_RE,
                    _FEE_TABLE_TOTAL_CAPACITY_RE,
                ) if not skip_legacy_fee_table_patterns else ()),
                _SHELF_TOTAL_VALUE_UP_TO_RE,
                _AGGREGATE_OFFERING_VALUE_UP_TO_RE,
                _TOTAL_PRIMARY_OFFERING_RE,
            ):
                dollar_match = dollar_pattern.search(text)
                if not dollar_match:
                    continue
                try:
                    total_dollar_registered = self._parse_number_with_multiplier(
                        dollar_match.group(1),
                        dollar_match.group(2) if dollar_match.lastindex and dollar_match.lastindex >= 2 else None,
                    )
                    snippets.append(dollar_match.group(0)[:100])
                    break
                except (ValueError, TypeError):
                    pass

        remaining_dollar_match = _DOLLAR_REMAINS_AVAILABLE_RE.search(text)
        if remaining_dollar_match:
            try:
                dollar_remaining = self._parse_number(remaining_dollar_match.group(1))
                snippets.append(remaining_dollar_match.group(0)[:100])
            except (ValueError, TypeError):
                pass
        
        # Try total shares registered
        shares_match = _TOTAL_SHARES_REGISTERED_RE.search(text)
        if shares_match:
            try:
                total_shares_registered = self._parse_number(shares_match.group(1))
                snippets.append(shares_match.group(0)[:100])
            except (ValueError, TypeError):
                pass
        
        # Try resale shelf shares
        if not shares_match:
            resale_match = _RESALE_SHELF_SHARES_RE.search(text)
            if resale_match:
                try:
                    total_shares_registered = self._parse_number(resale_match.group(1))
                    snippets.append(resale_match.group(0)[:100])
                except (ValueError, TypeError):
                    pass

        if total_shares_registered is None:
            for shares_pattern in (
                _RESALE_BASIS_AGGREGATE_SHARES_RE,
                _REGISTRATION_STATEMENT_SHARES_RE,
                _COVER_COMMON_STOCK_SHARES_RE,
            ):
                contextual_shares_match = shares_pattern.search(text)
                if not contextual_shares_match:
                    continue
                try:
                    total_shares_registered = self._parse_number(contextual_shares_match.group(1))
                    snippets.append(contextual_shares_match.group(0)[:100])
                    break
                except (ValueError, TypeError):
                    pass
        
        fields_found = sum(
            1
            for v in (total_shares_registered, total_dollar_registered, dollar_remaining)
            if v is not None
        )
        confidence = 0.5 + (0.15 * fields_found) if fields_found else 0.0
        
        return ParsedRegistrationCapacity(
            total_shares_registered=total_shares_registered,
            total_dollar_registered=total_dollar_registered,
            dollar_remaining=dollar_remaining,
            confidence=confidence,
            matched_snippets=snippets if snippets else None
        )

    def extract_warrant_underlying(self, text: str) -> ParsedWarrantUnderlying:
        """Extract warrant-underlying shares using deterministic priority buckets."""
        if not text:
            return ParsedWarrantUnderlying()
        text = _normalize_extraction_text(text)

        buckets: tuple[tuple[re.Pattern[str], ...], ...] = (
            # 1) Strong title/cover phrases
            (
                _TITLECASE_WARRANTS_TO_PURCHASE_UP_TO_COMMON_SHARES_RE,
                _ISSUED_WARRANTS_TO_PURCHASE_AGGREGATE_COMMON_STOCK_RE,
                _WARRANTS_OFFERED_BY_US_TO_PURCHASE_RE,
            ),
            # 2) Explicit aggregate/exercisable phrases
            (
                _WARRANTS_TO_PURCHASE_AGGREGATE_RE,
                _WARRANTS_EXERCISABLE_FOR_UP_TO_RE,
                _WARRANTS_TO_PURCHASE_RE,
            ),
            # 3) Shares issuable upon exercise phrases
            (
                _SHARES_ISSUABLE_UPON_EXERCISE_RE,
                _SHARES_OF_COMMON_STOCK_ISSUABLE_UPON_EXERCISE_RE,
                _SHARES_ISSUABLE_UPON_IMMEDIATE_EXERCISE_RE,
                _SHARES_UNDERLYING_WARRANTS_RE,
            ),
        )

        for index, patterns in enumerate(buckets):
            values, snippets = self._collect_warrant_values(text, patterns)
            if not values:
                continue
            unique_values = {v for v in values}
            if len(unique_values) != 1:
                return ParsedWarrantUnderlying()
            confidence = 0.95 if index == 0 else 0.9 if index == 1 else 0.85
            return ParsedWarrantUnderlying(
                shares_underlying=values[0],
                confidence=confidence,
                matched_snippets=snippets,
            )

        return ParsedWarrantUnderlying()

    def _collect_warrant_values(
        self,
        text: str,
        patterns: tuple[re.Pattern[str], ...],
    ) -> tuple[list[float], list[str]]:
        values: list[float] = []
        snippets: list[str] = []
        for pattern in patterns:
            for match in pattern.finditer(text):
                try:
                    value = self._parse_number(match.group(1))
                except (ValueError, TypeError):
                    continue
                values.append(value)
                snippets.append(match.group(0)[:160])
        return values, snippets
    
    @staticmethod
    def _parse_number(value: str) -> float:
        """Parse a number, handling comma separators."""
        if not value:
            raise ValueError("empty value")
        cleaned = (value or "").replace(",", "")
        return float(cleaned)
    
    @staticmethod
    def _parse_number_with_multiplier(value: str, unit: str | None) -> float:
        """Parse a number with optional million/billion multiplier."""
        num = FinancingTermsExtractor._parse_number(value)
        if not unit:
            return num
        unit_lower = (unit or "").lower().strip()
        if unit_lower == "million":
            return num * 1_000_000.0
        elif unit_lower == "billion":
            return num * 1_000_000_000.0
        return num

    @staticmethod
    def _is_offering_price_context(text: str, start: int, end: int) -> bool:
        window_start = max(0, start - 120)
        window_end = min(len(text), end + 120)
        context = text[window_start:window_end].lower()
        has_offering_context = any(
            token in context for token in ("offering", "securities", "at-the-market", "atm program")
        )
        has_warrant_context = any(token in context for token in ("warrant", "exercise price", "warrants to purchase"))
        return has_offering_context and not has_warrant_context


class CacheBasedTextProvider:
    """Text provider that reads from cache."""
    
    def __init__(self, cache: CacheStore, settings_cache_dir: str) -> None:
        self._cache = cache
        self._cache_dir = settings_cache_dir
    
    def fetch_text(self, accession: str) -> str | None:
        """Fetch cached filing text by accession."""
        doc = self._cache.get_filing_document(accession)
        if not doc:
            return None
        
        text_path = doc.get("text_path")
        if not text_path:
            return None
        
        try:
            from pathlib import Path
            p = Path(text_path)
            if p.exists():
                return p.read_text(encoding="utf-8", errors="replace")
        except Exception as e:
            LOGGER.warning(f"Failed to read filing text from {text_path}: {e}")
        
        return None


@dataclass(frozen=True)
class FinancingTermsHydrationResult:
    """Result of a financing terms hydration run."""
    cik: str
    accession: str
    form_type: str | None
    filed_date: str | None
    offering_terms_updated: bool
    registration_capacity_updated: bool
    warrant_underlying_updated: bool
    offering_terms: ParsedOfferingTerms | None
    registration_capacity: ParsedRegistrationCapacity | None
    warrant_underlying: ParsedWarrantUnderlying | None
    provenance_json: str | None
    error: str | None


def run_financing_terms_hydration(
    *,
    schema: DilutionSchema,
    text_provider: TextProvider,
    cache: CacheStore | None = None,
    ciks: list[str] | None = None,
    accessions: list[str] | None = None,
    max_ciks: int | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Run bounded financing terms hydration for offerings, registrations, and warrants.
    
    Args:
        schema: DilutionSchema instance for reading/writing
        text_provider: Text provider for fetching filing text
        cache: Optional CacheStore for looking up filing details
        ciks: Explicit list of CIKs to process (mutually exclusive with accessions)
        accessions: Explicit list of accessions to process (mutually exclusive with ciks)
        max_ciks: Maximum number of CIKs to process (required if ciks/accessions not specified)
        dry_run: If True, don't write to database
    
    Returns:
        Report dict with selected accessions, results, and statistics
    """
    
    # Enforce bounded selection
    max_value = max_ciks if isinstance(max_ciks, int) and max_ciks > 0 else None
    explicit_ciks = _unique_normalized_strings(ciks or [])
    explicit_accessions = _unique_normalized_strings(accessions or [])
    
    if not explicit_ciks and not explicit_accessions and max_value is None:
        raise ValueError("run_financing_terms_hydration requires ciks, accessions, or positive max_ciks")
    
    if explicit_ciks and explicit_accessions:
        raise ValueError("run_financing_terms_hydration accepts ciks or accessions, not both")
    
    # Select target accessions
    target_accessions: list[tuple[str, str, str | None, str | None]] = []  # (accession, cik, form_type, filed_date)
    selected_ciks_set: set[str] = set()
    
    if explicit_accessions:
        # Load details from cache for each accession
        if cache is None:
            raise ValueError("cache is required when selecting by accession")
        for accession in explicit_accessions:
            event = cache.get_filing_event_by_accession(accession)
            if event:
                cik = event.get("cik", "")
                form_type = event.get("form_type")
                filed_date = event.get("filed_date")
                target_accessions.append((accession, cik, form_type, filed_date))
                selected_ciks_set.add(cik)
    elif explicit_ciks:
        # Find recent offerings/registrations for each CIK
        for cik in explicit_ciks:
            offerings = schema.list_offerings(cik)
            registrations = schema.list_registrations(cik)
            warrants = schema.list_warrants(cik)
            seen = set()
            
            # Collect unique accessions from both tables
            for row in offerings + registrations + warrants:
                accession = row.get("accession", "")
                if accession and accession not in seen:
                    seen.add(accession)
                    form_type = row.get("form_type")
                    filed_date = row.get("filed_date")
                    target_accessions.append((accession, cik, form_type, filed_date))
            selected_ciks_set.add(cik)
    else:
        # max_ciks-only path: select top max_value distinct CIKs from existing offerings/registrations
        if max_value is None:
            raise ValueError("run_financing_terms_hydration requires ciks, accessions, or positive max_ciks")
        
        # Collect all CIKs from offerings/registrations/warrants, ordered by creation time (recent first)
        all_ciks_with_accessions: dict[str, list[tuple[str, str | None, str | None]]] = {}
        
        # Query all offerings
        offerings = schema._conn.execute(
            "SELECT DISTINCT cik FROM offerings ORDER BY created_at DESC"
        ).fetchall()
        
        # Query all registrations
        registrations = schema._conn.execute(
            "SELECT DISTINCT cik FROM registrations ORDER BY created_at DESC"
        ).fetchall()
        warrants = schema._conn.execute(
            "SELECT DISTINCT cik FROM warrants ORDER BY created_at DESC"
        ).fetchall()
        
        # Combine and deduplicate CIKs
        seen_ciks = set()
        ordered_ciks = []
        for row in offerings + registrations + warrants:
            cik = row[0] if row else None
            if cik and cik not in seen_ciks:
                seen_ciks.add(cik)
                ordered_ciks.append(cik)
        
        # Take top max_value CIKs
        selected_ciks = ordered_ciks[:max_value]
        
        # For each selected CIK, collect all accessions from offerings and registrations
        for cik in selected_ciks:
            selected_ciks_set.add(cik)
            offerings = schema.list_offerings(cik)
            registrations = schema.list_registrations(cik)
            warrants = schema.list_warrants(cik)
            seen = set()
            
            # Collect unique accessions from both tables
            for row in offerings + registrations + warrants:
                accession = row.get("accession", "")
                if accession and accession not in seen:
                    seen.add(accession)
                    form_type = row.get("form_type")
                    filed_date = row.get("filed_date")
                    target_accessions.append((accession, cik, form_type, filed_date))
    
    # For max_ciks bound, check distinct CIK count (explicit or inferred from accessions)
    if max_value is not None and len(selected_ciks_set) > max_value:
        raise ValueError(f"selected distinct CIK count ({len(selected_ciks_set)}) exceeds max_ciks bound ({max_value})")
    
    # Extract and hydrate
    extractor = FinancingTermsExtractor()
    results: list[FinancingTermsHydrationResult] = []
    before_score_count = _score_row_count(schema)
    
    for accession, cik, form_type, filed_date in target_accessions:
        result = _hydrate_accession(
            schema=schema,
            text_provider=text_provider,
            cache=cache,
            extractor=extractor,
            accession=accession,
            cik=cik,
            form_type=form_type,
            filed_date=filed_date,
            dry_run=dry_run,
        )
        results.append(result)
    
    after_score_count = _score_row_count(schema)
    
    return {
        "mode": "financing_terms_hydration",
        "dry_run": dry_run,
        "selection": {
            "explicit_ciks": bool(explicit_ciks),
            "explicit_accessions": bool(explicit_accessions),
            "max_ciks": max_value,
        },
        "selected_accessions": len(target_accessions),
        "results": [asdict(r) for r in results],
        "before_score_rows": before_score_count,
        "after_score_rows": after_score_count,
        "scores_unchanged": before_score_count == after_score_count,
    }


def _hydrate_accession(
    *,
    schema: DilutionSchema,
    text_provider: TextProvider,
    cache: CacheStore | None,
    extractor: FinancingTermsExtractor,
    accession: str,
    cik: str,
    form_type: str | None,
    filed_date: str | None,
    dry_run: bool,
) -> FinancingTermsHydrationResult:
    """Hydrate a single accession with financing terms."""
    
    try:
        # Fetch text
        text = text_provider.fetch_text(accession)
        if not text:
            return FinancingTermsHydrationResult(
                cik=cik,
                accession=accession,
                form_type=form_type,
                filed_date=filed_date,
                offering_terms_updated=False,
                registration_capacity_updated=False,
                warrant_underlying_updated=False,
                offering_terms=None,
                registration_capacity=None,
                warrant_underlying=None,
                provenance_json=None,
                error=f"No cached text available for {accession}",
            )
        
        # Extract terms
        offering_terms = extractor.extract_offering_terms(text)
        registration_capacity = extractor.extract_registration_capacity(text)
        warrant_underlying = extractor.extract_warrant_underlying(text)
        
        # Try to update offerings if we have terms
        offering_terms_updated = False
        offering_provenance_json = None
        if offering_terms.confidence > 0.0:
            offering_terms_updated, offering_provenance_json = _update_offerings(
                schema=schema,
                cik=cik,
                accession=accession,
                form_type=form_type,
                filed_date=filed_date,
                offering_terms=offering_terms,
                dry_run=dry_run,
            )
        
        # Try to update registrations if we have capacity
        registration_capacity_updated = False
        registration_provenance_json = None
        if registration_capacity.confidence > 0.0:
            registration_capacity_updated, registration_provenance_json = _update_registrations(
                schema=schema,
                cik=cik,
                accession=accession,
                form_type=form_type,
                filed_date=filed_date,
                registration_capacity=registration_capacity,
                dry_run=dry_run,
            )

        warrant_underlying_updated = False
        warrant_provenance_json = None
        if warrant_underlying.confidence > 0.0:
            warrant_underlying_updated, warrant_provenance_json = _update_warrants(
                schema=schema,
                cik=cik,
                accession=accession,
                form_type=form_type,
                filed_date=filed_date,
                warrant_underlying=warrant_underlying,
                dry_run=dry_run,
            )
        
        # Build combined provenance for result (use either one if both updated, or whichever was updated)
        provenance = offering_provenance_json or registration_provenance_json or warrant_provenance_json
        
        return FinancingTermsHydrationResult(
            cik=cik,
            accession=accession,
            form_type=form_type,
            filed_date=filed_date,
            offering_terms_updated=offering_terms_updated,
            registration_capacity_updated=registration_capacity_updated,
            warrant_underlying_updated=warrant_underlying_updated,
            offering_terms=offering_terms if offering_terms.confidence > 0.0 else None,
            registration_capacity=registration_capacity if registration_capacity.confidence > 0.0 else None,
            warrant_underlying=warrant_underlying if warrant_underlying.confidence > 0.0 else None,
            provenance_json=provenance,
            error=None,
        )
    
    except Exception as e:
        LOGGER.exception(f"Error hydrating {accession}")
        return FinancingTermsHydrationResult(
            cik=cik,
            accession=accession,
            form_type=form_type,
            filed_date=filed_date,
            offering_terms_updated=False,
            registration_capacity_updated=False,
            warrant_underlying_updated=False,
            offering_terms=None,
            registration_capacity=None,
            warrant_underlying=None,
            provenance_json=None,
            error=str(e),
        )


def _update_warrants(
    *,
    schema: DilutionSchema,
    cik: str,
    accession: str,
    form_type: str | None,
    filed_date: str | None,
    warrant_underlying: ParsedWarrantUnderlying,
    dry_run: bool,
) -> tuple[bool, str | None]:
    warrants = schema.list_warrants(cik)
    updated = False
    provenance_json = None

    for warrant in warrants:
        if warrant.get("accession") != accession:
            continue
        warrant_id = warrant.get("warrant_id")
        if not warrant_id:
            continue
        if warrant.get("shares_underlying") is not None:
            continue
        if warrant_underlying.shares_underlying is None:
            continue

        extracted_fields = {"shares_underlying": warrant_underlying.shares_underlying}
        prov = FinancingTermsProvenance(
            parser_version=_WARRANT_UNDERLYING_PARSER_VERSION,
            source_accession=accession,
            source_form=form_type,
            source_filed_date=filed_date,
            source_type="cached_filing_text",
            matched_snippets=warrant_underlying.matched_snippets or [],
            extracted_fields=extracted_fields,
            confidence=warrant_underlying.confidence,
        )
        provenance_json = json.dumps(asdict(prov), ensure_ascii=False, sort_keys=True)

        if not dry_run:
            schema.update_warrant_underlying(
                warrant_id=warrant_id,
                shares_underlying=warrant_underlying.shares_underlying,
                confidence=warrant_underlying.confidence,
                extracted_facts_json=provenance_json,
            )
        updated = True
    return updated, provenance_json


def _update_offerings(
    *,
    schema: DilutionSchema,
    cik: str,
    accession: str,
    form_type: str | None,
    filed_date: str | None,
    offering_terms: ParsedOfferingTerms,
    dry_run: bool,
) -> tuple[bool, str | None]:
    """Update offering rows with extracted terms. Return (updated, provenance_json)."""
    
    offerings = schema.list_offerings(cik)
    updated = False
    provenance_json = None
    
    for offering in offerings:
        if offering.get("accession") != accession:
            continue
        
        offering_id = offering.get("offering_id")
        if not offering_id:
            continue
        
        # Check if we have any new data to write
        has_updates = (
            offering_terms.shares_offered is not None and offering.get("shares_offered") is None
        ) or (
            offering_terms.price_per_share is not None and offering.get("price_per_share") is None
        ) or (
            offering_terms.gross_proceeds is not None and offering.get("gross_proceeds") is None
        )
        
        if not has_updates:
            continue
        
        # Build provenance for this specific offering row
        extracted_fields = {}
        if offering_terms.shares_offered is not None and offering.get("shares_offered") is None:
            extracted_fields["shares_offered"] = offering_terms.shares_offered
        if offering_terms.price_per_share is not None and offering.get("price_per_share") is None:
            extracted_fields["price_per_share"] = offering_terms.price_per_share
        if offering_terms.gross_proceeds is not None and offering.get("gross_proceeds") is None:
            extracted_fields["gross_proceeds"] = offering_terms.gross_proceeds
        
        prov = FinancingTermsProvenance(
            parser_version=_FINANCING_TERMS_PARSER_VERSION,
            source_accession=accession,
            source_form=form_type,
            source_filed_date=filed_date,
            source_type="cached_filing_text",
            matched_snippets=offering_terms.matched_snippets or [],
            extracted_fields=extracted_fields,
            confidence=offering_terms.confidence,
        )
        provenance_json = json.dumps(asdict(prov), ensure_ascii=False, sort_keys=True)
        
        if not dry_run:
            schema.update_offering_terms(
                offering_id=offering_id,
                shares_offered=offering_terms.shares_offered if offering.get("shares_offered") is None else None,
                price_per_share=offering_terms.price_per_share if offering.get("price_per_share") is None else None,
                gross_proceeds=offering_terms.gross_proceeds if offering.get("gross_proceeds") is None else None,
                confidence=offering_terms.confidence,
                extracted_facts_json=provenance_json,
            )
        
        updated = True
    
    return updated, provenance_json


def _update_registrations(
    *,
    schema: DilutionSchema,
    cik: str,
    accession: str,
    form_type: str | None,
    filed_date: str | None,
    registration_capacity: ParsedRegistrationCapacity,
    dry_run: bool,
) -> tuple[bool, str | None]:
    """Update registration rows with extracted capacity. Return (updated, provenance_json)."""
    
    registrations = schema.list_registrations(cik)
    updated = False
    provenance_json = None
    
    for registration in registrations:
        if registration.get("accession") != accession:
            continue
        
        registration_id = registration.get("registration_id")
        if not registration_id:
            continue
        
        # Check if we have new data to write
        has_updates = (
            registration_capacity.total_shares_registered is not None 
            and registration.get("total_shares_registered") is None
        ) or (
            registration_capacity.total_dollar_registered is not None
            and registration.get("total_dollar_registered") is None
        ) or (
            registration_capacity.dollar_remaining is not None
            and registration.get("dollar_remaining") is None
        )
        
        if not has_updates:
            continue
        
        # Build provenance for this specific registration row
        extracted_fields = {}
        if registration_capacity.total_shares_registered is not None and registration.get("total_shares_registered") is None:
            extracted_fields["total_shares_registered"] = registration_capacity.total_shares_registered
        if registration_capacity.total_dollar_registered is not None and registration.get("total_dollar_registered") is None:
            extracted_fields["total_dollar_registered"] = registration_capacity.total_dollar_registered
        if registration_capacity.dollar_remaining is not None and registration.get("dollar_remaining") is None:
            extracted_fields["dollar_remaining"] = registration_capacity.dollar_remaining
        
        prov = FinancingTermsProvenance(
            parser_version=_FINANCING_TERMS_PARSER_VERSION,
            source_accession=accession,
            source_form=form_type,
            source_filed_date=filed_date,
            source_type="cached_filing_text",
            matched_snippets=registration_capacity.matched_snippets or [],
            extracted_fields=extracted_fields,
            confidence=registration_capacity.confidence,
        )
        provenance_json = json.dumps(asdict(prov), ensure_ascii=False, sort_keys=True)
        
        if not dry_run:
            schema.update_registration_capacity(
                registration_id=registration_id,
                total_shares_registered=registration_capacity.total_shares_registered if registration.get("total_shares_registered") is None else None,
                total_dollar_registered=registration_capacity.total_dollar_registered if registration.get("total_dollar_registered") is None else None,
                dollar_remaining=registration_capacity.dollar_remaining if registration.get("dollar_remaining") is None else None,
                confidence=registration_capacity.confidence,
                extracted_facts_json=provenance_json,
            )
        
        updated = True
    
    return updated, provenance_json


def _unique_normalized_strings(values: list[str]) -> list[str]:
    """Normalize and deduplicate a list of strings."""
    seen = set()
    result = []
    for val in values:
        normalized = (val or "").strip().upper()
        if normalized and normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


def _score_row_count(schema: DilutionSchema) -> int:
    """Get total count of dilution_scores rows."""
    row = schema._conn.execute("SELECT COUNT(*) AS cnt FROM dilution_scores").fetchone()
    return int(row["cnt"] or 0) if row else 0
