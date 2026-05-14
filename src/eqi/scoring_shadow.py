from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
from typing import Any, Literal

from eqi.cache import CacheStore
from eqi.dilution_schema import DilutionSchema
from eqi.dilution_scoring import DilutionScoringEngine
from eqi.price_feed import PriceFeed


ScoringShadowSeverity = Literal["warning", "stop"]


_SCORE_FINGERPRINT_COLUMNS: tuple[str, ...] = (
    "score_id",
    "cik",
    "ticker",
    "version",
    "effective_from",
    "effective_until",
    "superseded_by",
    "offering_ability",
    "dilution_pct",
    "offering_frequency",
    "cash_need",
    "warrant_exercise_risk",
    "composite_score",
    "rating",
    "score_version_id",
    "weights_json",
    "created_at",
)

_SCORE_FINGERPRINT_QUERY = f"""
        SELECT {", ".join(_SCORE_FINGERPRINT_COLUMNS)}
        FROM dilution_scores
        WHERE cik = ?
        ORDER BY version ASC, score_id ASC
        """


@dataclass(frozen=True)
class ScoringShadowFinding:
    code: str
    severity: ScoringShadowSeverity
    message: str
    cik: str | None = None
    before: Any | None = None
    after: Any | None = None


@dataclass(frozen=True)
class ScoringShadowResult:
    cik: str
    ticker: str | None
    previous: dict[str, Any] | None
    candidate: dict[str, Any]
    missing_inputs: list[str]
    sub_score_deltas: dict[str, dict[str, Any]]
    rating_transition: str
    changed: bool
    functional_fingerprint: str


@dataclass(frozen=True)
class ScoringShadowReport:
    mode: str
    selection: dict[str, Any]
    score_version_id: str
    selected_ciks: list[str]
    before_score_rows: int
    after_score_rows: int
    before_score_fingerprints: dict[str, str]
    after_score_fingerprints: dict[str, str]
    results: list[ScoringShadowResult]
    rerun_fingerprints: dict[str, str] | None
    findings: list[ScoringShadowFinding]
    stop_the_line: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def run_scoring_shadow(
    *,
    schema: DilutionSchema,
    cache: CacheStore | None = None,
    ciks: list[str] | None = None,
    accessions: list[str] | None = None,
    max_ciks: int | None = None,
    score_version_id: str = "v1.0",
    price_feed: PriceFeed | None = None,
    rerun_idempotence: bool = True,
) -> ScoringShadowReport:
    """Run bounded non-mutating candidate dilution scoring.

    Scoring-shadow intentionally computes candidate scores without inserting a
    new dilution_scores row. It is a review gate for small samples before any
    production score writes or broad rescoring are allowed.
    """

    max_value = _positive_int(max_ciks)
    explicit_ciks = _unique_normalized_strings(ciks or [])
    explicit_accessions = _unique_normalized_strings(accessions or [])
    if max_value is None:
        raise ValueError("scoring-shadow requires a positive max_ciks bound for every run")
    if explicit_ciks and explicit_accessions:
        raise ValueError("scoring-shadow accepts ciks or accessions, not both")

    if explicit_accessions:
        if cache is None:
            raise ValueError("cache is required when selecting scoring-shadow CIKs by accession")
        selected = _ciks_for_accessions(cache, explicit_accessions)
    elif explicit_ciks:
        selected = explicit_ciks
    else:
        selected = _select_current_score_ciks(schema, max_value)

    if len(selected) > max_value:
        raise ValueError("selected CIK count exceeds max_ciks bound")

    before_rows = _score_row_count(schema)
    before_fingerprints = _score_fingerprints(schema, selected)
    results = _score_shadow_results(
        schema=schema,
        selected=selected,
        score_version_id=score_version_id,
        price_feed=price_feed,
    )

    rerun_fingerprints = None
    if rerun_idempotence:
        rerun = _score_shadow_results(
            schema=schema,
            selected=selected,
            score_version_id=score_version_id,
            price_feed=price_feed,
        )
        rerun_fingerprints = {result.cik: result.functional_fingerprint for result in rerun}

    after_rows = _score_row_count(schema)
    after_fingerprints = _score_fingerprints(schema, selected)

    findings = validate_scoring_shadow(
        before_score_rows=before_rows,
        after_score_rows=after_rows,
        before_score_fingerprints=before_fingerprints,
        after_score_fingerprints=after_fingerprints,
        results=results,
        rerun_fingerprints=rerun_fingerprints,
    )
    stop_the_line = any(finding.severity == "stop" for finding in findings)
    return ScoringShadowReport(
        mode="bounded_candidate_scoring_shadow",
        selection={
            "explicit_ciks": bool(explicit_ciks),
            "explicit_accessions": bool(explicit_accessions),
            "max_ciks": max_value,
            "rerun_idempotence": rerun_idempotence,
        },
        score_version_id=score_version_id,
        selected_ciks=selected,
        before_score_rows=before_rows,
        after_score_rows=after_rows,
        before_score_fingerprints=before_fingerprints,
        after_score_fingerprints=after_fingerprints,
        results=results,
        rerun_fingerprints=rerun_fingerprints,
        findings=findings,
        stop_the_line=stop_the_line,
    )


