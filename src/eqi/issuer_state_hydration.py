from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from typing import Any, Protocol

import httpx

from eqi.cache import CacheStore, ticker_map_fetcher_for_settings
from eqi.config import load_settings
from eqi.dilution_schema import DilutionSchema
from eqi.issuer_cash_hydration import CashBurnCanonical, CanonicalFact, hydrate_cash_burn_for_cik
from eqi.sec_client import SecClient


@dataclass(frozen=True)
class ShareFieldSource:
    accession: str
    ticker: str
    value: float
    as_of_date: str | None
    filed_date: str | None
    updated_at: str | None
    discovered_at: int
    tag_used: str | None


@dataclass(frozen=True)
class IssuerStateHydrationCandidate:
    cik: str
    ticker: str
    shares_outstanding_source: ShareFieldSource | None
    shares_authorized_source: ShareFieldSource | None


@dataclass(frozen=True)
class IssuerStateHydrationResult:
    cik: str
    accession: str | None
    action: str
    state_id: int | None
    shares_outstanding: float | None
    shares_authorized: float | None
    cash_on_hand: float | None = None
    burn_rate: float | None = None
    cash_runway_months: float | None = None
    cash_source_accession: str | None = None
    burn_source_accession: str | None = None


@dataclass(frozen=True)
class IssuerStateHydrationReport:
    mode: str
    selection: dict[str, Any]
    selected_ciks: list[str]
    results: list[IssuerStateHydrationResult]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class _SecClientLike(Protocol):
    def fetch_json(self, url: str, /) -> Any: ...


def run_issuer_state_hydration(
    *,
    schema: DilutionSchema,
    ciks: list[str] | None = None,
    accessions: list[str] | None = None,
    max_ciks: int | None = None,
    sec_client: _SecClientLike | None = None,
) -> IssuerStateHydrationReport:
    max_value = _positive_int(max_ciks)
    explicit_ciks = _unique_normalized_strings(ciks or [])
    explicit_accessions = _unique_normalized_strings(accessions or [])
    if explicit_ciks and explicit_accessions:
        raise ValueError("issuer-state hydration accepts ciks or accessions, not both")
    if not explicit_ciks and not explicit_accessions and max_value is None:
        raise ValueError("issuer-state hydration requires explicit ciks/accessions or a positive max_ciks bound")

    selected = _select_candidates(
        schema=schema,
        ciks=explicit_ciks,
        accessions=explicit_accessions,
        max_ciks=max_value,
    )
    if max_value is not None and len(selected) > max_value:
        raise ValueError("selected CIK count exceeds max_ciks bound")

    results: list[IssuerStateHydrationResult] = []
    for candidate in selected:
        current = schema.get_latest_issuer_state(candidate.cik)
        merged = dict(current) if current else {}
        ticker = merged.get("ticker") or candidate.ticker
        merged["shares_outstanding"] = _merged_share_value(
            existing=_maybe_float(merged.get("shares_outstanding")),
            sourced=(candidate.shares_outstanding_source.value if candidate.shares_outstanding_source else None),
        )
        merged["shares_authorized"] = _merged_share_value(
            existing=_maybe_float(merged.get("shares_authorized")),
            sourced=(candidate.shares_authorized_source.value if candidate.shares_authorized_source else None),
        )
        merged["hydration_provenance_json"] = _hydration_provenance(
            candidate,
            existing_provenance_json=merged.get("hydration_provenance_json"),
        )

        cash_burn = _cash_burn_canonical_for_candidate(candidate.cik, sec_client=sec_client)
        if cash_burn is not None:
            merged["cash_on_hand"] = cash_burn.cash_fact.value
            merged["burn_rate"] = cash_burn.burn_rate
            merged["cash_runway_months"] = cash_burn.runway_months
            merged["hydration_provenance_json"] = _hydration_provenance(
                candidate,
                existing_provenance_json=merged.get("hydration_provenance_json"),
                cash_burn=cash_burn,
            )
        else:
            merged["cash_on_hand"] = None
            merged["burn_rate"] = None
            merged["cash_runway_months"] = None
            merged["hydration_provenance_json"] = _hydration_provenance(
                candidate,
                existing_provenance_json=merged.get("hydration_provenance_json"),
                cash_burn_missing=True,
            )

        state_id = schema.upsert_issuer_state_if_changed(candidate.cik, ticker, merged)
        latest = schema.get_latest_issuer_state(candidate.cik)
        action = "inserted_or_updated"
        if latest and current and latest.get("state_id") == current.get("state_id"):
            action = "unchanged"

        results.append(
            IssuerStateHydrationResult(
                cik=candidate.cik,
                accession=_primary_accession(candidate),
                action=action,
                state_id=state_id,
                shares_outstanding=merged["shares_outstanding"],
                shares_authorized=merged["shares_authorized"],
                cash_on_hand=_maybe_float(merged.get("cash_on_hand")),
                burn_rate=_maybe_float(merged.get("burn_rate")),
                cash_runway_months=_maybe_float(merged.get("cash_runway_months")),
                cash_source_accession=(cash_burn.cash_fact.accession if cash_burn is not None else None),
                burn_source_accession=(cash_burn.ocf_fact.accession if cash_burn is not None else None),
            )
        )

    return IssuerStateHydrationReport(
        mode="bounded_canonical_issuer_state_hydration",
        selection={
            "explicit_ciks": bool(explicit_ciks),
            "explicit_accessions": bool(explicit_accessions),
            "max_ciks": max_value,
        },
        selected_ciks=[candidate.cik for candidate in selected],
        results=results,
    )


