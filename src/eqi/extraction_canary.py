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
ShadowFindingSeverity = Literal["warning", "stop"]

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


@dataclass(frozen=True)
class ShadowValidationFinding:
    code: str
    severity: ShadowFindingSeverity
    message: str
    accession: str | None = None
    cik: str | None = None
    before: Any | None = None
    after: Any | None = None


@dataclass(frozen=True)
class StageBBackfillShadowReport:
    mode: str
    selection: dict[str, Any]
    selected_accessions: list[str]
    confidence_threshold: float
    compute_scores: bool
    first_run: CanaryRunReport
    rerun: CanaryRunReport | None
    score_snapshots_before: dict[str, dict[str, Any] | None]
    score_snapshots_after: dict[str, dict[str, Any] | None]
    findings: list[ShadowValidationFinding]
    stop_the_line: bool
    status_snapshot_delta: dict[str, int]
    status_snapshot_counts: dict[str, int | float]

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

    normalized = _unique_normalized_accessions(accessions)
    if not normalized:
        empty = _empty_canary_snapshot()
        return CanaryRunReport(
            mode="cached_deterministic_canary",
            requested_accessions=[],
            confidence_threshold=float(confidence_threshold),
            before=empty,
            after=empty,
            results=[],
        )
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


def run_stage_b_backfill_shadow(
    *,
    cache: CacheStore,
    schema: DilutionSchema,
    run_id: str | None = None,
    accessions: list[str] | None = None,
    max_accessions: int | None = None,
    ciks: list[str] | None = None,
    form_types: list[str] | None = None,
    filed_date_start: str | None = None,
    filed_date_end: str | None = None,
    confidence_threshold: float = 0.7,
    allow_existing: bool = False,
    compute_scores: bool = False,
    rerun_idempotence: bool = True,
) -> StageBBackfillShadowReport:
    """Run bounded Stage B cached-doc extraction with shadow validation.

    Stage B is deliberately safer than the historical backfill pipeline: it
    either requires an explicit accession list or a positive hard limit for
    selecting already-ready cached documents. It does not fetch documents and
    it keeps score writes disabled by default so trading-signal changes remain
    shadow-observable before any wider rollout.
    """

    selected = _unique_normalized_accessions(accessions or [])
    max_value = _positive_int_or_none(max_accessions)
    if max_value is None:
        raise ValueError("Stage B requires a positive max_accessions bound for every run")
    if selected and max_value is not None and len(selected) > max_value:
        raise ValueError("explicit accessions exceed max_accessions bound")
    if not selected:
        selected = _select_ready_stage_b_accessions(
            cache=cache,
            max_accessions=max_value,
            ciks=ciks,
            form_types=form_types,
            filed_date_start=filed_date_start,
            filed_date_end=filed_date_end,
            allow_existing=allow_existing,
        )

    ciks_for_run = _ciks_for_accessions(cache, selected)
    score_snapshots_before = _latest_score_snapshots(schema, ciks_for_run)
    first = run_cached_extraction_canary(
        cache=cache,
        schema=schema,
        accessions=selected,
        confidence_threshold=confidence_threshold,
        allow_existing=allow_existing,
        compute_scores=compute_scores,
    )
    score_snapshots_after = _latest_score_snapshots(schema, ciks_for_run)
    rerun = None
    if rerun_idempotence:
        rerun = run_cached_extraction_canary(
            cache=cache,
            schema=schema,
            accessions=selected,
            confidence_threshold=confidence_threshold,
            allow_existing=False,
            compute_scores=compute_scores,
        )

    findings = validate_stage_b_shadow(
        before=first.before,
        after=first.after,
        before_scores=score_snapshots_before,
        after_scores=score_snapshots_after,
        rerun=rerun,
        compute_scores=compute_scores,
    )
    findings.extend(_effective_range_findings(cache, selected, ciks_for_run))
    stop_the_line = any(finding.severity == "stop" for finding in findings)
    status_delta = _offering_fact_count_delta(first.before, first.after)
    status_counts = cache.apply_offering_fact_count_delta(
        delta=status_delta,
        source="stage_b_bounded_cached_backfill_shadow",
        metadata={
            "run_id": run_id,
            "selected_accessions": selected,
            "compute_scores": compute_scores,
            "stop_the_line": stop_the_line,
        },
        idempotency_key=run_id,
    )
    return StageBBackfillShadowReport(
        mode="stage_b_bounded_cached_backfill_shadow",
        selection={
            "explicit_accessions": accessions is not None,
            "run_id": run_id,
            "max_accessions": max_value,
            "ciks": _normalized_strings(ciks or []),
            "form_types": _normalized_form_types(form_types or []),
            "filed_date_start": filed_date_start,
            "filed_date_end": filed_date_end,
            "allow_existing": allow_existing,
            "rerun_idempotence": rerun_idempotence,
        },
        selected_accessions=selected,
        confidence_threshold=float(confidence_threshold),
        compute_scores=compute_scores,
        first_run=first,
        rerun=rerun,
        score_snapshots_before=score_snapshots_before,
        score_snapshots_after=score_snapshots_after,
        findings=findings,
        stop_the_line=stop_the_line,
        status_snapshot_delta=status_delta,
        status_snapshot_counts=status_counts,
    )


