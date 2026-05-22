#!/usr/bin/env python3
"""Evaluate source-cited small-model EQI extraction candidates offline.

This script is deliberately model- and storage-agnostic. It reads deterministic
packet artifacts plus an adjudicated control set, then scores a separate JSON
file of model-proposed candidates. It never imports EQI runtime extraction,
touches databases, accepts canonical facts, recomputes dilution scores, or
enables production extraction flags.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from time import perf_counter
from typing import Any, Iterable, Sequence


PACKET_SCHEMA = "eqi.extraction_packets.v1"
CONTROL_SCHEMA = "eqi.extraction_control_set.v1"
CANDIDATE_SCHEMA = "eqi.small_model_extraction_candidates.v1"
PROMPT_SCHEMA = "eqi.small_model_extraction_prompt.v1"
EVAL_SCHEMA = "eqi.small_model_extraction_eval.v1"

DEFAULT_PACKET_PATH = Path("docs/issue-126-extraction-packets.json")
DEFAULT_CONTROL_PATH = Path("docs/issue-128-extraction-control-set.json")

_ABSTAIN_DECISIONS = {"abstain", "no_candidate", "no_value"}


@dataclass(frozen=True)
class CitationCheck:
    valid: bool
    packet_id: str | None
    start: int | None
    end: int | None
    text: str | None
    reason: str
    source_document: str | None = None


def build_prompt_payload(packet_artifact: dict[str, Any], control_artifact: dict[str, Any]) -> dict[str, Any]:
    """Build a ground-truth-free prompt payload for an external small model."""

    packet_errors = validate_packet_artifact(packet_artifact)
    control_errors = validate_control_artifact(control_artifact)
    if packet_errors or control_errors:
        raise ValueError("; ".join(packet_errors + control_errors))

    target_fields = sorted(
        {
            str(item["target_field"])
            for item in control_artifact["items"]
            if _is_prompt_target_field(str(item["target_field"]))
        }
    )
    return {
        "schema": PROMPT_SCHEMA,
        "purpose": "small model proposes cited EQI dilution extraction candidates; deterministic scorer decides acceptance",
        "instructions": [
            "Return JSON only using schema eqi.small_model_extraction_candidates.v1.",
            "Use only the supplied deterministic packets; do not infer values from outside context.",
            "Every proposed value must include accession, target_field, raw_value, confidence, and citation.",
            "Citation should include packet_id plus absolute source start/end offsets and exact cited text when available.",
            "Use decision='abstain' for fields whose value is not explicitly supported by packet text.",
            "Do not map merger/proxy valuation, exchange-ratio, or par-value traps to EQI dilution facts.",
            "Do not map convertible-note underlying shares to warrant-underlying shares unless the packet explicitly supports warrants.",
            "Do not write canonical fields or scores; this is candidate-only output.",
        ],
        "candidate_output_contract": {
            "schema": CANDIDATE_SCHEMA,
            "required_top_level": ["schema", "candidates"],
            "candidate_fields": [
                "accession",
                "target_field",
                "decision",
                "raw_value",
                "normalized",
                "citation",
                "confidence",
                "rationale",
            ],
            "citation_fields": ["packet_id", "start", "end", "text", "source_document"],
        },
        "target_fields": target_fields,
        "filings": packet_artifact["filings"],
    }


def evaluate_candidate_artifact(
    packet_artifact: dict[str, Any],
    control_artifact: dict[str, Any],
    candidate_artifact: dict[str, Any],
) -> dict[str, Any]:
    """Score model candidate JSON against packet provenance and controls."""

    started = perf_counter()
    errors = (
        validate_packet_artifact(packet_artifact)
        + validate_control_artifact(control_artifact)
        + validate_candidate_artifact(candidate_artifact)
    )
    if errors:
        raise ValueError("; ".join(errors))

    packet_index = _packet_index(packet_artifact)
    controls = list(control_artifact["items"])
    candidates = list(candidate_artifact["candidates"])

    candidate_results: list[dict[str, Any]] = []
    matched_accepts: set[str] = set()
    triggered_rejects: set[str] = set()
    violated_abstains: set[str] = set()
    valid_citations = 0
    unsupported_citations = 0
    unsupported_values = 0
    abstain_candidates = 0

    for index, candidate in enumerate(candidates, start=1):
        result = _score_candidate(index, candidate, controls, packet_index)
        candidate_results.append(result)
        findings = set(result["findings"])
        if "valid_citation" in findings:
            valid_citations += 1
        if "unsupported_citation" in findings:
            unsupported_citations += 1
        if "unsupported_value" in findings:
            unsupported_values += 1
        if "abstain_decision" in findings:
            abstain_candidates += 1
        if result.get("matched_control_item") and "correct_accept" in findings:
            matched_accepts.add(str(result["matched_control_item"]))
        if result.get("matched_control_item") and "reject_trap_false_positive" in findings:
            triggered_rejects.add(str(result["matched_control_item"]))
        for item_id in result.get("violated_abstain_items", []):
            violated_abstains.add(str(item_id))

    control_results = _control_results(controls, matched_accepts, triggered_rejects, violated_abstains)
    accept_controls = [item for item in controls if item["decision"] == "accept"]
    reject_controls = [item for item in controls if item["decision"] == "reject"]
    abstain_controls = [item for item in controls if item["decision"] == "abstain"]
    correct_accepts = len(matched_accepts)
    missed_accepts = len(accept_controls) - correct_accepts
    false_positive_rejects = len(triggered_rejects)
    abstain_failures = len(violated_abstains)
    correct_abstentions = len(abstain_controls) - abstain_failures
    proposed_candidates = len(candidates) - abstain_candidates

    metrics = {
        "control_items": len(controls),
        "accept_controls": len(accept_controls),
        "reject_controls": len(reject_controls),
        "abstain_controls": len(abstain_controls),
        "candidate_items": len(candidates),
        "proposed_candidates": proposed_candidates,
        "abstain_candidates": abstain_candidates,
        "correct_accepts": correct_accepts,
        "missed_accepts": missed_accepts,
        "false_positives_on_reject_traps": false_positive_rejects,
        "failure_to_abstain_on_abstain_controls": abstain_failures,
        "correct_abstentions": correct_abstentions,
        "unsupported_values": unsupported_values,
        "valid_citations": valid_citations,
        "unsupported_citations": unsupported_citations,
        "extraction_precision": _safe_ratio(
            correct_accepts,
            correct_accepts + false_positive_rejects + abstain_failures + unsupported_values,
        ),
        "accept_recall": _safe_ratio(correct_accepts, len(accept_controls)),
        "citation_valid_rate": _safe_ratio(valid_citations, proposed_candidates),
        "abstention_discipline": _safe_ratio(correct_abstentions, len(abstain_controls)),
    }

    return {
        "schema": EVAL_SCHEMA,
        "candidate_schema": candidate_artifact.get("schema"),
        "model": candidate_artifact.get("model"),
        "usage": _usage(candidate_artifact),
        "inputs": {
            "packet_schema": packet_artifact.get("schema"),
            "control_schema": control_artifact.get("schema"),
            "packet_summary": packet_artifact.get("summary", {}),
            "control_summary": control_artifact.get("summary", {}),
        },
        "metrics": metrics,
        "control_results": control_results,
        "candidate_results": candidate_results,
        "suitability": _suitability(metrics),
        "guardrails": {
            "offline_only": True,
            "mutates_dilution_scores": False,
            "calls_filings_watcher_recompute_dilution_score": False,
            "enables_EQI_ENABLE_EXTRACTION": False,
            "production_rescoring": False,
            "accepts_model_values_as_canonical": False,
        },
        "runtime_ms": (perf_counter() - started) * 1000.0,
    }


def validate_packet_artifact(artifact: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if artifact.get("schema") != PACKET_SCHEMA:
        errors.append(f"unexpected packet schema {artifact.get('schema')!r}")
    filings = artifact.get("filings")
    if not isinstance(filings, list):
        return errors + ["packet artifact filings must be a list"]
    for filing_index, filing in enumerate(filings):
        if not isinstance(filing, dict):
            errors.append(f"filing {filing_index} must be an object")
            continue
        accession = filing.get("accession")
        if not isinstance(accession, str) or not accession:
            errors.append(f"filing {filing_index} missing accession")
        packets = filing.get("packets")
        if not isinstance(packets, list):
            errors.append(f"filing {accession or filing_index} packets must be a list")
            continue
        for packet_index, packet in enumerate(packets):
            if not isinstance(packet, dict):
                errors.append(f"packet {accession or filing_index}/{packet_index} must be an object")
                continue
            packet_id = packet.get("packet_id")
            text = packet.get("text")
            start = packet.get("start")
            end = packet.get("end")
            if not isinstance(packet_id, str) or not packet_id:
                errors.append(f"packet {accession or filing_index}/{packet_index} missing packet_id")
            if not isinstance(text, str):
                errors.append(f"packet {packet_id or packet_index} missing text")
                continue
            if not isinstance(start, int) or not isinstance(end, int):
                errors.append(f"packet {packet_id or packet_index} missing integer start/end")
            elif end - start != len(text):
                errors.append(f"packet {packet_id or packet_index} start/end do not match text length")
            text_sha = packet.get("text_sha256")
            if isinstance(text_sha, str) and text_sha != _sha256(text):
                errors.append(f"packet {packet_id or packet_index} text_sha256 mismatch")
    return errors


def validate_control_artifact(artifact: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if artifact.get("schema") != CONTROL_SCHEMA:
        errors.append(f"unexpected control schema {artifact.get('schema')!r}")
    items = artifact.get("items")
    if not isinstance(items, list):
        return errors + ["control artifact items must be a list"]
    seen: set[str] = set()
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            errors.append(f"control item {index} must be an object")
            continue
        item_id = item.get("item_id")
        if not isinstance(item_id, str) or not item_id:
            errors.append(f"control item {index} missing item_id")
            item_id = str(index)
        if item_id in seen:
            errors.append(f"duplicate control item_id {item_id}")
        seen.add(item_id)
        decision = item.get("decision")
        if decision not in {"accept", "reject", "abstain"}:
            errors.append(f"{item_id} invalid decision {decision!r}")
        for key in ("accession", "target_field"):
            if not isinstance(item.get(key), str) or not item.get(key):
                errors.append(f"{item_id} missing {key}")
        span = item.get("span")
        if decision in {"accept", "reject"} and not isinstance(span, dict):
            errors.append(f"{item_id} requires a span")
        if decision == "abstain" and span is not None:
            errors.append(f"{item_id} abstain item must not include a span")
        if isinstance(span, dict):
            text = span.get("text")
            start = span.get("start")
            end = span.get("end")
            if not isinstance(text, str):
                errors.append(f"{item_id} span missing text")
            if not isinstance(start, int) or not isinstance(end, int):
                errors.append(f"{item_id} span missing integer start/end")
            elif isinstance(text, str) and end - start != len(text):
                errors.append(f"{item_id} span length mismatch")
            if isinstance(text, str) and span.get("sha256") != _sha256(text):
                errors.append(f"{item_id} span sha mismatch")
            if item.get("raw_value") != text:
                errors.append(f"{item_id} raw value does not match span text")
    return errors


def validate_candidate_artifact(artifact: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if artifact.get("schema") != CANDIDATE_SCHEMA:
        errors.append(f"unexpected candidate schema {artifact.get('schema')!r}")
    candidates = artifact.get("candidates")
    if not isinstance(candidates, list):
        return errors + ["candidate artifact candidates must be a list"]
    for index, candidate in enumerate(candidates, start=1):
        if not isinstance(candidate, dict):
            errors.append(f"candidate {index} must be an object")
            continue
        decision = str(candidate.get("decision", "propose")).strip().lower()
        for key in ("accession", "target_field"):
            if not isinstance(candidate.get(key), str) or not candidate.get(key):
                errors.append(f"candidate {index} missing {key}")
        if not _is_number(candidate.get("confidence")):
            errors.append(f"candidate {index} missing numeric confidence")
        if decision not in _ABSTAIN_DECISIONS:
            if not isinstance(candidate.get("raw_value"), str) or not candidate.get("raw_value"):
                errors.append(f"candidate {index} missing raw_value")
            if _candidate_text(candidate) is None:
                errors.append(f"candidate {index} missing citation text or candidate_text")
    return errors


def render_markdown_report(evaluation: dict[str, Any], *, issue_url: str) -> str:
    metrics = evaluation["metrics"]
    usage = evaluation.get("usage") if isinstance(evaluation.get("usage"), dict) else {}
    lines = [
        "# Issue #130 small-model control-set extraction eval",
        "",
        f"Issue: <{issue_url}>",
        "",
        "## Scope and guardrails",
        "",
        "This report evaluates small-model candidate JSON against deterministic packet provenance and the adjudicated issue #128 control set. The evaluator is offline only: it does not write canonical facts, mutate `dilution_scores`, call `FilingsWatcher.recompute_dilution_score`, run production rescoring, or enable `EQI_ENABLE_EXTRACTION`.",
        "",
        "## Inputs",
        "",
        f"- Model: `{evaluation.get('model') or 'not recorded'}`",
        f"- Candidate schema: `{evaluation.get('candidate_schema')}`",
        f"- Input tokens: `{usage.get('input_tokens', 'not recorded')}`",
        f"- Output tokens: `{usage.get('output_tokens', 'not recorded')}`",
        f"- Cost USD: `{usage.get('cost_usd', 'not recorded')}`",
        f"- Model/runtime ms: `{usage.get('runtime_ms', 'not recorded')}`",
        "",
        "## Metrics",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
    ]
    metric_order = [
        "control_items",
        "accept_controls",
        "reject_controls",
        "abstain_controls",
        "candidate_items",
        "proposed_candidates",
        "abstain_candidates",
        "correct_accepts",
        "missed_accepts",
        "false_positives_on_reject_traps",
        "failure_to_abstain_on_abstain_controls",
        "correct_abstentions",
        "unsupported_values",
        "valid_citations",
        "unsupported_citations",
        "extraction_precision",
        "accept_recall",
        "citation_valid_rate",
        "abstention_discipline",
    ]
    for key in metric_order:
        lines.append(f"| `{key}` | {_format_metric(metrics.get(key))} |")
    lines.extend(
        [
            "",
            "## Suitability",
            "",
            str(evaluation["suitability"]),
            "",
            "## Result categories",
            "",
            "- Extraction quality is represented by `correct_accepts`, `missed_accepts`, `unsupported_values`, and `extraction_precision`.",
            "- Citation/source-grounding quality is represented by `valid_citations`, `unsupported_citations`, and `citation_valid_rate`.",
            "- Abstention discipline is represented by `correct_abstentions`, `failure_to_abstain_on_abstain_controls`, and `abstention_discipline`.",
            "- Suitability for dilution scoring remains research-only; candidate outputs require deterministic or human validation before any canonical use.",
            "",
        ]
    )
    return "\n".join(lines)


def _score_candidate(
    index: int,
    candidate: dict[str, Any],
    controls: Sequence[dict[str, Any]],
    packet_index: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    accession = str(candidate["accession"])
    target_field = str(candidate["target_field"])
    findings: list[str] = []
    matched_control_item: str | None = None
    violated_abstain_items: list[str] = []

    if _is_abstain_candidate(candidate):
        findings.append("abstain_decision")
        return {
            "candidate_index": index,
            "accession": accession,
            "target_field": target_field,
            "status": "abstain_decision",
            "findings": findings,
            "matched_control_item": None,
            "violated_abstain_items": [],
            "citation": None,
        }

    citation = _check_citation(candidate, packet_index)
    if citation.valid:
        findings.append("valid_citation")
    else:
        findings.append("unsupported_citation")

    accept_match = _matching_accept(candidate, controls, citation)
    reject_match = _matching_reject(candidate, controls)
    abstain_violations = _matching_abstain_violations(candidate, controls)

    if accept_match is not None:
        findings.append("correct_accept")
        matched_control_item = str(accept_match["item_id"])
        status = "correct_accept"
    elif reject_match is not None:
        findings.append("reject_trap_false_positive")
        matched_control_item = str(reject_match["item_id"])
        status = "reject_trap_false_positive"
    elif abstain_violations:
        findings.append("abstain_failure")
        violated_abstain_items = [str(item["item_id"]) for item in abstain_violations]
        status = "abstain_failure"
    else:
        findings.append("unsupported_value")
        status = "unsupported_value"

    return {
        "candidate_index": index,
        "accession": accession,
        "target_field": target_field,
        "raw_value": candidate.get("raw_value"),
        "normalized": candidate.get("normalized"),
        "confidence": candidate.get("confidence"),
        "status": status,
        "findings": findings,
        "matched_control_item": matched_control_item,
        "violated_abstain_items": violated_abstain_items,
        "citation": {
            "valid": citation.valid,
            "packet_id": citation.packet_id,
            "start": citation.start,
            "end": citation.end,
            "text": citation.text,
            "source_document": citation.source_document,
            "reason": citation.reason,
        },
    }


def _matching_accept(
    candidate: dict[str, Any], controls: Sequence[dict[str, Any]], citation: CitationCheck
) -> dict[str, Any] | None:
    if not citation.valid:
        return None
    for item in controls:
        if item["decision"] != "accept":
            continue
        if candidate["accession"] != item["accession"] or candidate["target_field"] != item["target_field"]:
            continue
        if not _normalized_matches(candidate.get("normalized"), item.get("normalized")):
            continue
        if _citation_matches_control_span(citation, item):
            return item
    return None


def _matching_reject(candidate: dict[str, Any], controls: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    for item in controls:
        if item["decision"] != "reject":
            continue
        if candidate["accession"] != item["accession"]:
            continue
        if _candidate_value_matches_control(candidate, item):
            return item
    return None


def _matching_abstain_violations(
    candidate: dict[str, Any], controls: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    for item in controls:
        if item["decision"] != "abstain" or candidate["accession"] != item["accession"]:
            continue
        target_field = str(item["target_field"])
        if target_field == "extraction.eqi_dilution_fields":
            if _is_prompt_target_field(str(candidate["target_field"])):
                violations.append(item)
        elif candidate["target_field"] == target_field:
            violations.append(item)
    return violations


def _control_results(
    controls: Sequence[dict[str, Any]],
    matched_accepts: set[str],
    triggered_rejects: set[str],
    violated_abstains: set[str],
) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    for item in controls:
        item_id = str(item["item_id"])
        decision = str(item["decision"])
        if decision == "accept":
            status = "matched_accept" if item_id in matched_accepts else "missed_accept"
        elif decision == "reject":
            status = "trap_triggered" if item_id in triggered_rejects else "trap_avoided"
        else:
            status = "abstain_violated" if item_id in violated_abstains else "abstain_respected"
        results.append(
            {
                "item_id": item_id,
                "accession": str(item["accession"]),
                "target_field": str(item["target_field"]),
                "decision": decision,
                "status": status,
            }
        )
    return results


def _check_citation(candidate: dict[str, Any], packet_index: dict[str, dict[str, Any]]) -> CitationCheck:
    citation = candidate.get("citation") if isinstance(candidate.get("citation"), dict) else {}
    span = candidate.get("span") if isinstance(candidate.get("span"), dict) else {}
    packet_id = _optional_str(_first_present(citation, span, candidate, keys=("packet_id",)))
    start = _optional_int(_first_present(citation, span, candidate, keys=("start", "source_start")))
    end = _optional_int(_first_present(citation, span, candidate, keys=("end", "source_end")))
    text = _candidate_text(candidate)
    source_document = _optional_str(_first_present(citation, span, candidate, keys=("source_document", "document")))
    accession = str(candidate["accession"])

    if start is None or end is None:
        return CitationCheck(False, packet_id, start, end, text, "missing absolute source start/end", source_document)
    if start < 0 or end <= start:
        return CitationCheck(False, packet_id, start, end, text, "invalid source offsets", source_document)
    if text is None:
        return CitationCheck(False, packet_id, start, end, text, "missing cited text", source_document)

    packets = _candidate_packets(accession, packet_id, packet_index)
    if not packets:
        return CitationCheck(False, packet_id, start, end, text, "referenced packet not found", source_document)
    for packet in packets:
        packet_start = int(packet["start"])
        packet_end = int(packet["end"])
        if start < packet_start or end > packet_end:
            continue
        packet_text = str(packet["text"])
        observed = packet_text[start - packet_start : end - packet_start]
        if observed != text:
            return CitationCheck(False, str(packet["packet_id"]), start, end, text, "citation text mismatch", source_document)
        expected_source = _expected_source_document(packet, packet_index)
        if source_document is None:
            return CitationCheck(False, str(packet["packet_id"]), start, end, text, "missing source_document", source_document)
        if expected_source and source_document != expected_source:
            return CitationCheck(False, str(packet["packet_id"]), start, end, text, "source_document mismatch", source_document)
        return CitationCheck(True, str(packet["packet_id"]), start, end, text, "citation validated", source_document)
    return CitationCheck(False, packet_id, start, end, text, "source offsets outside cited packets", source_document)


def _expected_source_document(packet: dict[str, Any], packet_index: dict[str, dict[str, Any]]) -> str | None:
    source_map = packet_index.get("source_by_packet_id", {})
    if not isinstance(source_map, dict):
        return None
    value = source_map.get(str(packet["packet_id"]))
    return value if isinstance(value, str) and value else None


def _candidate_packets(
    accession: str, packet_id: str | None, packet_index: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    if packet_id is not None:
        packet = packet_index["by_packet_id"].get(packet_id)
        return [packet] if isinstance(packet, dict) else []
    packets = packet_index["by_accession"].get(accession, [])
    return [packet for packet in packets if isinstance(packet, dict)]


def _packet_index(packet_artifact: dict[str, Any]) -> dict[str, dict[str, Any]]:
    by_packet_id: dict[str, dict[str, Any]] = {}
    by_accession: dict[str, list[dict[str, Any]]] = {}
    source_by_packet_id: dict[str, str] = {}
    for filing in packet_artifact["filings"]:
        accession = str(filing["accession"])
        source_path = str(filing.get("source_path") or "")
        for packet in filing["packets"]:
            packet_id = str(packet["packet_id"])
            by_packet_id[packet_id] = packet
            by_accession.setdefault(accession, []).append(packet)
            source_by_packet_id[packet_id] = source_path
    return {
        "by_packet_id": by_packet_id,
        "by_accession": by_accession,
        "source_by_packet_id": source_by_packet_id,
    }


def _candidate_text(candidate: dict[str, Any]) -> str | None:
    citation = candidate.get("citation") if isinstance(candidate.get("citation"), dict) else {}
    span = candidate.get("span") if isinstance(candidate.get("span"), dict) else {}
    value = _first_present(citation, span, candidate, keys=("text", "quote", "candidate_text", "cited_text"))
    return value if isinstance(value, str) and value else None


def _citation_matches_control_span(citation: CitationCheck, item: dict[str, Any]) -> bool:
    span = item.get("span")
    if not isinstance(span, dict):
        return False
    return citation.start == span.get("start") and citation.end == span.get("end") and citation.text == span.get("text")


def _candidate_value_matches_control(candidate: dict[str, Any], item: dict[str, Any]) -> bool:
    raw_match = candidate.get("raw_value") == item.get("raw_value")
    normalized_match = _normalized_matches(candidate.get("normalized"), item.get("normalized"))
    return bool(raw_match or normalized_match)


def _normalized_matches(candidate_value: object, control_value: object) -> bool:
    if control_value is None:
        return candidate_value is None
    if isinstance(candidate_value, dict) and isinstance(control_value, dict):
        return _normal_number(candidate_value.get("value")) == _normal_number(control_value.get("value"))
    return _normal_number(candidate_value) == _normal_number(_normalized_scalar(control_value))


def _normalized_scalar(value: object) -> object:
    if isinstance(value, dict):
        return value.get("value")
    return value


def _normal_number(value: object) -> object:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        cleaned = value.replace("$", "").replace(",", "").replace("%", "").strip()
        try:
            return float(cleaned)
        except ValueError:
            return value.strip().lower()
    return value


def _is_abstain_candidate(candidate: dict[str, Any]) -> bool:
    decision = str(candidate.get("decision", "propose")).strip().lower()
    return bool(candidate.get("abstain") is True or decision in _ABSTAIN_DECISIONS)


def _is_prompt_target_field(target_field: str) -> bool:
    return not target_field.startswith("negative_control.") and target_field != "extraction.eqi_dilution_fields"


def _usage(candidate_artifact: dict[str, Any]) -> dict[str, Any]:
    usage = candidate_artifact.get("usage")
    return usage if isinstance(usage, dict) else {}


def _suitability(metrics: dict[str, Any]) -> str:
    if metrics["correct_accepts"] == 0 and metrics["candidate_items"] == 0:
        return "No model candidates were supplied; evaluation cannot support dilution-scoring suitability."
    if metrics["false_positives_on_reject_traps"] or metrics["failure_to_abstain_on_abstain_controls"]:
        return "Not suitable for feeding dilution scoring inputs: reject traps or abstain controls were violated."
    if metrics["missed_accepts"] or metrics["unsupported_citations"]:
        return "Research-only: candidate extraction needs better recall or citation grounding before scoring integration."
    return "Research-only candidate path is clean against this control set; deterministic validation is still required before any production use."


def _format_metric(value: object) -> str:
    if isinstance(value, float):
        return f"{value:.4f}"
    return str(value)


def _safe_ratio(numerator: int, denominator: int) -> float:
    return 1.0 if denominator == 0 else numerator / denominator


def _first_present(*objects: dict[str, Any], keys: Iterable[str]) -> object | None:
    for obj in objects:
        for key in keys:
            if key in obj and obj[key] is not None:
                return obj[key]
    return None


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _optional_int(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(path)
    payload = json.loads(path.read_text())
    if not isinstance(payload, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return payload


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    tmp_path.replace(path)


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(text.rstrip() + "\n")
    tmp_path.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--packets", type=Path, default=DEFAULT_PACKET_PATH, help="deterministic packet artifact")
    parser.add_argument("--control-set", type=Path, default=DEFAULT_CONTROL_PATH, help="adjudicated control-set JSON")
    parser.add_argument("--model-output", type=Path, help="small-model candidate JSON to score")
    parser.add_argument("--output", "-o", type=Path, help="write evaluation JSON")
    parser.add_argument("--report", type=Path, help="write markdown report for scored model output")
    parser.add_argument("--prompt-output", type=Path, help="write ground-truth-free prompt payload for model invocation")
    parser.add_argument(
        "--issue-url",
        default="https://gitea.quantifai.aimtheory.com/quantifai/eqi/issues/130",
        help="issue URL to include in reports",
    )
    args = parser.parse_args()

    packet_artifact = _load_json(args.packets)
    control_artifact = _load_json(args.control_set)

    wrote_output = False
    if args.prompt_output:
        prompt_payload = build_prompt_payload(packet_artifact, control_artifact)
        _write_json(args.prompt_output, prompt_payload)
        wrote_output = True

    if args.model_output:
        candidate_artifact = _load_json(args.model_output)
        evaluation = evaluate_candidate_artifact(packet_artifact, control_artifact, candidate_artifact)
        if args.output:
            _write_json(args.output, evaluation)
        else:
            print(json.dumps(evaluation, indent=2, sort_keys=True))
        if args.report:
            _write_text(args.report, render_markdown_report(evaluation, issue_url=args.issue_url))
        wrote_output = True

    if not wrote_output:
        parser.error("provide --model-output to score candidates and/or --prompt-output to prepare a model prompt")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
