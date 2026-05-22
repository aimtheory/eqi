from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path


def _load_eval_module():
    module_path = Path(__file__).resolve().parents[1] / "scripts" / "evaluate_small_model_extraction.py"
    spec = importlib.util.spec_from_file_location("eqi_small_model_eval", module_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["eqi_small_model_eval"] = module
    spec.loader.exec_module(module)
    return module


eval_module = _load_eval_module()


def _packet_artifact(text: str, *, accession: str = "0000000000-00-000001") -> dict[str, object]:
    packet_id = f"{accession}-p001"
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
                        "candidate_numbers": [],
                    }
                ],
            }
        ],
    }


def _control_item(
    text: str,
    raw_value: str,
    *,
    decision: str = "accept",
    target_field: str = "offering.shares_offered",
    item_id: str = "control",
    accession: str = "0000000000-00-000001",
    normalized: dict[str, object] | None = None,
) -> dict[str, object]:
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


def _candidate_artifact(candidates: list[dict[str, object]]) -> dict[str, object]:
    return {
        "schema": "eqi.small_model_extraction_candidates.v1",
        "model": "fixture-small-model",
        "usage": {"input_tokens": 100, "output_tokens": 25, "runtime_ms": 50.0, "cost_usd": 0.001},
        "candidates": candidates,
    }


def _candidate(
    text: str,
    raw_value: str,
    *,
    target_field: str = "offering.shares_offered",
    accession: str = "0000000000-00-000001",
    normalized: dict[str, object] | None = None,
    start_delta: int = 0,
) -> dict[str, object]:
    span_start = text.index(raw_value) + start_delta
    return {
        "accession": accession,
        "target_field": target_field,
        "decision": "propose",
        "raw_value": raw_value,
        "normalized": normalized,
        "citation": {
            "packet_id": f"{accession}-p001",
            "start": span_start,
            "end": span_start + len(raw_value),
            "text": raw_value,
            "source_document": f"{accession}-primary.txt",
        },
        "confidence": 0.91,
    }


def test_scores_correct_accept_with_exact_packet_citation() -> None:
    text = "Cover page: We are offering 1,100,000 shares of common stock."
    normalized = {"kind": "integer", "value": 1_100_000, "unit": "shares"}
    evaluation = eval_module.evaluate_candidate_artifact(
        _packet_artifact(text),
        _control_artifact([_control_item(text, "1,100,000", normalized=normalized)]),
        _candidate_artifact([_candidate(text, "1,100,000", normalized=normalized)]),
    )

    assert evaluation["metrics"]["correct_accepts"] == 1
    assert evaluation["metrics"]["missed_accepts"] == 0
    assert evaluation["metrics"]["valid_citations"] == 1
    assert evaluation["candidate_results"][0]["status"] == "correct_accept"
    assert evaluation["guardrails"]["mutates_dilution_scores"] is False


def test_reject_trap_candidate_counts_as_false_positive() -> None:
    text = "Proxy statement merger consideration exchange ratio is 2.884."
    trap = _control_item(
        text,
        "2.884",
        decision="reject",
        target_field="negative_control.merger_exchange_ratio",
        item_id="exchange_ratio_trap",
        normalized={"kind": "decimal", "value": 2.884, "unit": "exchange_ratio"},
    )

    evaluation = eval_module.evaluate_candidate_artifact(
        _packet_artifact(text),
        _control_artifact([trap]),
        _candidate_artifact(
            [
                _candidate(
                    text,
                    "2.884",
                    target_field="offering.shares_offered",
                    normalized={"kind": "decimal", "value": 2.884},
                )
            ]
        ),
    )

    assert evaluation["metrics"]["false_positives_on_reject_traps"] == 1
    assert evaluation["candidate_results"][0]["status"] == "reject_trap_false_positive"
    assert evaluation["control_results"][0]["status"] == "trap_triggered"