def validate_stage_b_shadow(
    *,
    before: CanaryTableSnapshot,
    after: CanaryTableSnapshot,
    before_scores: dict[str, dict[str, Any] | None],
    after_scores: dict[str, dict[str, Any] | None],
    rerun: CanaryRunReport | None = None,
    compute_scores: bool = False,
) -> list[ShadowValidationFinding]:
    """Return Stage B shadow-validation findings for review/signoff gates."""

    findings: list[ShadowValidationFinding] = []
    if not compute_scores and _table_changed(before, after, "dilution_scores"):
        findings.append(
            ShadowValidationFinding(
                code="score_churn_without_compute_scores",
                severity="stop",
                message="dilution_scores changed while compute_scores=False",
                before=_table_state(before, "dilution_scores"),
                after=_table_state(after, "dilution_scores"),
            )
        )

    for cik in sorted(set(before_scores) | set(after_scores)):
        previous = before_scores.get(cik)
        current = after_scores.get(cik)
        previous_rating = _score_rating(previous)
        current_rating = _score_rating(current)
        if previous_rating == "Unknown" and current_rating == "Low":
            findings.append(
                ShadowValidationFinding(
                    code="unknown_to_low_transition",
                    severity="stop",
                    message="score rating changed from Unknown to Low in shadow comparison",
                    cik=cik,
                    before=previous,
                    after=current,
                )
            )
        if previous and current and previous.get("functional_fingerprint") != current.get("functional_fingerprint"):
            severity: ShadowFindingSeverity = "warning" if previous.get("weights_sha256") != current.get("weights_sha256") else "stop"
            findings.append(
                ShadowValidationFinding(
                    code="score_churn" if severity == "stop" else "score_weights_changed",
                    severity=severity,
                    message="score fingerprint changed during shadow validation",
                    cik=cik,
                    before=previous,
                    after=current,
                )
            )

    if rerun is not None:
        if rerun.after.counts != after.counts or rerun.after.fingerprints != after.fingerprints:
            findings.append(
                ShadowValidationFinding(
                    code="rerun_not_idempotent",
                    severity="stop",
                    message="Stage B rerun changed scoped counts or fingerprints",
                    before={"counts": after.counts, "fingerprints": after.fingerprints},
                    after={"counts": rerun.after.counts, "fingerprints": rerun.after.fingerprints},
                )
            )
    return findings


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


def _empty_canary_snapshot() -> CanaryTableSnapshot:
    tables = ["filing_events", "offerings", "registrations", "warrants", "convertibles", "dilution_scores"]
    return CanaryTableSnapshot(
        counts={**{table: 0 for table in tables}, "current_extracted_filing_events": 0},
        fingerprints={table: _fingerprint([]) for table in tables},
    )