def _select_candidates(
    *,
    schema: DilutionSchema,
    ciks: list[str],
    accessions: list[str],
    max_ciks: int | None,
) -> list[IssuerStateHydrationCandidate]:
    explicit_selection = bool(ciks or accessions)
    where = [
        "effective_until IS NULL",
        "ticker IS NOT NULL",
    ]
    if not explicit_selection:
        where.append("(shares_outstanding IS NOT NULL OR shares_authorized IS NOT NULL)")
    params: list[Any] = []
    if ciks:
        placeholders = ",".join("?" for _ in ciks)
        where.append(f"cik IN ({placeholders})")
        params.extend(ciks)
    if accessions:
        placeholders = ",".join("?" for _ in accessions)
        where.append(f"accession IN ({placeholders})")
        params.extend(accessions)

    rows = schema._conn.execute(
        f"""
        SELECT
            id,
            accession,
            cik,
            ticker,
            shares_outstanding,
            shares_authorized,
            as_of_date,
            filed_date,
            updated_at,
            discovered_at,
            tag_used_outstanding,
            tag_used_authorized
        FROM filing_events
        WHERE {' AND '.join(where)}
        ORDER BY
            cik ASC,
            COALESCE(as_of_date, '') DESC,
            COALESCE(filed_date, '') DESC,
            COALESCE(updated_at, '') DESC,
            discovered_at DESC,
            accession DESC,
            id DESC
        """,
        tuple(params),
    ).fetchall()

    by_cik: dict[str, IssuerStateHydrationCandidate] = {}
    for row in rows:
        cik = str(row["cik"] or "").strip()
        if not cik:
            continue
        ticker = str(row["ticker"] or "").strip().upper()
        if not ticker:
            continue
        outstanding_value = _maybe_float(row["shares_outstanding"])
        authorized_value = _maybe_float(row["shares_authorized"])
        current = by_cik.get(cik)
        if current is None:
            current = IssuerStateHydrationCandidate(
                cik=cik,
                ticker=ticker,
                shares_outstanding_source=None,
                shares_authorized_source=None,
            )
        if current.shares_outstanding_source is None and outstanding_value is not None:
            current = IssuerStateHydrationCandidate(
                cik=current.cik,
                ticker=current.ticker,
                shares_outstanding_source=ShareFieldSource(
                    accession=str(row["accession"] or "").strip(),
                    ticker=ticker,
                    value=outstanding_value,
                    as_of_date=_nullable_str(row["as_of_date"]),
                    filed_date=_nullable_str(row["filed_date"]),
                    updated_at=_nullable_str(row["updated_at"]),
                    discovered_at=int(row["discovered_at"] or 0),
                    tag_used=_nullable_str(row["tag_used_outstanding"]),
                ),
                shares_authorized_source=current.shares_authorized_source,
            )
        if current.shares_authorized_source is None and authorized_value is not None:
            current = IssuerStateHydrationCandidate(
                cik=current.cik,
                ticker=current.ticker,
                shares_outstanding_source=current.shares_outstanding_source,
                shares_authorized_source=ShareFieldSource(
                    accession=str(row["accession"] or "").strip(),
                    ticker=ticker,
                    value=authorized_value,
                    as_of_date=_nullable_str(row["as_of_date"]),
                    filed_date=_nullable_str(row["filed_date"]),
                    updated_at=_nullable_str(row["updated_at"]),
                    discovered_at=int(row["discovered_at"] or 0),
                    tag_used=_nullable_str(row["tag_used_authorized"]),
                ),
            )
        by_cik[cik] = current

    for explicit_cik in ciks:
        if explicit_cik in by_cik:
            continue
        latest = schema.get_latest_issuer_state(explicit_cik)
        ticker = str((latest or {}).get("ticker") or "").strip().upper() or explicit_cik
        by_cik[explicit_cik] = IssuerStateHydrationCandidate(
            cik=explicit_cik,
            ticker=ticker,
            shares_outstanding_source=None,
            shares_authorized_source=None,
        )

    if explicit_selection:
        selected = [by_cik[cik] for cik in sorted(by_cik.keys())]
    else:
        selected = [
            by_cik[cik]
            for cik in sorted(by_cik.keys())
            if by_cik[cik].shares_outstanding_source is not None or by_cik[cik].shares_authorized_source is not None
        ]
    if max_ciks is not None:
        return selected[:max_ciks]
    return selected


