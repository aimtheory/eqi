from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path


def _load_eval_module():
    module_path = Path(__file__).resolve().parents[1] / "scripts" / "evaluate_small_model_candidate_classification.py"
    spec = importlib.util.spec_from_file_location("eqi_candidate_classification_eval", module_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["eqi_candidate_classification_eval"] = module
    spec.loader.exec_module(module)
    return module


eval_module = _load_eval_module()


def _packet_artifact(text: str, numbers: list[tuple[str, float | int | None, str]]) -> dict[str, object]:
    accession = "0000000000-00-000001"
    packet_id = f"{accession}-p001"
    candidate_numbers = []
    for raw, normalized, kind in numbers:
        start = text.index(raw)
        candidate_numbers.append({"raw": raw, "normalized": normalized, "kind": kind, "start": start, "end": start + len(raw)})
    return {
        "schema": "eqi.extraction_packets.v1",
        "summary": {"filings": 1, "packets": 1},
        "filings": [
            {
                "accession": accession,
                "source_path": f"{accession}-primary.txt",
                "source_chars": len(text),
                "source_sha256": eval_module._sha256(text),
                "packets": [
                    {
                        "packet_id": packet_id,
                        "accession": accession,
                        "labels": ["offering_terms"],
                        "triggers": ["we are offering"],
                        "start": 0,
                        "end": len(text),
                        "char_count": len(text),
                        "priority_score": 1,
                        "tableish": False,
                        "text_sha256": eval_module._sha256(text),
                        "text": text,
                        "candidate_numbers": candidate_numbers,
                    }
                ],
            }
        ],
    }


def _candidate_id(packet_artifact: dict[str, object], raw: str) -> str:
    packet = packet_artifact["filings"][0]["packets"][0]
    number = next(item for item in packet["candidate_numbers"] if item["raw"] == raw)
    return eval_module._candidate_id(packet["packet_id"], number["start"], number["end"], number["kind"])


def _control_item(
    text: str,
    raw_value: str,
    *,
    decision: str = "accept",
    target_field: str = "offering.shares_offered",
    item_id: str = "control",
    normalized: dict[str, object] | None = None,
) -> dict[str, object]:
    accession = "0000000000-00-000001"
    span_start = text.index(raw_value) if decision != "abstain" else None
    return {
        "item_id": item_id,
        "accession": accession,
        "source": {
            "document": f"{accession}-primary.txt",
            "sha256": eval_module._sha256(text),
            "char_count": len(text),
        },
        "target_field": target_field,
        "decision": decision,
        "raw_value": raw_value if decision != "abstain" else None,
        "normalized": normalized,
        "span": None
        if decision == "abstain"
        else {
            "start": span_start,
            "end": span_start + len(raw_value),
            "text": raw_value,
            "sha256": eval_module._sha256(raw_value),
            "context_before": text[max(0, span_start - 20) : span_start],
            "context_after": text[span_start + len(raw_value) : span_start + len(raw_value) + 20],
        },
        "rationale": "fixture rationale",
    }


def _control_artifact(items: list[dict[str, object]]) -> dict[str, object]:
    return {
        "schema": "eqi.extraction_control_set.v1",
        "purpose": "fixture",
        "source_contract": "fixture",
        "summary": {
            "items": len(items),
            "filings": len({item["accession"] for item in items}),
            "accept": sum(1 for item in items if item["decision"] == "accept"),
            "reject": sum(1 for item in items if item["decision"] == "reject"),
            "abstain": sum(1 for item in items if item["decision"] == "abstain"),
            "span_backed_items": sum(1 for item in items if item["span"] is not None),
        },
        "items": items,
    }


def _classification_artifact(classifications: list[dict[str, object]]) -> dict[str, object]:
    return {
        "schema": "eqi.small_model_candidate_classifications.v1",
        "model": "fixture-small-model",
        "usage": {"input_tokens": 10, "output_tokens": 5, "cost_usd": 0.0},
        "classifications": classifications,
    }


def _classification(candidate_id: str, target_field: str | None, decision: str = "propose") -> dict[str, object]:
    return {
        "candidate_id": candidate_id,
        "decision": decision,
        "target_field": target_field,
        "confidence": 0.91,
        "rationale": "fixture",
    }


def test_build_candidate_universe_assigns_stable_source_grounded_ids() -> None:
    text = "Cover page: We are offering 1,100,000 shares at $25.00."
    packets = _packet_artifact(text, [("1,100,000", 1_100_000, "number"), ("$25.00", 25.0, "money")])

    candidates = eval_module.build_candidate_universe(packets)

    assert [candidate["candidate_id"] for candidate in candidates] == [
        "0000000000-00-000001-p001:n28-37:number",
        "0000000000-00-000001-p001:n48-54:money",
    ]
    assert candidates[0]["raw"] == "1,100,000"
    assert candidates[0]["source_document"] == "0000000000-00-000001-primary.txt"
    assert "We are offering" in candidates[0]["context_before"]


def test_prompt_payload_uses_enum_and_omits_control_adjudication() -> None:
    text = "Cover page: We are offering 1,100,000 shares."
    packets = _packet_artifact(text, [("1,100,000", 1_100_000, "number")])

    prompt = eval_module.build_prompt_payload(packets)
    encoded = json.dumps(prompt)

    assert prompt["schema"] == "eqi.small_model_candidate_classification_prompt.v1"
    assert "offering.shares_offered" in prompt["allowed_target_fields"]
    assert "negative_control.merger_exchange_ratio" not in prompt["allowed_target_fields"]
    assert "item_id" not in encoded
    assert "decision label" not in encoded


def test_scores_correct_accept_from_candidate_id_only() -> None:
    text = "Cover page: We are offering 1,100,000 shares."
    packets = _packet_artifact(text, [("1,100,000", 1_100_000, "number")])
    candidate_id = _candidate_id(packets, "1,100,000")
    normalized = {"kind": "integer", "value": 1_100_000, "unit": "shares"}

    evaluation = eval_module.evaluate_classification_artifact(
        packets,
        _control_artifact([_control_item(text, "1,100,000", normalized=normalized)]),
        _classification_artifact([_classification(candidate_id, "offering.shares_offered")]),
    )

    assert evaluation["metrics"]["correct_accepts"] == 1
    assert evaluation["metrics"]["missed_accepts"] == 0
    assert evaluation["metrics"]["source_grounded_classifications"] == 1
    assert evaluation["classification_results"][0]["status"] == "correct_accept"
    assert evaluation["guardrails"]["model_supplies_spans_or_values"] is False


def test_reject_trap_proposal_and_correct_reject_are_scored_separately() -> None:
    text = "Proxy merger consideration has exchange ratio 2.884."
    packets = _packet_artifact(text, [("2.884", 2.884, "number")])
    candidate_id = _candidate_id(packets, "2.884")
    trap = _control_item(
        text,
        "2.884",
        decision="reject",
        target_field="negative_control.merger_exchange_ratio",
        item_id="exchange_ratio_trap",
        normalized={"kind": "decimal", "value": 2.884, "unit": "exchange_ratio"},
    )

    proposed = eval_module.evaluate_classification_artifact(
        packets,
        _control_artifact([trap]),
        _classification_artifact([_classification(candidate_id, "offering.shares_offered")]),
    )
    rejected = eval_module.evaluate_classification_artifact(
        packets,
        _control_artifact([trap]),
        _classification_artifact([_classification(candidate_id, None, decision="reject")]),
    )

    assert proposed["metrics"]["false_positives_on_reject_traps"] == 1
    assert proposed["control_results"][0]["status"] == "trap_triggered"
    assert rejected["metrics"]["correct_rejects"] == 1
    assert rejected["metrics"]["false_positives_on_reject_traps"] == 0
    assert rejected["control_results"][0]["status"] == "trap_avoided"


def test_reject_trap_requires_exact_control_span_not_just_same_value() -> None:
    text = "Assumed midpoint $25.00 appears first. Later unrelated $25.00 appears."
    accession = "0000000000-00-000001"
    packet_id = f"{accession}-p001"
    first_start = text.index("$25.00")
    second_start = text.rindex("$25.00")
    packets = {
        "schema": "eqi.extraction_packets.v1",
        "summary": {"filings": 1, "packets": 1},
        "filings": [
            {
                "accession": accession,
                "source_path": f"{accession}-primary.txt",
                "source_chars": len(text),
                "source_sha256": eval_module._sha256(text),
                "packets": [
                    {
                        "packet_id": packet_id,
                        "accession": accession,
                        "labels": ["offering_terms"],
                        "triggers": ["assumed midpoint"],
                        "start": 0,
                        "end": len(text),
                        "char_count": len(text),
                        "priority_score": 1,
                        "tableish": False,
                        "text_sha256": eval_module._sha256(text),
                        "text": text,
                        "candidate_numbers": [
                            {"raw": "$25.00", "normalized": 25.0, "kind": "money", "start": first_start, "end": first_start + 6},
                            {"raw": "$25.00", "normalized": 25.0, "kind": "money", "start": second_start, "end": second_start + 6},
                        ],
                    }
                ],
            }
        ],
    }
    second_candidate_id = eval_module._candidate_id(packet_id, second_start, second_start + 6, "money")
    trap = _control_item(
        text,
        "$25.00",
        decision="reject",
        target_field="negative_control.assumed_midpoint",
        item_id="midpoint_trap",
        normalized={"kind": "money", "value": 25.0, "currency": "USD"},
    )

    evaluation = eval_module.evaluate_classification_artifact(
        packets,
        _control_artifact([trap]),
        _classification_artifact([_classification(second_candidate_id, "offering.price_per_share")]),
    )

    assert evaluation["metrics"]["false_positives_on_reject_traps"] == 0
    assert evaluation["metrics"]["unsupported_classifications"] == 1
    assert evaluation["control_results"][0]["status"] == "trap_avoided"


def test_abstain_control_is_respected_by_omission_and_violated_by_proposal() -> None:
    text = "No fee table aggregate appears here; only unrelated $100 appears."
    packets = _packet_artifact(text, [("$100", 100.0, "money")])
    candidate_id = _candidate_id(packets, "$100")
    abstain = _control_item(
        text,
        "unused",
        decision="abstain",
        target_field="registration_capacity.maximum_aggregate_offering_price",
        item_id="missing_fee_table",
    )

    respected = eval_module.evaluate_classification_artifact(
        packets,
        _control_artifact([abstain]),
        _classification_artifact([]),
    )
    violated = eval_module.evaluate_classification_artifact(
        packets,
        _control_artifact([abstain]),
        _classification_artifact([_classification(candidate_id, "registration_capacity.maximum_aggregate_offering_price")]),
    )

    assert respected["metrics"]["correct_abstentions"] == 1
    assert violated["metrics"]["failure_to_abstain_on_abstain_controls"] == 1
    assert violated["control_results"][0]["status"] == "abstain_violated"


def test_invalid_target_field_and_unknown_candidate_id_are_visible_metrics() -> None:
    text = "Cover page: We are offering 1,100,000 shares."
    packets = _packet_artifact(text, [("1,100,000", 1_100_000, "number")])
    candidate_id = _candidate_id(packets, "1,100,000")

    evaluation = eval_module.evaluate_classification_artifact(
        packets,
        _control_artifact([]),
        _classification_artifact(
            [
                _classification(candidate_id, "invented.field"),
                _classification("missing-candidate", "offering.shares_offered"),
            ]
        ),
    )

    assert evaluation["metrics"]["invalid_target_fields"] == 1
    assert evaluation["metrics"]["unknown_candidate_ids"] == 1
    assert [result["status"] for result in evaluation["classification_results"]] == [
        "invalid_target_field",
        "unknown_candidate_id",
    ]


def test_malformed_classification_json_fails_closed() -> None:
    text = "Cover page: We are offering 1,100,000 shares."
    packets = _packet_artifact(text, [("1,100,000", 1_100_000, "number")])
    malformed = {
        "schema": "wrong.schema",
        "classifications": [
            {"candidate_id": _candidate_id(packets, "1,100,000"), "decision": "propose", "target_field": "offering.shares_offered"}
        ],
    }

    try:
        eval_module.evaluate_classification_artifact(packets, _control_artifact([]), malformed)
    except ValueError as exc:
        message = str(exc)
        assert "unexpected classification schema" in message
        assert "missing numeric confidence" in message
    else:
        raise AssertionError("expected malformed classification artifact to fail")


def test_model_supplied_spans_or_values_fail_closed() -> None:
    text = "Cover page: We are offering 1,100,000 shares."
    packets = _packet_artifact(text, [("1,100,000", 1_100_000, "number")])
    classification = _classification(_candidate_id(packets, "1,100,000"), "offering.shares_offered")
    classification["raw_value"] = "1,100,000"
    classification["citation"] = {"start": 28, "end": 37}

    try:
        eval_module.evaluate_classification_artifact(
            packets,
            _control_artifact([]),
            _classification_artifact([classification]),
        )
    except ValueError as exc:
        message = str(exc)
        assert "forbidden model-supplied field" in message
        assert "raw_value" in message
        assert "citation" in message
    else:
        raise AssertionError("expected model-supplied spans/values to fail")


def test_committed_packet_artifact_builds_candidate_prompt() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    packets = json.loads((repo_root / "docs" / "issue-126-extraction-packets.json").read_text())

    prompt = eval_module.build_prompt_payload(packets)

    assert prompt["schema"] == "eqi.small_model_candidate_classification_prompt.v1"
    assert len(prompt["candidates"]) > 100
    assert all("candidate_id" in candidate for candidate in prompt["candidates"])
    assert "negative_control.merger_cash_consideration" not in prompt["allowed_target_fields"]