def validate_scoring_shadow(
    *,
    before_score_rows: int,
    after_score_rows: int,
    before_score_fingerprints: dict[str, str] | None = None,
    after_score_fingerprints: dict[str, str] | None = None,
    results: list[ScoringShadowResult],
    rerun_fingerprints: dict[str, str] | None = None,
) -> list[ScoringShadowFinding]:
    findings: list[ScoringShadowFinding] = []
    if after_score_rows != before_score_rows:
        findings.append(
            ScoringShadowFinding(
                code="unexpected_score_write",
                severity="stop",
                message="scoring-shadow changed dilution_scores row count",
                before={"rows": before_score_rows},
                after={"rows": after_score_rows},
            )
        )
    before_fingerprints = before_score_fingerprints or {}
    after_fingerprints = after_score_fingerprints or {}
    if before_fingerprints != after_fingerprints:
        findings.append(
            ScoringShadowFinding(
                code="unexpected_score_mutation",
                severity="stop",
                message="scoring-shadow changed existing dilution_scores rows for selected CIKs",
                before=before_fingerprints,
                after=after_fingerprints,
            )
        )

    for result in results:
        previous_rating = _score_rating(result.previous)
        candidate_rating = str(result.candidate.get("rating") or "Unknown")
        if previous_rating == "Unknown" and candidate_rating == "Low":
            findings.append(
                ScoringShadowFinding(
                    code="unknown_to_low_transition",
                    severity="stop",
                    message="candidate scoring would move an unscored/Unknown CIK to Low",
                    cik=result.cik,
                    before=result.previous,
                    after=result.candidate,
                )
            )
        required_missing = sorted(set(result.missing_inputs))
        if required_missing:
            findings.append(
                ScoringShadowFinding(
                    code="required_inputs_missing",
                    severity="stop",
                    message="candidate score is missing required canonical scoring inputs",
                    cik=result.cik,
                    before={"missing_inputs": required_missing},
                    after=result.candidate,
                )
            )
        if result.changed:
            findings.append(
                ScoringShadowFinding(
                    code="candidate_score_diff",
                    severity="warning",
                    message="candidate score differs from current stored score",
                    cik=result.cik,
                    before=result.previous,
                    after={"candidate": result.candidate, "sub_score_deltas": result.sub_score_deltas},
                )
            )
        if rerun_fingerprints is not None and rerun_fingerprints.get(result.cik) != result.functional_fingerprint:
            findings.append(
                ScoringShadowFinding(
                    code="non_idempotent_candidate_output",
                    severity="stop",
                    message="candidate scoring output changed on immediate rerun",
                    cik=result.cik,
                    before={"fingerprint": result.functional_fingerprint},
                    after={"fingerprint": rerun_fingerprints.get(result.cik)},
                )
            )
    return findings


