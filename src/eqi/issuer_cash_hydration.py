from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from eqi.sec_client import SEC_FACTS_URL, SecClient

_CASH_TAG_PRIMARY = "us-gaap:CashAndCashEquivalentsAtCarryingValue"
_CASH_TAG_RESTRICTED_BROAD = "us-gaap:CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"
_CASH_TAGS_PRIMARY_ONLY = (_CASH_TAG_PRIMARY,)
_CASH_TAGS_WITH_RESTRICTED = (_CASH_TAG_PRIMARY, _CASH_TAG_RESTRICTED_BROAD)
_OPERATING_CASH_FLOW_TAG = "us-gaap:NetCashProvidedByUsedInOperatingActivities"


@dataclass(frozen=True)
class CanonicalFact:
    cik: str
    taxonomy_tag: str
    unit: str
    value: float
    start: str | None
    end: str | None
    accession: str | None
    form: str | None
    filed: str | None
    fiscal_year: int | None
    fiscal_period: str | None
    frame: str | None


@dataclass(frozen=True)
class CashBurnCanonical:
    cash_fact: CanonicalFact
    ocf_fact: CanonicalFact
    burn_rate: float
    runway_months: float | None


def hydrate_cash_burn_for_cik(*, sec_client: SecClient, cik: str) -> CashBurnCanonical | None:
    facts = sec_client.fetch_json(SEC_FACTS_URL.format(cik=cik))
    cash_fact = _select_cash_fact(cik=cik, facts=facts)
    ocf_fact = _select_operating_cash_flow_fact(cik=cik, facts=facts)
    if cash_fact is None or ocf_fact is None:
        return None

    burn_rate = _monthly_burn_from_ocf(ocf_fact)
    if burn_rate is None:
        return None

    if burn_rate == 0.0:
        runway = None
    else:
        runway = cash_fact.value / burn_rate

    return CashBurnCanonical(cash_fact=cash_fact, ocf_fact=ocf_fact, burn_rate=burn_rate, runway_months=runway)


def _select_cash_fact(*, cik: str, facts: dict[str, Any]) -> CanonicalFact | None:
    pure = _select_latest_usd_fact(cik=cik, facts=facts, tags=_CASH_TAGS_PRIMARY_ONLY)
    restricted = _select_latest_usd_fact(cik=cik, facts=facts, tags=(_CASH_TAG_RESTRICTED_BROAD,))
    if pure is None:
        return restricted
    if restricted is None:
        return pure

    pure_key = _fact_sort_key(pure)
    restricted_key = _fact_sort_key(restricted)
    if pure_key[0] > restricted_key[0]:
        return pure
    if restricted_key[0] > pure_key[0]:
        return restricted
    return pure


def _select_operating_cash_flow_fact(*, cik: str, facts: dict[str, Any]) -> CanonicalFact | None:
    return _select_latest_usd_fact(cik=cik, facts=facts, tags=(_OPERATING_CASH_FLOW_TAG,))


def _select_latest_usd_fact(*, cik: str, facts: dict[str, Any], tags: tuple[str, ...]) -> CanonicalFact | None:
    best: tuple[tuple[int, int, str, str], CanonicalFact] | None = None
    for namespaced_tag in tags:
        if ":" not in namespaced_tag:
            continue
        namespace, tag = namespaced_tag.split(":", 1)
        units_node = facts.get("facts", {}).get(namespace, {}).get(tag, {}).get("units", {})
        usd_entries = units_node.get("USD", [])
        if not isinstance(usd_entries, list):
            continue
        for entry in usd_entries:
            value = entry.get("val")
            if not isinstance(value, (int, float)):
                continue
            fact = CanonicalFact(
                cik=cik,
                taxonomy_tag=f"{namespace}:{tag}",
                unit="USD",
                value=float(value),
                start=_str_or_none(entry.get("start")),
                end=_str_or_none(entry.get("end")),
                accession=_str_or_none(entry.get("accn")),
                form=_str_or_none(entry.get("form")),
                filed=_str_or_none(entry.get("filed")),
                fiscal_year=_int_or_none(entry.get("fy")),
                fiscal_period=_str_or_none(entry.get("fp")),
                frame=_str_or_none(entry.get("frame")),
            )
            key = _fact_sort_key(fact)
            if best is None or key > best[0]:
                best = (key, fact)
    return best[1] if best is not None else None


def _fact_sort_key(fact: CanonicalFact) -> tuple[int, int, str, str]:
    end_ord = _date_ordinal(fact.end)
    filed_ord = _date_ordinal(fact.filed)
    accession = fact.accession or ""
    form = fact.form or ""
    return (end_ord, filed_ord, accession, form)


def _monthly_burn_from_ocf(fact: CanonicalFact) -> float | None:
    if fact.value >= 0:
        return 0.0
    months = _months_in_period(fact.start, fact.end)
    if months is None or months <= 0:
        return None
    return abs(fact.value) / months


def _months_in_period(start: str | None, end: str | None) -> float | None:
    start_date = _parse_date(start)
    end_date = _parse_date(end)
    if start_date is None or end_date is None:
        return None
    days = (end_date - start_date).days + 1
    if days <= 0:
        return None
    return days / 30.4375


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _date_ordinal(value: str | None) -> int:
    parsed = _parse_date(value)
    return parsed.toordinal() if parsed is not None else 0


def _str_or_none(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def _int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
