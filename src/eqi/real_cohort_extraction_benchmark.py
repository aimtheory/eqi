from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from time import perf_counter
from typing import Iterable, Literal, Sequence

from eqi.financing_terms_hydration import FinancingTermsExtractor
from eqi.lightweight_extraction_research import (
    ExtractionBenchmarkVariant,
    LightweightSpanExtractor,
    TableSectionSpanExtractor,
)


BenchmarkBucket = Literal["registration_capacity_missing", "offering_terms_missing"]

_DEFAULT_BUCKETS: tuple[BenchmarkBucket, ...] = (
    "registration_capacity_missing",
    "offering_terms_missing",
)
_FIELD_BY_BUCKET: dict[BenchmarkBucket, tuple[str, ...]] = {
    "registration_capacity_missing": (
        "registration.total_shares_registered",
        "registration.total_dollar_registered",
        "registration.dollar_remaining",
    ),
    "offering_terms_missing": (
        "offering.shares_offered",
        "offering.price_per_share",
        "offering.gross_proceeds",
    ),
}


@dataclass(frozen=True)
class TaxonomyCase:
    bucket: BenchmarkBucket
    blocker_class: str
    accession: str
    cik: str | None
    filed_date: str | None
    form_type: str | None
    snippets: tuple[str, ...]


@dataclass(frozen=True)
class DocumentRecord:
    accession: str
    status: str | None
    text_path: Path | None
    raw_path: Path | None
    sha256: str | None


@dataclass(frozen=True)
class VariantResult:
    variant: ExtractionBenchmarkVariant
    accepted_fields: dict[str, float]
    candidate_count: int
    provenance_validated: bool
    runtime_ms: float
    source_kind: str


def load_taxonomy_cases(
    taxonomy_path: Path,
    *,
    buckets: Sequence[BenchmarkBucket] = _DEFAULT_BUCKETS,
    max_per_class: int | None = None,
) -> tuple[TaxonomyCase, ...]:
    data = json.loads(taxonomy_path.read_text(encoding="utf-8"))
    samples = data.get("samples")
    if not isinstance(samples, dict):
        raise ValueError("taxonomy artifact must include object field 'samples'")

    cases: list[TaxonomyCase] = []
    for bucket in buckets:
        classes = samples.get(bucket)
        if not isinstance(classes, dict):
            continue
        for blocker_class, rows in sorted(classes.items()):
            if not isinstance(rows, list):
                continue
            selected = rows[:max_per_class] if max_per_class is not None else rows
            for row in selected:
                if not isinstance(row, dict):
                    continue
                accession = str(row.get("accession") or "").strip()
                if not accession:
                    continue
                snippets = row.get("snippets")
                cases.append(
                    TaxonomyCase(
                        bucket=bucket,
                        blocker_class=str(blocker_class),
                        accession=accession,
                        cik=_optional_str(row.get("cik")),
                        filed_date=_optional_str(row.get("filed_date")),
                        form_type=_optional_str(row.get("form_type")),
                        snippets=tuple(str(snippet) for snippet in snippets) if isinstance(snippets, list) else (),
                    )
                )
    return tuple(cases)


