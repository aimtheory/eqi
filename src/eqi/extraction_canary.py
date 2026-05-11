from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
from typing import Any, Literal

from eqi.cache import CacheStore
from eqi.dilution_schema import DilutionSchema
from eqi.dilution_scoring import DilutionScoringEngine
from eqi.extraction import DeterministicExtractor, ExtractionResult, serialize_extraction_result
from eqi.state_machine import ConvertibleStateMachine, OfferingStateMachine, RegistrationStateMachine, WarrantStateMachine


CanaryStatus = Literal[
    "applied",
    "skipped_existing",
    "skipped_missing_event",
    "skipped_missing_cached_text",
    "skipped_no_tracked_facts",
    "skipped_low_confidence",
]

_OFFERING_FORMS = {"S-1", "S-1/A", "RW", "424B1", "424B3", "424B4", "424B5", "8-K"}
_REGISTRATION_FORMS = {"S-3", "S-3/A", "8-K", "424B1", "424B3", "424B4", "424B5"}
_TRACKED_FACT_FIELDS = {
    "offering_shares",
    "offering_price",
    "gross_proceeds",
    "net_proceeds",
    "warrant_exercise_price",
    "warrant_expiration",
    "shares_underlying",
    "warrants_amount",
    "exercise_price",
    "convertible_principal",
    "convertible_conversion_price",
    "conversion_ratio",
    "maturity_date",
}
_OFFERING_FACT_FIELDS = {
    "offering_shares",
    "gross_proceeds",
    "net_proceeds",
    "completion",
    "completed",
    "offering_completed",
    "closing",
    "effective",
    "effect_declared",
    "registration_effective",
    "prospectus_terms",
    "prospectus",
    "withdrawn",
    "withdrawal",
}
_REGISTRATION_FACT_FIELDS = {
    "total_shares_registered",
    "shares_registered",
    "shares_remaining",
    "expiration_date",
    "expiration",
    "effective",
    "effect_declared",
    "registration_effective",
    "shares_drawn",
    "takedown_shares",
    "amount_drawn",
    "completion",
    "completed",
    "fully_drawn",
}
_WARRANT_FACT_FIELDS = {"warrant_exercise_price", "warrant_expiration", "shares_underlying", "warrants_amount", "exercise_price"}
_CONVERTIBLE_FACT_FIELDS = {"convertible_principal", "convertible_conversion_price", "conversion_ratio", "maturity_date"}


@dataclass(frozen=True)
class CanaryTableSnapshot:
    counts: dict[str, int]
    fingerprints: dict[str, str]


@dataclass(frozen=True)
class CanaryFilingResult:
    accession: str
    status: CanaryStatus
    cik: str | None = None
    ticker: str | None = None
    form_type: str | None = None
    facts_count: int = 0
    tracked_fields: list[str] | None = None
    overall_confidence: float | None = None
    extraction_method: str | None = None
    score_rating: str | None = None
    score_id: int | None = None


@dataclass(frozen=True)
class CanaryRunReport:
    mode: str
    requested_accessions: list[str]
    confidence_threshold: float
    before: CanaryTableSnapshot
    after: CanaryTableSnapshot
    results: list[CanaryFilingResult]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def run_cached_extraction_canary(
    *,
    cache: CacheStore,
    schema: DilutionSchema,
    accessions: list[str],
    confidence_threshold: float = 0.7,
    allow_existing: bool = False,
    compute_scores: bool = False,
) -> CanaryRunReport:
    """Run a bounded structured-extraction canary against cached filing docs.

    This is intentionally not a historical backfill runner. It never discovers
    filings, never fetches documents, and only mutates rows for explicitly named
    cached accessions that pass deterministic extraction safety checks.
    """

    normalized = [_normalize_accession(value) for value in accessions]
    normalized = [value for value in normalized if value]
    before = snapshot_canary_tables(cache, accessions=normalized)
    results = [
        _process_accession(
            cache=cache,
            schema=schema,
            accession=accession,
            confidence_threshold=confidence_threshold,
            allow_existing=allow_existing,
            compute_scores=compute_scores,
        )
        for accession in normalized
    ]
    after = snapshot_canary_tables(cache, accessions=normalized)
    return CanaryRunReport(
        mode="cached_deterministic_canary",
        requested_accessions=normalized,
        confidence_threshold=float(confidence_threshold),
        before=before,
        after=after,
        results=results,
    )