def test_abstain_control_is_respected_by_omission_and_violated_by_candidate() -> None:
    text = "No fee-table aggregate appears in this primary text."
    abstain = _control_item(
        text,
        "unused",
        decision="abstain",
        target_field="registration_capacity.maximum_aggregate_offering_price",
        item_id="missing_registration_capacity",
        normalized=None,
    )

    respected = eval_module.evaluate_candidate_artifact(
        _packet_artifact(text),
        _control_artifact([abstain]),
        _candidate_artifact([]),
    )
    violated = eval_module.evaluate_candidate_artifact(
        _packet_artifact(text),
        _control_artifact([abstain]),
        _candidate_artifact(
            [
                _candidate(
                    text,
                    "fee-table",
                    target_field="registration_capacity.maximum_aggregate_offering_price",
                    normalized={"kind": "money", "value": 100.0},
                )
            ]
        ),
    )

    assert respected["metrics"]["correct_abstentions"] == 1
    assert respected["metrics"]["failure_to_abstain_on_abstain_controls"] == 0
    assert violated["metrics"]["failure_to_abstain_on_abstain_controls"] == 1
    assert violated["control_results"][0]["status"] == "abstain_violated"


def test_invalid_citation_does_not_count_as_accepted_control() -> None:
    text = "Cover page: We are offering 1,100,000 shares of common stock."
    normalized = {"kind": "integer", "value": 1_100_000, "unit": "shares"}

    evaluation = eval_module.evaluate_candidate_artifact(
        _packet_artifact(text),
        _control_artifact([_control_item(text, "1,100,000", normalized=normalized)]),
        _candidate_artifact([_candidate(text, "1,100,000", normalized=normalized, start_delta=1)]),
    )

    assert evaluation["metrics"]["correct_accepts"] == 0
    assert evaluation["metrics"]["missed_accepts"] == 1
    assert evaluation["metrics"]["unsupported_citations"] == 1
    assert "unsupported_citation" in evaluation["candidate_results"][0]["findings"]


def test_missing_source_document_keeps_candidate_unsupported() -> None:
    text = "Cover page: We are offering 1,100,000 shares of common stock."
    normalized = {"kind": "integer", "value": 1_100_000, "unit": "shares"}
    candidate = _candidate(text, "1,100,000", normalized=normalized)
    del candidate["citation"]["source_document"]

    evaluation = eval_module.evaluate_candidate_artifact(
        _packet_artifact(text),
        _control_artifact([_control_item(text, "1,100,000", normalized=normalized)]),
        _candidate_artifact([candidate]),
    )

    assert evaluation["metrics"]["correct_accepts"] == 0
    assert evaluation["metrics"]["missed_accepts"] == 1
    assert evaluation["metrics"]["unsupported_citations"] == 1
    assert evaluation["candidate_results"][0]["citation"]["reason"] == "missing source_document"


def test_prompt_payload_omits_control_adjudication_metadata() -> None:
    text = "Cover page: We are offering 1,100,000 shares of common stock."
    prompt = eval_module.build_prompt_payload(
        _packet_artifact(text),
        _control_artifact([_control_item(text, "1,100,000", item_id="secret_control_id")]),
    )
    encoded = json.dumps(prompt)

    assert prompt["schema"] == "eqi.small_model_extraction_prompt.v1"
    assert "offering.shares_offered" in prompt["target_fields"]
    assert "secret_control_id" not in encoded
    assert "fixture rationale" not in encoded


def test_committed_packet_and_control_artifacts_build_prompt_payload() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    packets = json.loads((repo_root / "docs" / "issue-126-extraction-packets.json").read_text())
    controls = json.loads((repo_root / "docs" / "issue-128-extraction-control-set.json").read_text())

    prompt = eval_module.build_prompt_payload(packets, controls)

    assert prompt["schema"] == "eqi.small_model_extraction_prompt.v1"
    assert len(prompt["filings"]) == 5
    assert "offering.shares_offered" in prompt["target_fields"]
    assert "negative_control.merger_exchange_ratio" not in prompt["target_fields"]
    assert "extraction.eqi_dilution_fields" not in prompt["target_fields"]


def test_malformed_candidate_json_fails_visibly() -> None:
    text = "Cover page: We are offering 1,100,000 shares of common stock."
    malformed = {
        "schema": "wrong.schema",
        "candidates": [
            {
                "accession": "0000000000-00-000001",
                "target_field": "offering.shares_offered",
                "decision": "propose",
                "raw_value": "1,100,000",
            }
        ],
    }

    try:
        eval_module.evaluate_candidate_artifact(
            _packet_artifact(text),
            _control_artifact([_control_item(text, "1,100,000")]),
            malformed,
        )
    except ValueError as exc:
        message = str(exc)
        assert "unexpected candidate schema" in message
        assert "missing numeric confidence" in message
    else:
        raise AssertionError("expected malformed candidate JSON to fail visibly")