def run_real_cohort_benchmark(
    *,
    taxonomy_path: Path,
    db_path: Path,
    data_root: Path,
    output_dir: Path | None = None,
    max_per_class: int | None = None,
    run_id: str | None = None,
) -> dict[str, object]:
    run_id = run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    cases = load_taxonomy_cases(taxonomy_path, max_per_class=max_per_class)
    db_uri = f"file:{db_path}?mode=ro"
    conn = sqlite3.connect(db_uri, uri=True)
    try:
        case_results = [_benchmark_case(conn, case, data_root=data_root) for case in cases]
    finally:
        conn.close()

    payload: dict[str, object] = {
        "run_id": run_id,
        "mode": "real_cohort_extraction_benchmark",
        "inputs": {
            "taxonomy_path": str(taxonomy_path),
            "taxonomy_sha256": _file_sha256(taxonomy_path),
            "db_path": str(db_path),
            "data_root": str(data_root),
            "max_per_class": max_per_class,
        },
        "counts": _counts(case_results),
        "variant_metrics": _variant_metrics(case_results),
        "variant_metrics_by_bucket": _variant_metrics_by_bucket(case_results),
        "cases": case_results,
    }
    payload["hybrid_decision"] = _hybrid_decision(payload)
    payload["recommendation"] = _recommendation(payload)
    payload["payload_sha256"] = _canonical_sha256(payload)

    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        artifact_path = output_dir / f"real-cohort-extraction-benchmark-{run_id}.json"
        _atomic_write_json(artifact_path, payload)
        payload["artifact_path"] = str(artifact_path)
        payload["artifact_sha256"] = _file_sha256(artifact_path)
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run read-only EQI extraction benchmark over #106 blocker samples")
    parser.add_argument("--taxonomy", required=True, type=Path, help="Path to #106 blocker taxonomy JSON")
    parser.add_argument("--db", default=Path(".eqi-data/eqi.sqlite"), type=Path, help="Path to EQI SQLite DB")
    parser.add_argument("--data-root", default=Path(".eqi-data"), type=Path, help="EQI data root used to resolve cached filing paths")
    parser.add_argument("--output-dir", type=Path, help="Optional directory for timestamped JSON artifact")
    parser.add_argument("--max-per-class", type=int, help="Optional maximum rows per taxonomy class")
    parser.add_argument("--run-id", help="Optional deterministic run id for tests/reproducibility")
    args = parser.parse_args(argv)

    result = run_real_cohort_benchmark(
        taxonomy_path=args.taxonomy,
        db_path=args.db,
        data_root=args.data_root,
        output_dir=args.output_dir,
        max_per_class=args.max_per_class,
        run_id=args.run_id,
    )
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0


def _benchmark_case(conn: sqlite3.Connection, case: TaxonomyCase, *, data_root: Path) -> dict[str, object]:
    doc = _document_for_accession(conn, case.accession, data_root=data_root)
    base: dict[str, object] = {
        "accession": case.accession,
        "bucket": case.bucket,
        "blocker_class": case.blocker_class,
        "cik": case.cik,
        "filed_date": case.filed_date,
        "form_type": case.form_type,
        "document_status": doc.status if doc else None,
        "document_sha256": doc.sha256 if doc else None,
    }
    if doc is None:
        return {**base, "status": "missing_document", "variants": {}}

    primary_text = _read_optional_text(doc.text_path)
    raw_text = _read_optional_text(doc.raw_path)
    if primary_text is None and raw_text is None:
        return {**base, "status": "missing_text", "variants": {}}

    variants = {
        "full_text": _run_variant("full_text", primary_text or raw_text or ""),
        "span_window": _run_variant("span_window", primary_text or raw_text or ""),
        "table_section": _run_variant("table_section", raw_text or primary_text or ""),
    }
    fields = _FIELD_BY_BUCKET[case.bucket]
    return {
        **base,
        "status": "benchmarked",
        "source_paths": {
            "text_path": str(doc.text_path) if doc.text_path else None,
            "raw_path": str(doc.raw_path) if doc.raw_path else None,
        },
        "expected_field_family": fields,
        "variants": {variant: _variant_to_json(result, fields) for variant, result in variants.items()},
    }


def _document_for_accession(conn: sqlite3.Connection, accession: str, *, data_root: Path) -> DocumentRecord | None:
    row = conn.execute(
        "select accession, status, text_path, raw_path, sha256 from filing_documents where accession = ?",
        (accession,),
    ).fetchone()
    if row is None:
        return None
    return DocumentRecord(
        accession=str(row[0]),
        status=_optional_str(row[1]),
        text_path=_resolve_cached_path(_optional_str(row[2]), data_root=data_root),
        raw_path=_resolve_cached_path(_optional_str(row[3]), data_root=data_root),
        sha256=_optional_str(row[4]),
    )


def _run_variant(variant: ExtractionBenchmarkVariant, text: str) -> VariantResult:
    started = perf_counter()
    if variant == "full_text":
        accepted_fields = _extract_full_text_fields(text)
        candidate_count = 0
        provenance_validated = False
    else:
        extractor = TableSectionSpanExtractor() if variant == "table_section" else LightweightSpanExtractor()
        result = extractor.extract(text)
        accepted_fields = result.accepted_fields()
        candidate_count = len(result.candidates)
        provenance_validated = bool(result.candidates) and all(candidate.span.validates_against(text) for candidate in result.candidates)
    return VariantResult(
        variant=variant,
        accepted_fields=accepted_fields,
        candidate_count=candidate_count,
        provenance_validated=provenance_validated,
        runtime_ms=(perf_counter() - started) * 1000.0,
        source_kind="raw" if variant == "table_section" else "primary",
    )