def snapshot_canary_tables(cache: CacheStore, accessions: list[str] | None = None) -> CanaryTableSnapshot:
    """Fingerprint canary-relevant tables.

    Passing accessions scopes fingerprints to the explicit canary accession set
    and related CIK rows, which keeps live canaries bounded on production-sized
    caches. Omitting accessions preserves the historical whole-table snapshot
    behavior for small unit-test databases and offline audits.
    """

    normalized = [_normalize_accession(value) for value in (accessions or [])]
    normalized = [value for value in normalized if value]
    if normalized:
        return _snapshot_scoped_tables(cache, normalized)

    tables = [
        "filing_events",
        "offerings",
        "registrations",
        "warrants",
        "convertibles",
        "dilution_scores",
    ]
    counts: dict[str, int] = {}
    fingerprints: dict[str, str] = {}
    for table in tables:
        count_row = cache._conn.execute(f"SELECT COUNT(*) AS cnt FROM {table}").fetchone()
        counts[table] = int(count_row["cnt"] or 0) if count_row else 0
        rows = cache._conn.execute(f"SELECT * FROM {table} ORDER BY 1 ASC").fetchall()
        payload = [dict(row) for row in rows]
        fingerprints[table] = _fingerprint(payload)
    counts["current_extracted_filing_events"] = int(cache.offering_fact_counts_summary()["extracted_rows"])
    return CanaryTableSnapshot(counts=counts, fingerprints=fingerprints)


def _snapshot_scoped_tables(cache: CacheStore, accessions: list[str]) -> CanaryTableSnapshot:
    event_rows = _rows_for_accessions(cache, "filing_events", accessions)
    ciks = sorted({str(row.get("cik") or "") for row in event_rows if row.get("cik")})

    table_rows: dict[str, list[dict[str, Any]]] = {
        "filing_events": event_rows,
        "offerings": _rows_for_accessions_or_ciks(cache, "offerings", accessions, ciks),
        "registrations": _rows_for_accessions_or_ciks(cache, "registrations", accessions, ciks),
        "warrants": _rows_for_accessions_or_ciks(cache, "warrants", accessions, ciks),
        "convertibles": _rows_for_accessions_or_ciks(cache, "convertibles", accessions, ciks),
        "dilution_scores": _rows_for_ciks(cache, "dilution_scores", ciks),
    }
    counts = {table: len(rows) for table, rows in table_rows.items()}
    counts["current_extracted_filing_events"] = sum(1 for row in event_rows if row.get("extracted_facts_json"))
    fingerprints = {table: _fingerprint(rows) for table, rows in table_rows.items()}
    return CanaryTableSnapshot(counts=counts, fingerprints=fingerprints)


def _rows_for_accessions(cache: CacheStore, table: str, accessions: list[str]) -> list[dict[str, Any]]:
    placeholders = ",".join("?" for _ in accessions)
    rows = cache._conn.execute(f"SELECT * FROM {table} WHERE accession IN ({placeholders}) ORDER BY 1 ASC", tuple(accessions)).fetchall()
    return [dict(row) for row in rows]


def _rows_for_ciks(cache: CacheStore, table: str, ciks: list[str]) -> list[dict[str, Any]]:
    if not ciks:
        return []
    placeholders = ",".join("?" for _ in ciks)
    rows = cache._conn.execute(f"SELECT * FROM {table} WHERE cik IN ({placeholders}) ORDER BY 1 ASC", tuple(ciks)).fetchall()
    return [dict(row) for row in rows]


def _rows_for_accessions_or_ciks(cache: CacheStore, table: str, accessions: list[str], ciks: list[str]) -> list[dict[str, Any]]:
    accession_placeholders = ",".join("?" for _ in accessions)
    params: list[str] = list(accessions)
    where = f"accession IN ({accession_placeholders})"
    if ciks:
        cik_placeholders = ",".join("?" for _ in ciks)
        where = f"({where} OR cik IN ({cik_placeholders}))"
        params.extend(ciks)
    rows = cache._conn.execute(f"SELECT * FROM {table} WHERE {where} ORDER BY 1 ASC", tuple(params)).fetchall()
    return [dict(row) for row in rows]