def _score_shadow_results(
    *,
    schema: DilutionSchema,
    selected: list[str],
    score_version_id: str,
    price_feed: PriceFeed | None,
) -> list[ScoringShadowResult]:
    engine = DilutionScoringEngine(schema, price_feed=price_feed)
    version = engine.get_score_version(score_version_id)
    weights = version["weights"]
    results: list[ScoringShadowResult] = []
    for cik in selected:
        previous = _score_snapshot(schema.get_latest_dilution_score(cik))
        ticker = _ticker_for_cik(schema, cik, previous)
        missing_inputs = _missing_inputs(schema, cik)
        candidate = _candidate_snapshot(
            cik=cik,
            ticker=ticker,
            score_version_id=version["version_id"],
            weights=weights,
            offering_ability=engine.score_offering_ability(cik),
            dilution_pct=engine.score_dilution_pct(cik),
            offering_frequency=engine.score_offering_frequency(cik),
            cash_need=engine.score_cash_need(cik),
            warrant_exercise=engine.score_warrant_exercise_risk(cik, ticker=ticker),
        )
        deltas = _sub_score_deltas(previous, candidate)
        transition = f"{_score_rating(previous)}->{candidate.get('rating') or 'Unknown'}"
        changed = _score_changed(previous, candidate, deltas)
        fingerprint = _fingerprint(
            {
                "previous": previous,
                "candidate": candidate,
                "missing_inputs": missing_inputs,
                "sub_score_deltas": deltas,
            }
        )
        results.append(
            ScoringShadowResult(
                cik=cik,
                ticker=ticker,
                previous=previous,
                candidate=candidate,
                missing_inputs=missing_inputs,
                sub_score_deltas=deltas,
                rating_transition=transition,
                changed=changed,
                functional_fingerprint=fingerprint,
            )
        )
    return results


def _candidate_snapshot(
    *,
    cik: str,
    ticker: str | None,
    score_version_id: str,
    weights: dict[str, Any],
    offering_ability: dict[str, Any],
    dilution_pct: dict[str, Any],
    offering_frequency: dict[str, Any],
    cash_need: dict[str, Any],
    warrant_exercise: dict[str, Any],
) -> dict[str, Any]:
    sub_scores = {
        "offering_ability": offering_ability,
        "dilution_pct": dilution_pct,
        "offering_frequency": offering_frequency,
        "cash_need": cash_need,
        "warrant_exercise": warrant_exercise,
    }
    score_payload = {
        "offering_ability": offering_ability.get("score"),
        "dilution_pct": dilution_pct.get("score"),
        "offering_frequency": offering_frequency.get("score"),
        "cash_need": cash_need.get("score"),
        "warrant_exercise_risk": warrant_exercise.get("score"),
    }
    composite_score = _weighted_average(score_payload, weights)
    rating = DilutionScoringEngine._rating_from_score(composite_score)
    payload = {
        "cik": cik,
        "ticker": ticker,
        "rating": rating,
        "composite_score": composite_score,
        "score_version_id": score_version_id,
        "weights_sha256": _json_sha(weights),
        "score_payload_sha256": _json_sha(score_payload),
        "sub_scores": sub_scores,
    }
    payload["functional_fingerprint"] = _fingerprint(
        {
            "rating": payload["rating"],
            "composite_score": payload["composite_score"],
            "score_version_id": payload["score_version_id"],
            "weights_sha256": payload["weights_sha256"],
            "score_payload_sha256": payload["score_payload_sha256"],
            "sub_scores": sub_scores,
        }
    )
    return payload


