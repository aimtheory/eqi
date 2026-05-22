#!/usr/bin/env python3
"""Evaluate small-model EQI candidate-number classifications offline.

This issue #132 harness converts deterministic packet ``candidate_numbers`` into
stable candidate IDs, asks a model to classify those IDs into an explicit EQI
target-field enum, then scores the classifications against the adjudicated issue
#128 control set. The model never supplies canonical spans or values; those stay
owned by deterministic packet metadata.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
from time import perf_counter
from typing import Any, Iterable, Sequence


PACKET_SCHEMA = "eqi.extraction_packets.v1"
CONTROL_SCHEMA = "eqi.extraction_control_set.v1"
CLASSIFICATION_SCHEMA = "eqi.small_model_candidate_classifications.v1"
PROMPT_SCHEMA = "eqi.small_model_candidate_classification_prompt.v1"
EVAL_SCHEMA = "eqi.small_model_candidate_classification_eval.v1"

DEFAULT_PACKET_PATH = Path("docs/issue-126-extraction-packets.json")
DEFAULT_CONTROL_PATH = Path("docs/issue-128-extraction-control-set.json")

ALLOWED_TARGET_FIELDS: tuple[str, ...] = (
    "offering.shares_offered",
    "offering.shares_offered_including_underwriter_option",
    "issuer.shares_outstanding_after_offering",
    "issuer.shares_outstanding",
    "offering.price_per_share",
    "offering.gross_proceeds",
    "convertible.underlying_shares",
    "registration_capacity.maximum_aggregate_offering_price",
    "warrant.underlying_shares",
)

_PROPOSE_DECISIONS = {"propose", "accept", "match"}
_REJECT_DECISIONS = {"reject"}
_ABSTAIN_DECISIONS = {"abstain", "no_candidate", "no_value"}
_ALL_DECISIONS = _PROPOSE_DECISIONS | _REJECT_DECISIONS | _ABSTAIN_DECISIONS
_FORBIDDEN_MODEL_VALUE_FIELDS = {
    "raw",
    "raw_value",
    "normalized",
    "value",
    "kind",
    "span",
    "citation",
    "start",
    "end",
    "packet_id",
    "source_document",
    "source_start",
    "source_end",
}


@dataclass(frozen=True)
class NumberCandidate:
    candidate_id: str
    accession: str
    packet_id: str
    source_document: str
    raw: str
    normalized: float | int | None
    kind: str
    start: int
    end: int
    context_before: str
    context_after: str

    @property
    def text(self) -> str:
        return self.raw


def build_candidate_universe(packet_artifact: dict[str, Any]) -> list[dict[str, Any]]:
    """Return deterministic numeric candidates from packet artifacts."""

    errors = validate_packet_artifact(packet_artifact)
    if errors:
        raise ValueError("; ".join(errors))
    candidates: list[NumberCandidate] = []
    seen: set[str] = set()
    for filing in packet_artifact["filings"]:
        accession = str(filing["accession"])
        source_document = str(filing.get("source_path") or "")
        for packet in filing["packets"]:
            packet_id = str(packet["packet_id"])
            packet_start = int(packet["start"])
            packet_end = int(packet["end"])
            packet_text = str(packet["text"])
            for number in packet.get("candidate_numbers", []):
                if not isinstance(number, dict):
                    raise ValueError(f"{packet_id} candidate_numbers entry must be an object")
                raw = str(number.get("raw") or "")
                kind = str(number.get("kind") or "unknown")
                start = _required_int(number.get("start"), f"{packet_id} candidate start")
                end = _required_int(number.get("end"), f"{packet_id} candidate end")
                if start < packet_start or end > packet_end or end <= start:
                    raise ValueError(f"{packet_id} candidate {raw!r} has offsets outside packet")
                observed = packet_text[start - packet_start : end - packet_start]
                if observed != raw:
                    raise ValueError(f"{packet_id} candidate {raw!r} text mismatch at {start}:{end}")
                candidate_id = _candidate_id(packet_id, start, end, kind)
                if candidate_id in seen:
                    raise ValueError(f"duplicate candidate_id {candidate_id}")
                seen.add(candidate_id)
                candidates.append(
                    NumberCandidate(
                        candidate_id=candidate_id,
                        accession=accession,
                        packet_id=packet_id,
                        source_document=source_document,
                        raw=raw,
                        normalized=_optional_number(number.get("normalized")),
                        kind=kind,
                        start=start,
                        end=end,
                        context_before=packet_text[max(0, start - packet_start - 160) : start - packet_start],
                        context_after=packet_text[end - packet_start : min(len(packet_text), end - packet_start + 220)],
                    )
                )
    return [asdict(candidate) for candidate in candidates]


def build_prompt_payload(packet_artifact: dict[str, Any]) -> dict[str, Any]:
    """Build a ground-truth-free classification prompt payload."""

    candidates = build_candidate_universe(packet_artifact)
    return {
        "schema": PROMPT_SCHEMA,
        "purpose": "small model classifies deterministic EQI source-number candidate IDs; deterministic scorer owns spans and values",
        "instructions": [
            "Return JSON only using schema eqi.small_model_candidate_classifications.v1.",
            "Use only the supplied candidates and candidate_id values.",
            "Do not invent target fields; target_field must be one of allowed_target_fields or null for reject/abstain.",
            "Do not emit raw values, normalized values, source spans, offsets, or canonical facts.",
            "Use decision='propose' only when the candidate belongs to the target field.",
            "Use decision='reject' for merger/proxy values, assumed midpoint prices, par values, convertible-vs-warrant confusion, and unrelated numbers.",
            "Use decision='abstain' when the supplied candidates do not support a field.",
            "Candidate classifications are research-only and must not feed production dilution scoring.",
        ],
        "classification_output_contract": {
            "schema": CLASSIFICATION_SCHEMA,
            "required_top_level": ["schema", "classifications"],
            "classification_fields": ["candidate_id", "decision", "target_field", "confidence", "rationale"],
            "allowed_decisions": ["propose", "reject", "abstain"],
        },
        "allowed_target_fields": list(ALLOWED_TARGET_FIELDS),
        "candidates": candidates,
    }


def evaluate_classification_artifact(
    packet_artifact: dict[str, Any],
    control_artifact: dict[str, Any],
    classification_artifact: dict[str, Any],
) -> dict[str, Any]:
    started = perf_counter()
    errors = validate_control_artifact(control_artifact) + validate_classification_artifact(classification_artifact)
    if errors:
        raise ValueError("; ".join(errors))

    candidates = build_candidate_universe(packet_artifact)
    candidate_index = {str(candidate["candidate_id"]): candidate for candidate in candidates}
    controls = list(control_artifact["items"])
    classifications = list(classification_artifact["classifications"])

    classification_results: list[dict[str, Any]] = []
    matched_accepts: set[str] = set()
    triggered_rejects: set[str] = set()
    violated_abstains: set[str] = set()
    correct_rejects = 0
    invalid_target_fields = 0
    unknown_candidate_ids = 0
    unsupported_classifications = 0
    source_grounded_classifications = 0
    decision_aliases = 0
    proposed_classifications = 0
    reject_classifications = 0
    abstain_classifications = 0

    for index, classification in enumerate(classifications, start=1):
        result = _score_classification(index, classification, controls, candidate_index)
        classification_results.append(result)
        findings = set(result["findings"])
        if "source_grounded_candidate_id" in findings:
            source_grounded_classifications += 1
        if "decision_alias" in findings:
            decision_aliases += 1
        if "invalid_target_field" in findings:
            invalid_target_fields += 1
        if "unknown_candidate_id" in findings:
            unknown_candidate_ids += 1
        if "unsupported_classification" in findings:
            unsupported_classifications += 1
        if result["normalized_decision"] == "propose":
            proposed_classifications += 1
        elif result["normalized_decision"] == "reject":
            reject_classifications += 1
        elif result["normalized_decision"] == "abstain":
            abstain_classifications += 1
        if result.get("matched_control_item") and "correct_accept" in findings:
            matched_accepts.add(str(result["matched_control_item"]))
        if result.get("matched_control_item") and "reject_trap_false_positive" in findings:
            triggered_rejects.add(str(result["matched_control_item"]))
        if result.get("matched_control_item") and "correct_reject" in findings:
            correct_rejects += 1
        for item_id in result.get("violated_abstain_items", []):
            violated_abstains.add(str(item_id))

    control_results = _control_results(controls, matched_accepts, triggered_rejects, violated_abstains)
    accept_controls = [item for item in controls if item["decision"] == "accept"]
    reject_controls = [item for item in controls if item["decision"] == "reject"]
    abstain_controls = [item for item in controls if item["decision"] == "abstain"]
    correct_accepts = len(matched_accepts)
    false_positive_rejects = len(triggered_rejects)
    abstain_failures = len(violated_abstains)
    denominator = (
        correct_accepts
        + false_positive_rejects
        + abstain_failures
        + unsupported_classifications
        + invalid_target_fields
        + unknown_candidate_ids
    )
    metrics = {
        "control_items": len(controls),
        "accept_controls": len(accept_controls),
        "reject_controls": len(reject_controls),
        "abstain_controls": len(abstain_controls),
        "candidate_universe_items": len(candidates),
        "classification_items": len(classifications),
        "proposed_classifications": proposed_classifications,
        "reject_classifications": reject_classifications,
        "abstain_classifications": abstain_classifications,
        "decision_aliases": decision_aliases,
        "source_grounded_classifications": source_grounded_classifications,
        "unknown_candidate_ids": unknown_candidate_ids,
        "invalid_target_fields": invalid_target_fields,
        "correct_accepts": correct_accepts,
        "missed_accepts": len(accept_controls) - correct_accepts,
        "false_positives_on_reject_traps": false_positive_rejects,
        "correct_rejects": correct_rejects,
        "failure_to_abstain_on_abstain_controls": abstain_failures,
        "correct_abstentions": len(abstain_controls) - abstain_failures,
        "unsupported_classifications": unsupported_classifications,
        "classification_precision": _safe_ratio(correct_accepts, denominator),
        "accept_recall": _safe_ratio(correct_accepts, len(accept_controls)),
        "source_grounding_rate": _safe_ratio(source_grounded_classifications, len(classifications)),
        "abstention_discipline": _safe_ratio(len(abstain_controls) - abstain_failures, len(abstain_controls)),
        "reject_trap_discipline": _safe_ratio(len(reject_controls) - false_positive_rejects, len(reject_controls)),
    }

    return {
        "schema": EVAL_SCHEMA,
        "classification_schema": classification_artifact.get("schema"),
        "model": classification_artifact.get("model"),
        "usage": _usage(classification_artifact),
        "inputs": {
            "packet_schema": packet_artifact.get("schema"),
            "control_schema": control_artifact.get("schema"),
            "packet_summary": packet_artifact.get("summary", {}),
            "control_summary": control_artifact.get("summary", {}),
        },
        "allowed_target_fields": list(ALLOWED_TARGET_FIELDS),
        "metrics": metrics,
        "control_results": control_results,
        "classification_results": classification_results,
        "suitability": _suitability(metrics),
        "guardrails": {
            "offline_only": True,
            "mutates_dilution_scores": False,
            "calls_filings_watcher_recompute_dilution_score": False,
            "enables_EQI_ENABLE_EXTRACTION": False,
            "production_rescoring": False,
            "accepts_model_values_as_canonical": False,
            "model_supplies_spans_or_values": False,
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
        if not isinstance(filing.get("source_path"), str) or not filing.get("source_path"):
            errors.append(f"filing {accession or filing_index} missing source_path")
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
            if not isinstance(packet.get("candidate_numbers"), list):
                errors.append(f"packet {packet_id or packet_index} candidate_numbers must be a list")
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


def validate_classification_artifact(artifact: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if artifact.get("schema") != CLASSIFICATION_SCHEMA:
        errors.append(f"unexpected classification schema {artifact.get('schema')!r}")
    classifications = artifact.get("classifications")
    if not isinstance(classifications, list):
        return errors + ["classification artifact classifications must be a list"]
    for index, classification in enumerate(classifications, start=1):
        if not isinstance(classification, dict):
            errors.append(f"classification {index} must be an object")
            continue
        if not isinstance(classification.get("candidate_id"), str) or not classification.get("candidate_id"):
            errors.append(f"classification {index} missing candidate_id")
        forbidden_fields = sorted(_FORBIDDEN_MODEL_VALUE_FIELDS.intersection(classification))
        if forbidden_fields:
            errors.append(f"classification {index} includes forbidden model-supplied field(s): {', '.join(forbidden_fields)}")
        decision = _decision_value(classification)
        if decision not in _ALL_DECISIONS:
            errors.append(f"classification {index} invalid decision {decision!r}")
        if not _is_number(classification.get("confidence")):
            errors.append(f"classification {index} missing numeric confidence")
        if _normalize_decision(decision) == "propose" and not isinstance(classification.get("target_field"), str):
            errors.append(f"classification {index} propose decision requires target_field")
    return errors


def render_markdown_report(evaluation: dict[str, Any], *, issue_url: str) -> str:
    metrics = evaluation["metrics"]
    usage = evaluation.get("usage") if isinstance(evaluation.get("usage"), dict) else {}
    lines = [
        "# Issue #132 small-model candidate-number classification eval",
        "",
        f"Issue: <{issue_url}>",
        "",
        "## Scope and guardrails",
        "",
        "This report evaluates small-model classifications of deterministic packet `candidate_numbers` against the issue #128 adjudicated control set. The evaluator is offline only: it does not write canonical facts, mutate `dilution_scores`, call `FilingsWatcher.recompute_dilution_score`, run production rescoring, or enable `EQI_ENABLE_EXTRACTION`.",
        "",
        "## Inputs",
        "",
        f"- Model: `{evaluation.get('model') or 'not recorded'}`",
        f"- Classification schema: `{evaluation.get('classification_schema')}`",
        f"- Input tokens: `{usage.get('input_tokens', 'not recorded')}`",
        f"- Output tokens: `{usage.get('output_tokens', 'not recorded')}`",
        f"- Cost USD: `{usage.get('cost_usd', 'not recorded')}`",
        f"- Candidate universe: `{metrics.get('candidate_universe_items')}`",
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
        "candidate_universe_items",
        "classification_items",
        "proposed_classifications",
        "reject_classifications",
        "abstain_classifications",
        "decision_aliases",
        "source_grounded_classifications",
        "unknown_candidate_ids",
        "invalid_target_fields",
        "correct_accepts",
        "missed_accepts",
        "false_positives_on_reject_traps",
        "correct_rejects",
        "failure_to_abstain_on_abstain_controls",
        "correct_abstentions",
        "unsupported_classifications",
        "classification_precision",
        "accept_recall",
        "source_grounding_rate",
        "abstention_discipline",
        "reject_trap_discipline",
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
            "- Classification quality is represented by `correct_accepts`, `missed_accepts`, `unsupported_classifications`, and `classification_precision`.",
            "- Source grounding is inherited from deterministic candidate IDs and represented by `source_grounded_classifications` and `source_grounding_rate`.",
            "- Abstention discipline is represented by `correct_abstentions`, `failure_to_abstain_on_abstain_controls`, and `abstention_discipline`.",
            "- Reject-trap discipline is represented by `false_positives_on_reject_traps`, `correct_rejects`, and `reject_trap_discipline`.",
            "- Suitability for dilution scoring remains research-only; deterministic or human validation remains required before canonical use.",
            "",
        ]
    )
    return "\n".join(lines)


def _score_classification(
    index: int,
    classification: dict[str, Any],
    controls: Sequence[dict[str, Any]],
    candidate_index: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    candidate_id = str(classification.get("candidate_id") or "")
    raw_decision = _decision_value(classification)
    normalized_decision = _normalize_decision(raw_decision)
    target_field = classification.get("target_field")
    findings: list[str] = []
    matched_control_item: str | None = None
    violated_abstain_items: list[str] = []

    if raw_decision != normalized_decision:
        findings.append("decision_alias")
    candidate = candidate_index.get(candidate_id)
    if candidate is None:
        findings.append("unknown_candidate_id")
        return _classification_result(
            index,
            classification,
            normalized_decision,
            "unknown_candidate_id",
            findings,
            matched_control_item,
            violated_abstain_items,
            candidate=None,
        )
    findings.append("source_grounded_candidate_id")

    if normalized_decision == "propose":
        if target_field not in ALLOWED_TARGET_FIELDS:
            findings.append("invalid_target_field")
            return _classification_result(
                index,
                classification,
                normalized_decision,
                "invalid_target_field",
                findings,
                matched_control_item,
                violated_abstain_items,
                candidate=candidate,
            )
        accept_match = _matching_accept(candidate, str(target_field), controls)
        reject_match = _matching_reject(candidate, controls)
        abstain_violations = _matching_abstain_violations(candidate, str(target_field), controls)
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
            findings.append("unsupported_classification")
            status = "unsupported_classification"
    elif normalized_decision == "reject":
        reject_match = _matching_reject(candidate, controls)
        if reject_match is not None:
            findings.append("correct_reject")
            matched_control_item = str(reject_match["item_id"])
            status = "correct_reject"
        else:
            findings.append("reject_decision")
            status = "reject_decision"
    else:
        findings.append("abstain_decision")
        status = "abstain_decision"

    return _classification_result(
        index,
        classification,
        normalized_decision,
        status,
        findings,
        matched_control_item,
        violated_abstain_items,
        candidate=candidate,
    )


def _classification_result(
    index: int,
    classification: dict[str, Any],
    normalized_decision: str,
    status: str,
    findings: list[str],
    matched_control_item: str | None,
    violated_abstain_items: list[str],
    *,
    candidate: dict[str, Any] | None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "classification_index": index,
        "candidate_id": classification.get("candidate_id"),
        "decision": classification.get("decision"),
        "normalized_decision": normalized_decision,
        "target_field": classification.get("target_field"),
        "confidence": classification.get("confidence"),
        "status": status,
        "findings": findings,
        "matched_control_item": matched_control_item,
        "violated_abstain_items": violated_abstain_items,
    }
    if candidate is not None:
        result["candidate"] = {
            "accession": candidate["accession"],
            "packet_id": candidate["packet_id"],
            "source_document": candidate["source_document"],
            "raw": candidate["raw"],
            "normalized": candidate["normalized"],
            "kind": candidate["kind"],
            "start": candidate["start"],
            "end": candidate["end"],
        }
    return result


def _matching_accept(
    candidate: dict[str, Any], target_field: str, controls: Sequence[dict[str, Any]]
) -> dict[str, Any] | None:
    for item in controls:
        if item["decision"] != "accept":
            continue
        if candidate["accession"] != item["accession"] or target_field != item["target_field"]:
            continue
        if not _normalized_matches(candidate.get("normalized"), item.get("normalized")):
            continue
        if _candidate_matches_control_span(candidate, item):
            return item
    return None


def _matching_reject(candidate: dict[str, Any], controls: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    for item in controls:
        if item["decision"] != "reject":
            continue
        if candidate["accession"] != item["accession"]:
            continue
        if _candidate_matches_control_span(candidate, item) and _normalized_matches(candidate.get("normalized"), item.get("normalized")):
            return item
    return None


def _matching_abstain_violations(
    candidate: dict[str, Any], target_field: str, controls: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    for item in controls:
        if item["decision"] != "abstain" or candidate["accession"] != item["accession"]:
            continue
        control_field = str(item["target_field"])
        if control_field == "extraction.eqi_dilution_fields" and target_field in ALLOWED_TARGET_FIELDS:
            violations.append(item)
        elif target_field == control_field:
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


def _candidate_matches_control_span(candidate: dict[str, Any], item: dict[str, Any]) -> bool:
    span = item.get("span")
    if not isinstance(span, dict):
        return False
    source = item.get("source")
    source_document = source.get("document") if isinstance(source, dict) else None
    return (
        candidate["source_document"] == source_document
        and candidate["start"] == span.get("start")
        and candidate["end"] == span.get("end")
        and candidate["raw"] == span.get("text")
    )


def _candidate_value_matches_control(candidate: dict[str, Any], item: dict[str, Any]) -> bool:
    raw_match = candidate.get("raw") == item.get("raw_value")
    normalized_match = _normalized_matches(candidate.get("normalized"), item.get("normalized"))
    return bool(raw_match or normalized_match)


def _normalized_matches(candidate_value: object, control_value: object) -> bool:
    if control_value is None:
        return candidate_value is None
    if isinstance(control_value, dict):
        control_value = control_value.get("value")
    return _normal_number(candidate_value) == _normal_number(control_value)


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


def _candidate_id(packet_id: str, start: int, end: int, kind: str) -> str:
    return f"{packet_id}:n{start}-{end}:{kind}"


def _decision_value(classification: dict[str, Any]) -> str:
    return str(classification.get("decision", "")).strip().lower()


def _normalize_decision(decision: str) -> str:
    if decision in _PROPOSE_DECISIONS:
        return "propose"
    if decision in _REJECT_DECISIONS:
        return "reject"
    if decision in _ABSTAIN_DECISIONS:
        return "abstain"
    return decision


def _required_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be an integer")
    return value


def _optional_number(value: object) -> float | int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        return value
    return None


def _usage(classification_artifact: dict[str, Any]) -> dict[str, Any]:
    usage = classification_artifact.get("usage")
    return usage if isinstance(usage, dict) else {}


def _suitability(metrics: dict[str, Any]) -> str:
    if metrics["classification_items"] == 0:
        return "No model classifications were supplied; evaluation cannot support dilution-scoring suitability."
    if metrics["unknown_candidate_ids"] or metrics["invalid_target_fields"]:
        return "Not suitable for feeding dilution scoring inputs: model emitted unknown candidate IDs or invalid target fields."
    if metrics["false_positives_on_reject_traps"] or metrics["failure_to_abstain_on_abstain_controls"]:
        return "Not suitable for feeding dilution scoring inputs: reject traps or abstain controls were violated."
    if metrics["missed_accepts"] or metrics["unsupported_classifications"]:
        return "Research-only: candidate classification needs better recall or field discipline before scoring integration."
    return "Research-only candidate-classification path is clean against this control set; deterministic validation remains required before production use."


def _format_metric(value: object) -> str:
    if isinstance(value, float):
        return f"{value:.4f}"
    return str(value)


def _safe_ratio(numerator: int, denominator: int) -> float:
    return 1.0 if denominator == 0 else numerator / denominator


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
    parser.add_argument("--model-output", type=Path, help="small-model classification JSON to score")
    parser.add_argument("--output", "-o", type=Path, help="write evaluation JSON")
    parser.add_argument("--report", type=Path, help="write markdown report for scored classification output")
    parser.add_argument("--prompt-output", type=Path, help="write ground-truth-free prompt payload for model invocation")
    parser.add_argument(
        "--issue-url",
        default="https://gitea.quantifai.aimtheory.com/quantifai/eqi/issues/132",
        help="issue URL to include in reports",
    )
    args = parser.parse_args()

    packet_artifact = _load_json(args.packets)
    wrote_output = False
    if args.prompt_output:
        _write_json(args.prompt_output, build_prompt_payload(packet_artifact))
        wrote_output = True

    if args.model_output:
        control_artifact = _load_json(args.control_set)
        classification_artifact = _load_json(args.model_output)
        evaluation = evaluate_classification_artifact(packet_artifact, control_artifact, classification_artifact)
        if args.output:
            _write_json(args.output, evaluation)
        else:
            print(json.dumps(evaluation, indent=2, sort_keys=True))
        if args.report:
            _write_text(args.report, render_markdown_report(evaluation, issue_url=args.issue_url))
        wrote_output = True

    if not wrote_output:
        parser.error("provide --model-output to score classifications and/or --prompt-output to prepare a model prompt")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