def _hydration_provenance(
    candidate: IssuerStateHydrationCandidate,
    *,
    existing_provenance_json: Any,
    cash_burn: CashBurnCanonical | None = None,
    cash_burn_missing: bool = False,
) -> str:
    existing_fields = _existing_field_provenance(existing_provenance_json)
    source_outstanding = candidate.shares_outstanding_source
    source_authorized = candidate.shares_authorized_source
    payload = {
        "hydration_source": "issuer_state_hydration_v2",
        "component_sources": {
            "shares": "filing_events_shares_v1",
            "cash_burn": "sec_companyfacts_v1",
        },
        "fields": {
            "shares_outstanding": _merged_field_provenance(
                source=source_outstanding,
                existing_field_provenance=existing_fields.get("shares_outstanding"),
                field_name="shares_outstanding",
            ),
            "shares_authorized": _merged_field_provenance(
                source=source_authorized,
                existing_field_provenance=existing_fields.get("shares_authorized"),
                field_name="shares_authorized",
            ),
            "cash_on_hand": _merged_cash_field_provenance(
                source=(cash_burn.cash_fact if cash_burn is not None else None),
                existing_field_provenance=existing_fields.get("cash_on_hand"),
                field_name="cash_on_hand",
                missing=cash_burn_missing,
            ),
            "burn_rate": _merged_cash_field_provenance(
                source=(cash_burn.ocf_fact if cash_burn is not None else None),
                existing_field_provenance=existing_fields.get("burn_rate"),
                field_name="burn_rate",
                missing=cash_burn_missing,
            ),
            "cash_runway_months": _merged_cash_field_provenance(
                source=(cash_burn.ocf_fact if cash_burn is not None else None),
                existing_field_provenance=existing_fields.get("cash_runway_months"),
                field_name="cash_runway_months",
                missing=cash_burn_missing,
            ),
        },
    }
    return json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _existing_field_provenance(existing_provenance_json: Any) -> dict[str, Any]:
    if not isinstance(existing_provenance_json, str) or not existing_provenance_json.strip():
        return {}
    try:
        payload = json.loads(existing_provenance_json)
    except json.JSONDecodeError:
        return {}
    if not isinstance(payload, dict):
        return {}
    fields = payload.get("fields")
    if not isinstance(fields, dict):
        return {}
    return fields