def _score_snapshot(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    sub_scores = {
        "offering_ability": row.get("offering_ability"),
        "dilution_pct": row.get("dilution_pct"),
        "offering_frequency": row.get("offering_frequency"),
        "cash_need": row.get("cash_need"),
        "warrant_exercise_risk": row.get("warrant_exercise_risk"),
    }
    payload = {
        "score_id": row.get("score_id"),
        "cik": row.get("cik"),
        "ticker": row.get("ticker"),
        "rating": _score_rating(row),
        "composite_score": row.get("composite_score"),
        "score_version_id": row.get("score_version_id"),
        "effective_from": row.get("effective_from"),
        "effective_until": row.get("effective_until"),
        "weights_sha256": _json_field_sha(row.get("weights_json")),
        "raw_inputs_sha256": _json_field_sha(row.get("raw_inputs_json")),
        "sub_scores": sub_scores,
    }
    payload["functional_fingerprint"] = _fingerprint(
        {
            "rating": payload["rating"],
            "composite_score": payload["composite_score"],
            "score_version_id": payload["score_version_id"],
            "weights_sha256": payload["weights_sha256"],
            "raw_inputs_sha256": payload["raw_inputs_sha256"],
            "sub_scores": sub_scores,
        }
    )
    return payload


def _missing_inputs(schema: DilutionSchema, cik: str) -> list[str]:
    missing: list[str] = []
    issuer = schema.get_latest_issuer_state(cik)
    if not issuer:
        missing.append("issuer_state_missing")
    else:
        if _maybe_float(issuer.get("shares_outstanding")) is None:
            missing.append("shares_outstanding_missing")
        if _maybe_float(issuer.get("cash_on_hand")) is None or _maybe_float(issuer.get("burn_rate")) is None:
            missing.append("cash_need_inputs_missing")

    offerings = schema.list_offerings(cik)
    registrations = schema.list_registrations(cik)
    warrants = schema.list_warrants(cik)
    convertibles = schema.list_convertibles(cik)
    if not any((offerings, registrations, warrants, convertibles)):
        missing.append("no_financing_state")
    if offerings and not any(_maybe_float(row.get("shares_offered")) or _maybe_float(row.get("gross_proceeds")) or _maybe_float(row.get("price_per_share")) for row in offerings):
        missing.append("offering_terms_missing")
    if registrations and not any(
        _maybe_float(row.get("total_shares_registered"))
        or _maybe_float(row.get("shares_remaining"))
        or _maybe_float(row.get("total_dollar_registered"))
        or _maybe_float(row.get("dollar_remaining"))
        for row in registrations
    ):
        missing.append("registration_capacity_missing")
    if warrants and not any(_maybe_float(row.get("shares_underlying")) for row in warrants):
        missing.append("warrant_underlying_missing")
    if convertibles and not any(_has_convertible_canonical_terms(row) for row in convertibles):
        missing.append("convertible_terms_missing")
    return missing


def _has_convertible_canonical_terms(row: dict[str, Any]) -> bool:
    return any(
        (
            _maybe_float(row.get("conversion_price")) is not None,
            _maybe_float(row.get("conversion_ratio")) is not None,
            _maybe_float(row.get("principal_amount")) is not None,
            bool(str(row.get("maturity_date") or "").strip()),
        )
    )


def _sub_score_deltas(previous: dict[str, Any] | None, candidate: dict[str, Any]) -> dict[str, dict[str, Any]]:
    previous_scores = previous.get("sub_scores") if previous else {}
    candidate_scores = candidate.get("sub_scores") if isinstance(candidate.get("sub_scores"), dict) else {}
    mapping = {
        "offering_ability": "offering_ability",
        "dilution_pct": "dilution_pct",
        "offering_frequency": "offering_frequency",
        "cash_need": "cash_need",
        "warrant_exercise_risk": "warrant_exercise",
    }
    deltas: dict[str, dict[str, Any]] = {}
    for previous_key, candidate_key in mapping.items():
        before = _maybe_float(previous_scores.get(previous_key)) if isinstance(previous_scores, dict) else None
        raw_candidate = candidate_scores.get(candidate_key) if isinstance(candidate_scores, dict) else None
        after = _maybe_float(raw_candidate.get("score")) if isinstance(raw_candidate, dict) else None
        if before != after:
            deltas[previous_key] = {"before": before, "after": after}
    return deltas


def _score_changed(previous: dict[str, Any] | None, candidate: dict[str, Any], deltas: dict[str, dict[str, Any]]) -> bool:
    if previous is None:
        return True
    return (
        _score_rating(previous) != str(candidate.get("rating") or "Unknown")
        or _maybe_float(previous.get("composite_score")) != _maybe_float(candidate.get("composite_score"))
        or bool(deltas)
    )


def _ticker_for_cik(schema: DilutionSchema, cik: str, previous: dict[str, Any] | None) -> str | None:
    if previous and previous.get("ticker"):
        return str(previous["ticker"])
    issuer = schema.get_latest_issuer_state(cik)
    if issuer and issuer.get("ticker"):
        return str(issuer["ticker"])
    for rows in (schema.list_offerings(cik), schema.list_registrations(cik), schema.list_warrants(cik), schema.list_convertibles(cik)):
        for row in rows:
            ticker = str(row.get("ticker") or "").strip()
            if ticker:
                return ticker
    return None


def _select_current_score_ciks(schema: DilutionSchema, max_ciks: int) -> list[str]:
    rows = schema._conn.execute(
        """
        SELECT cik
        FROM dilution_scores
        WHERE effective_until IS NULL
        ORDER BY score_id DESC
        LIMIT ?
        """,
        (max_ciks,),
    ).fetchall()
    return _unique_normalized_strings([str(row["cik"] or "") for row in rows])


def _ciks_for_accessions(cache: CacheStore, accessions: list[str]) -> list[str]:
    if not accessions:
        return []
    placeholders = ",".join("?" for _ in accessions)
    rows = cache._conn.execute(
        f"""
        SELECT DISTINCT cik
        FROM filing_events
        WHERE accession IN ({placeholders})
          AND effective_until IS NULL
        ORDER BY cik ASC
        """,
        tuple(accessions),
    ).fetchall()
    return _unique_normalized_strings([str(row["cik"] or "") for row in rows])


def _score_row_count(schema: DilutionSchema) -> int:
    row = schema._conn.execute("SELECT COUNT(*) AS cnt FROM dilution_scores").fetchone()
    return int(row["cnt"] or 0) if row else 0


def _score_fingerprints(schema: DilutionSchema, ciks: list[str]) -> dict[str, str]:
    fingerprints: dict[str, str] = {}
    for cik in ciks:
        rows = schema._conn.execute(
            _SCORE_FINGERPRINT_QUERY,
            (cik,),
        ).fetchall()
        fingerprints[cik] = _fingerprint([_score_fingerprint_row(row) for row in rows])
    return fingerprints


def _score_fingerprint_row(row: dict[str, Any]) -> dict[str, Any]:
    return {column: row[column] for column in _SCORE_FINGERPRINT_COLUMNS}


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


def _maybe_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _json_field_sha(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return _json_sha(json.loads(text))
        except json.JSONDecodeError:
            return _json_sha(text)
    return _json_sha(value)


def _json_sha(value: Any) -> str:
    return _fingerprint(value)


def _weighted_average(score_payload: dict[str, Any], weights: dict[str, Any]) -> float:
    numeric_total = 0.0
    weight_total = 0.0
    for key, score_key in (
        ("offering_ability", "offering_ability"),
        ("dilution_pct", "dilution_pct"),
        ("offering_frequency", "offering_frequency"),
        ("cash_need", "cash_need"),
        ("warrant_exercise_risk", "warrant_exercise"),
    ):
        weight = float(weights.get(score_key, 0.0))
        if weight <= 0:
            continue
        numeric_total += float(score_payload.get(key) or 0.0) * weight
        weight_total += weight
    return float(numeric_total / weight_total) if weight_total > 0 else 0.0


def _fingerprint(payload: Any) -> str:
    encoded = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