def _variant_to_json(result: VariantResult, expected_fields: Sequence[str]) -> dict[str, object]:
    accepted_expected = {
        field: result.accepted_fields[field]
        for field in expected_fields
        if field in result.accepted_fields
    }
    return {
        "source_kind": result.source_kind,
        "accepted_fields": result.accepted_fields,
        "accepted_expected_fields": accepted_expected,
        "accepted_expected_count": len(accepted_expected),
        "abstained_expected_count": len(expected_fields) - len(accepted_expected),
        "candidate_count": result.candidate_count,
        "provenance_validated": result.provenance_validated,
        "runtime_ms": result.runtime_ms,
    }


def _variant_metrics(case_results: Sequence[dict[str, object]]) -> dict[str, object]:
    metrics: dict[str, object] = {}
    for variant in ("full_text", "span_window", "table_section"):
        metrics[variant] = _metrics_for_rows(list(_variant_rows(case_results, variant)))
    return metrics


def _variant_metrics_by_bucket(case_results: Sequence[dict[str, object]]) -> dict[str, object]:
    metrics: dict[str, object] = {}
    for bucket in _DEFAULT_BUCKETS:
        bucket_cases = [case for case in case_results if case.get("bucket") == bucket]
        metrics[bucket] = {
            variant: _metrics_for_rows(list(_variant_rows(bucket_cases, variant)))
            for variant in ("full_text", "span_window", "table_section")
        }
    return metrics


def _metrics_for_rows(rows: Sequence[dict[str, object]]) -> dict[str, object]:
    runtimes = [_float_field(row, "runtime_ms") for row in rows]
    accepted_cases = sum(1 for row in rows if _int_field(row, "accepted_expected_count") > 0)
    return {
        "benchmarked_cases": len(rows),
        "accepted_cases": accepted_cases,
        "abstained_cases": len(rows) - accepted_cases,
        "accepted_expected_fields": sum(_int_field(row, "accepted_expected_count") for row in rows),
        "candidate_count": sum(_int_field(row, "candidate_count") for row in rows),
        "provenance_validated_cases": sum(1 for row in rows if bool(row["provenance_validated"])),
        "p95_runtime_ms": _percentile_95(runtimes),
    }


def _variant_rows(case_results: Sequence[dict[str, object]], variant: str) -> Iterable[dict[str, object]]:
    for case in case_results:
        variants = case.get("variants")
        if not isinstance(variants, dict):
            continue
        row = variants.get(variant)
        if isinstance(row, dict):
            yield row


def _counts(case_results: Sequence[dict[str, object]]) -> dict[str, object]:
    by_status: dict[str, int] = {}
    by_bucket: dict[str, int] = {}
    by_class: dict[str, int] = {}
    for case in case_results:
        status = str(case.get("status"))
        bucket = str(case.get("bucket"))
        blocker_class = str(case.get("blocker_class"))
        by_status[status] = by_status.get(status, 0) + 1
        by_bucket[bucket] = by_bucket.get(bucket, 0) + 1
        by_class[f"{bucket}:{blocker_class}"] = by_class.get(f"{bucket}:{blocker_class}", 0) + 1
    return {
        "cases": len(case_results),
        "by_status": by_status,
        "by_bucket": by_bucket,
        "by_class": by_class,
    }