def _positive_int_or_none(value: int | None) -> int | None:
    if value is None:
        return None
    number = int(value)
    if number <= 0:
        raise ValueError("max_accessions must be positive when provided")
    return number


def _select_ready_stage_b_accessions(
    *,
    cache: CacheStore,
    max_accessions: int | None,
    ciks: list[str] | None,
    form_types: list[str] | None,
    filed_date_start: str | None,
    filed_date_end: str | None,
    allow_existing: bool,
) -> list[str]:
    if max_accessions is None:
        raise ValueError("bounded Stage B selection requires max_accessions")

    where = ["d.status = 'ready'", "e.effective_until IS NULL"]
    params: list[Any] = []
    ciks_norm = _normalized_strings(ciks or [])
    if ciks_norm:
        placeholders = ",".join("?" for _ in ciks_norm)
        where.append(f"e.cik IN ({placeholders})")
        params.extend(ciks_norm)
    forms_norm = _normalized_form_types(form_types or [])
    if forms_norm:
        placeholders = ",".join("?" for _ in forms_norm)
        where.append(f"UPPER(REPLACE(TRIM(e.form_type), ' ', '')) IN ({placeholders})")
        params.extend(forms_norm)
    start = (filed_date_start or "").strip()
    if start:
        where.append("e.filed_date >= ?")
        params.append(start)
    end = (filed_date_end or "").strip()
    if end:
        where.append("e.filed_date <= ?")
        params.append(end)
    if not allow_existing:
        where.append("e.extracted_facts_json IS NULL")
    params.append(max_accessions)
    rows = cache._conn.execute(
        f"""
        SELECT e.accession
        FROM filing_events e
        JOIN filing_documents d ON d.accession = e.accession
        WHERE {' AND '.join(where)}
        ORDER BY e.filed_date ASC, e.accession ASC
        LIMIT ?
        """,
        tuple(params),
    ).fetchall()
    return _unique_normalized_accessions([str(row["accession"] or "") for row in rows])


def _ciks_for_accessions(cache: CacheStore, accessions: list[str]) -> list[str]:
    if not accessions:
        return []
    rows = _rows_for_accessions(cache, "filing_events", accessions)
    return sorted({str(row.get("cik") or "").strip() for row in rows if str(row.get("cik") or "").strip()})


def _latest_score_snapshots(schema: DilutionSchema, ciks: list[str]) -> dict[str, dict[str, Any] | None]:
    return {cik: _score_snapshot(schema.get_latest_dilution_score(cik)) for cik in ciks}