def _process_accession(
    *,
    cache: CacheStore,
    schema: DilutionSchema,
    accession: str,
    confidence_threshold: float,
    allow_existing: bool,
    compute_scores: bool,
) -> CanaryFilingResult:
    event = cache.get_latest_filing_event_by_accession(accession)
    if event is None:
        return CanaryFilingResult(accession=accession, status="skipped_missing_event")

    cik_value = str(event.get("cik") or "") or None
    ticker_value = str(event.get("ticker") or "") or None
    form_type_value = str(event.get("form_type") or "") or None
    if event.get("extracted_facts_json") and not allow_existing:
        return CanaryFilingResult(accession=accession, status="skipped_existing", cik=cik_value, ticker=ticker_value, form_type=form_type_value)

    text = _cached_text(cache, accession)
    if not text:
        return CanaryFilingResult(accession=accession, status="skipped_missing_cached_text", cik=cik_value, ticker=ticker_value, form_type=form_type_value)

    result = DeterministicExtractor().extract(
        accession=accession,
        form_type=str(event.get("form_type") or ""),
        text=text,
    )
    tracked_fields = _tracked_fields(result)
    if not tracked_fields:
        return CanaryFilingResult(
            accession=accession,
            status="skipped_no_tracked_facts",
            facts_count=len(result.facts),
            tracked_fields=[],
            overall_confidence=result.overall_confidence,
            extraction_method=result.extraction_method,
            cik=cik_value,
            ticker=ticker_value,
            form_type=form_type_value,
        )
    if float(result.overall_confidence) < float(confidence_threshold):
        return CanaryFilingResult(
            accession=accession,
            status="skipped_low_confidence",
            facts_count=len(result.facts),
            tracked_fields=tracked_fields,
            overall_confidence=result.overall_confidence,
            extraction_method=result.extraction_method,
            cik=cik_value,
            ticker=ticker_value,
            form_type=form_type_value,
        )

    facts = _fact_map(result)
    facts["form_type"] = str(event.get("form_type") or "")
    facts["filed_date"] = event.get("filed_date")
    facts["overall_confidence"] = result.overall_confidence
    facts["extraction_method"] = result.extraction_method
    form = str(event.get("form_type") or "").strip().upper().replace(" ", "")
    cik = str(event.get("cik") or "")
    filed_date = str(event.get("filed_date") or "") or None

    if form in _OFFERING_FORMS and _has_offering_state_signal(facts):
        OfferingStateMachine(schema).process_filing(cik=cik, accession=accession, form_type=form, filed_date=filed_date, extracted_facts=facts)
    if form in _REGISTRATION_FORMS and _has_any(facts, _REGISTRATION_FACT_FIELDS):
        RegistrationStateMachine(schema).process_filing(cik=cik, accession=accession, form_type=form, filed_date=filed_date, extracted_facts=facts)
    if _has_any(facts, _WARRANT_FACT_FIELDS):
        WarrantStateMachine(schema).process_issuance(cik, accession, facts)
    if _has_any(facts, _CONVERTIBLE_FACT_FIELDS):
        ConvertibleStateMachine(schema).process_issuance(cik, accession, facts, issued_date=filed_date)

    score_id = None
    rating = None
    if compute_scores and _score_inputs_ready(schema, cik):
        score = DilutionScoringEngine(schema).compute_dilution_rating(cik=cik, ticker=ticker_value, score_version_id="v1.0")
        score_id = int(score.get("score_id") or 0) or None
        rating = str(score.get("rating") or "") or None

    serialized = serialize_extraction_result(result)
    cache.update_filing_event_extracted_facts(accession, serialized)

    return CanaryFilingResult(
        accession=accession,
        status="applied",
        facts_count=len(result.facts),
        tracked_fields=tracked_fields,
        overall_confidence=result.overall_confidence,
        extraction_method=result.extraction_method,
        score_rating=rating,
        score_id=score_id,
        cik=cik_value,
        ticker=ticker_value,
        form_type=form_type_value,
    )


def _cached_text(cache: CacheStore, accession: str) -> str:
    doc = cache.get_filing_document(accession)
    if not doc or doc.get("status") != "ready":
        return ""
    for key in ("text_path", "raw_path"):
        path_value = str(doc.get(key) or "")
        if not path_value:
            continue
        path = Path(path_value)
        if path.is_file():
            return path.read_text(encoding="utf-8", errors="replace")
    return ""


def _fact_map(result: ExtractionResult) -> dict[str, Any]:
    return {fact.field: fact.value for fact in result.facts}


def _tracked_fields(result: ExtractionResult) -> list[str]:
    fields = sorted(fact.field for fact in result.facts if fact.field in _TRACKED_FACT_FIELDS and fact.validation_passed)
    return fields


def _has_any(values: dict[str, Any], keys: set[str]) -> bool:
    return any(key in values for key in keys)


def _has_offering_state_signal(facts: dict[str, Any]) -> bool:
    if _has_any(facts, _OFFERING_FACT_FIELDS):
        return True
    return "offering_price" in facts and "offering_shares" in facts


def _score_inputs_ready(schema: DilutionSchema, cik: str) -> bool:
    if not schema.get_latest_issuer_state(cik):
        return False
    return any(
        (
            schema.list_offerings(cik),
            schema.list_registrations(cik),
            schema.list_warrants(cik),
            schema.list_convertibles(cik),
        )
    )


def _fingerprint(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _normalize_accession(value: str) -> str:
    return (value or "").strip()