def _hybrid_decision(payload: dict[str, object]) -> dict[str, object]:
    metrics_by_bucket = payload.get("variant_metrics_by_bucket")
    if not isinstance(metrics_by_bucket, dict):
        return {"status": "unavailable", "reason": "bucket metrics unavailable"}

    decisions: dict[str, object] = {}
    for bucket in _DEFAULT_BUCKETS:
        bucket_metrics = metrics_by_bucket.get(bucket)
        if not isinstance(bucket_metrics, dict):
            decisions[bucket] = {"status": "unavailable", "reason": "bucket metrics missing"}
            continue

        span = bucket_metrics.get("span_window")
        table = bucket_metrics.get("table_section")
        full_text = bucket_metrics.get("full_text")
        if not isinstance(span, dict) or not isinstance(table, dict) or not isinstance(full_text, dict):
            decisions[bucket] = {"status": "unavailable", "reason": "variant metrics missing"}
            continue

        benchmarked_cases = _int_field(span, "benchmarked_cases")
        if benchmarked_cases <= 0:
            decisions[bucket] = {
                "status": "unavailable",
                "preferred_variant": None,
                "reason": "no benchmarked cases for bucket",
                "benchmarked_cases": 0,
            }
            continue

        span_accepted = _int_field(span, "accepted_cases")
        table_accepted = _int_field(table, "accepted_cases")
        full_text_accepted = _int_field(full_text, "accepted_cases")
        if bucket == "registration_capacity_missing" and table_accepted > span_accepted:
            decisions[bucket] = {
                "status": "review_candidate",
                "preferred_variant": "table_section",
                "reason": "table_section accepted more registration-capacity cases than span_window while preserving source-table provenance",
                "accepted_cases": table_accepted,
                "span_window_accepted_cases": span_accepted,
                "full_text_review_only_cases": full_text_accepted,
                "provenance_validated_cases": _int_field(table, "provenance_validated_cases"),
            }
        elif bucket == "offering_terms_missing" and span_accepted >= table_accepted:
            decisions[bucket] = {
                "status": "keep_span_window",
                "preferred_variant": "span_window",
                "reason": "span_window matched or exceeded table_section accepted offering-term cases on this cohort",
                "accepted_cases": span_accepted,
                "table_section_accepted_cases": table_accepted,
                "full_text_review_only_cases": full_text_accepted,
                "provenance_validated_cases": _int_field(span, "provenance_validated_cases"),
            }
        else:
            decisions[bucket] = {
                "status": "review_required",
                "preferred_variant": None,
                "reason": "bucket metrics do not support a deterministic default variant",
                "span_window_accepted_cases": span_accepted,
                "table_section_accepted_cases": table_accepted,
                "full_text_review_only_cases": full_text_accepted,
            }

    return {
        "status": "computed",
        "decisions": decisions,
        "guardrail": "full_text accepted cases are review-only because they do not carry benchmark span provenance",
    }


def _recommendation(payload: dict[str, object]) -> str:
    hybrid = payload.get("hybrid_decision")
    if isinstance(hybrid, dict):
        decisions = hybrid.get("decisions")
        if isinstance(decisions, dict):
            registration = decisions.get("registration_capacity_missing")
            offering = decisions.get("offering_terms_missing")
            if isinstance(registration, dict) and isinstance(offering, dict):
                if (
                    registration.get("preferred_variant") == "table_section"
                    and offering.get("preferred_variant") == "span_window"
                ):
                    return "Use a hybrid review path: table-section is the deterministic review candidate for registration capacity, while span-window remains preferred for offering terms; do not promote benchmark outputs to canonical data without parser tests and readiness/shadow evidence."

    metrics = payload.get("variant_metrics")
    if not isinstance(metrics, dict):
        return "No recommendation: metrics unavailable."
    span = metrics.get("span_window")
    table = metrics.get("table_section")
    if not isinstance(span, dict) or not isinstance(table, dict):
        return "No recommendation: variant metrics incomplete."
    table_accepted = int(table.get("accepted_cases") or 0)
    span_accepted = int(span.get("accepted_cases") or 0)
    if table_accepted > span_accepted:
        return "Table-section extraction produced additional accepted cases; review per-case provenance before promoting deterministic parser changes."
    return "Table-section extraction did not improve accepted-case count over span-window extraction on this cohort; prioritize retrieval/classification review before model dependencies."


def _extract_full_text_fields(text: str) -> dict[str, float]:
    parser = FinancingTermsExtractor()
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


def _resolve_cached_path(path_value: str | None, *, data_root: Path) -> Path | None:
    if not path_value:
        return None
    path = Path(path_value)
    if path.is_absolute():
        return path
    if path.parts and path.parts[0] == data_root.name:
        return data_root.parent / path
    return data_root / path


def _read_optional_text(path: Path | None) -> str | None:
    if path is None or not path.exists():
        return None
    text = path.read_text(encoding="utf-8", errors="replace")
    return text if text.strip() else None


def _atomic_write_json(path: Path, payload: dict[str, object]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
    tmp.replace(path)


def _canonical_sha256(payload: dict[str, object]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _percentile_95(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    sorted_values = sorted(values)
    index = min(len(sorted_values) - 1, int(len(sorted_values) * 0.95))
    return sorted_values[index]


def _optional_str(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _float_field(row: dict[str, object], key: str) -> float:
    value = row.get(key)
    if isinstance(value, int | float | str):
        return float(value)
    return 0.0


def _int_field(row: dict[str, object], key: str) -> int:
    value = row.get(key)
    if isinstance(value, int | float | str):
        return int(value)
    return 0


if __name__ == "__main__":
    sys.exit(main())