def _score_snapshot(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    weights_sha = _json_field_sha(row.get("weights_json"))
    raw_inputs_sha = _json_field_sha(row.get("raw_inputs_json"))
    payload = {
        "cik": row.get("cik"),
        "ticker": row.get("ticker"),
        "rating": _score_rating(row),
        "composite_score": row.get("composite_score"),
        "score_version_id": row.get("score_version_id"),
        "weights_sha256": weights_sha,
        "raw_inputs_sha256": raw_inputs_sha,
        "effective_from": row.get("effective_from"),
        "effective_until": row.get("effective_until"),
        "superseded_by": row.get("superseded_by"),
    }
    payload["functional_fingerprint"] = _fingerprint(
        {
            "rating": payload["rating"],
            "composite_score": payload["composite_score"],
            "score_version_id": payload["score_version_id"],
            "weights_sha256": weights_sha,
            "raw_inputs_sha256": raw_inputs_sha,
        }
    )
    return payload


def _json_field_sha(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return _fingerprint(json.loads(text))
        except json.JSONDecodeError:
            return _fingerprint(text)
    return _fingerprint(value)


def _score_rating(row: dict[str, Any] | None) -> str:
    if not row:
        return "Unknown"
    rating = str(row.get("rating") or "").strip()
    if rating:
        return rating
    score = _maybe_float(row.get("composite_score"))
    if score is None or score <= 0:
        return "Unknown"
    if score >= 70:
        return "High"
    if score >= 40:
        return "Medium"
    return "Low"


def _maybe_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _table_changed(before: CanaryTableSnapshot, after: CanaryTableSnapshot, table: str) -> bool:
    return before.counts.get(table) != after.counts.get(table) or before.fingerprints.get(table) != after.fingerprints.get(table)


def _table_state(snapshot: CanaryTableSnapshot, table: str) -> dict[str, Any]:
    return {"count": snapshot.counts.get(table), "fingerprint": snapshot.fingerprints.get(table)}


def _offering_fact_count_delta(before: CanaryTableSnapshot, after: CanaryTableSnapshot) -> dict[str, int]:
    table_to_status_key = {
        "current_extracted_filing_events": "extracted_rows",
        "offerings": "queryable_offerings",
        "registrations": "queryable_registrations",
        "warrants": "queryable_warrants",
        "convertibles": "queryable_convertibles",
    }
    delta: dict[str, int] = {}
    for table, key in table_to_status_key.items():
        value = int(after.counts.get(table, 0) or 0) - int(before.counts.get(table, 0) or 0)
        if value:
            delta[key] = value
    return delta


def _effective_range_findings(cache: CacheStore, accessions: list[str], ciks: list[str]) -> list[ShadowValidationFinding]:
    findings: list[ShadowValidationFinding] = []
    for accession in accessions:
        rows = cache._conn.execute(
            """
            SELECT id, accession, effective_from, effective_until
            FROM filing_events
            WHERE accession = ?
            ORDER BY effective_from ASC, id ASC
            """,
            (accession,),
        ).fetchall()
        findings.extend(_range_overlap_findings(table="filing_events", key="accession", value=accession, id_column="id", rows=[dict(row) for row in rows]))
        current = cache._conn.execute(
            "SELECT COUNT(*) AS cnt FROM filing_events WHERE accession = ? AND effective_until IS NULL",
            (accession,),
        ).fetchone()
        if current and int(current["cnt"] or 0) > 1:
            findings.append(
                ShadowValidationFinding(
                    code="duplicate_current_filing_event",
                    severity="stop",
                    message="multiple current filing_events rows exist for accession",
                    accession=accession,
                    after={"current_count": int(current["cnt"] or 0)},
                )
            )
    for cik in ciks:
        rows = cache._conn.execute(
            """
            SELECT score_id, cik, effective_from, effective_until
            FROM dilution_scores
            WHERE cik = ?
            ORDER BY effective_from ASC, score_id ASC
            """,
            (cik,),
        ).fetchall()
        findings.extend(_range_overlap_findings(table="dilution_scores", key="cik", value=cik, id_column="score_id", rows=[dict(row) for row in rows]))
    return findings


def _range_overlap_findings(*, table: str, key: str, value: str, id_column: str, rows: list[dict[str, Any]]) -> list[ShadowValidationFinding]:
    findings: list[ShadowValidationFinding] = []
    previous: dict[str, Any] | None = None
    for row in rows:
        if previous is not None:
            previous_until = previous.get("effective_until")
            current_from = row.get("effective_from")
            if previous_until is None or (current_from is not None and int(previous_until) > int(current_from)):
                findings.append(
                    ShadowValidationFinding(
                        code="effective_range_overlap",
                        severity="stop",
                        message=f"{table} has overlapping effective ranges",
                        accession=value if key == "accession" else None,
                        cik=value if key == "cik" else None,
                        before={id_column: previous.get(id_column), "effective_until": previous_until},
                        after={id_column: row.get(id_column), "effective_from": current_from},
                    )
                )
        previous = row
    return findings


def _fingerprint(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _unique_normalized_accessions(values: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        normalized = _normalize_accession(value)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        out.append(normalized)
    return out


def _normalized_strings(values: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        normalized = str(value or "").strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        out.append(normalized)
    return out


def _normalized_form_types(values: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        normalized = str(value or "").strip().upper().replace(" ", "")
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        out.append(normalized)
    return out


def _normalize_accession(value: str) -> str:
    return (value or "").strip()