def _merged_field_provenance(
    *,
    source: ShareFieldSource | None,
    existing_field_provenance: Any,
    field_name: str,
) -> dict[str, Any] | None:
    source_payload = _field_source_payload(source)
    if source_payload is not None:
        return source_payload
    if isinstance(existing_field_provenance, dict):
        return existing_field_provenance
    return {
        "source": "preserved_existing",
        "field": field_name,
    }


def _field_source_payload(source: ShareFieldSource | None) -> dict[str, Any] | None:
    if source is None:
        return None
    return {
        "source_accession": source.accession,
        "source_ticker": source.ticker,
        "source_value": source.value,
        "source_as_of_date": source.as_of_date,
        "source_filed_date": source.filed_date,
        "source_updated_at": source.updated_at,
        "source_discovered_at": source.discovered_at,
        "source_tag": source.tag_used,
    }


def _merged_cash_field_provenance(
    *,
    source: CanonicalFact | None,
    existing_field_provenance: Any,
    field_name: str,
    missing: bool = False,
) -> dict[str, Any] | None:
    source_payload = _cash_source_payload(source)
    if source_payload is not None:
        return source_payload
    if missing:
        return {
            "source_system": "sec_companyfacts",
            "source": "canonical_fact_missing",
            "field": field_name,
        }
    if isinstance(existing_field_provenance, dict):
        return existing_field_provenance
    return {
        "source": "preserved_existing",
        "field": field_name,
    }


def _cash_source_payload(source: CanonicalFact | None) -> dict[str, Any] | None:
    if source is None:
        return None
    return {
        "source_system": "sec_companyfacts",
        "source_cik": source.cik,
        "source_taxonomy_tag": source.taxonomy_tag,
        "source_unit": source.unit,
        "source_value": source.value,
        "source_start": source.start,
        "source_end": source.end,
        "source_accession": source.accession,
        "source_form": source.form,
        "source_filed_date": source.filed,
        "source_fiscal_year": source.fiscal_year,
        "source_fiscal_period": source.fiscal_period,
        "source_frame": source.frame,
    }


def _cash_burn_canonical_for_candidate(cik: str, *, sec_client: _SecClientLike | None) -> CashBurnCanonical | None:
    client: Any = sec_client
    close_client_cache = False
    cache: CacheStore | None = None
    if client is None:
        settings = load_settings()
        cache = CacheStore(
            settings.cache_db_path,
            ticker_map_fetcher=ticker_map_fetcher_for_settings(settings),
        )
        client = SecClient(settings=settings, cache=cache)
        close_client_cache = True
    try:
        return hydrate_cash_burn_for_cik(sec_client=client, cik=cik)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return None
        raise
    finally:
        if close_client_cache:
            # SecClient does not own cache lifecycle; close local cache we created.
            assert cache is not None
            cache.close()


def _merged_share_value(*, existing: float | None, sourced: float | None) -> float | None:
    if sourced is None:
        return existing
    return sourced


def _primary_accession(candidate: IssuerStateHydrationCandidate) -> str | None:
    if candidate.shares_outstanding_source is not None:
        return candidate.shares_outstanding_source.accession
    if candidate.shares_authorized_source is not None:
        return candidate.shares_authorized_source.accession
    return None


def _nullable_str(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def _maybe_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _positive_int(value: int | None) -> int | None:
    if value is None:
        return None
    number = int(value)
    if number <= 0:
        raise ValueError("max_ciks must be positive when provided")
    return number


def _unique_normalized_strings(values: list[str]) -> list[str]:
    seen: set[str] = set()
    output: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if text and text not in seen:
            output.append(text)
            seen.add(text)
    return output
