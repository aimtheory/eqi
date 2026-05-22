from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path


def _load_control_module():
    module_path = Path(__file__).resolve().parents[1] / "scripts" / "build_extraction_control_set.py"
    spec = importlib.util.spec_from_file_location("eqi_control_set", module_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["eqi_control_set"] = module
    spec.loader.exec_module(module)
    return module


control_module = _load_control_module()


def test_build_control_set_records_exact_span_hashes_and_normalized_values(tmp_path: Path) -> None:
    source = tmp_path / "0000000000-00-000001-primary.txt"
    source.write_text("Offering table: 1,000,000 shares at $ 25.00 per share.")
    specs = (
        control_module.ControlItemSpec(
            item_id="shares",
            accession="0000000000-00-000001",
            source_file=source.name,
            target_field="offering.shares_offered",
            decision="accept",
            rationale="fixture",
            raw_value="1,000,000",
            normalized_value=1000000,
            normalized_kind="integer",
            unit="shares",
            span_start=16,
        ),
        control_module.ControlItemSpec(
            item_id="price",
            accession="0000000000-00-000001",
            source_file=source.name,
            target_field="offering.price_per_share",
            decision="accept",
            rationale="fixture",
            raw_value="$ 25.00",
            normalized_value=25.0,
            normalized_kind="money",
            unit="per_share",
            currency="USD",
            span_start=36,
        ),
    )

    artifact = control_module.build_control_set(tmp_path, specs=specs)

    assert artifact["schema"] == "eqi.extraction_control_set.v1"
    assert artifact["summary"] == {"items": 2, "filings": 1, "accept": 2, "reject": 0, "abstain": 0, "span_backed_items": 2}
    assert control_module.validate_control_set(artifact) == []
    share_item = artifact["items"][0]
    assert share_item["raw_value"] == share_item["span"]["text"]
    assert share_item["span"]["start"] == 16
    assert share_item["span"]["end"] == 25
    assert share_item["normalized"] == {"kind": "integer", "value": 1000000, "unit": "shares"}
    assert share_item["source"]["document"] == source.name


def test_abstain_items_have_no_span_or_normalized_value(tmp_path: Path) -> None:
    source = tmp_path / "0000000000-00-000002-primary.txt"
    source.write_text("No fee table aggregate appears here.")
    specs = (
        control_module.ControlItemSpec(
            item_id="missing_fee_table",
            accession="0000000000-00-000002",
            source_file=source.name,
            target_field="registration_capacity.maximum_aggregate_offering_price",
            decision="abstain",
            rationale="fixture missing source",
        ),
    )

    artifact = control_module.build_control_set(tmp_path, specs=specs)

    assert control_module.validate_control_set(artifact) == []
    item = artifact["items"][0]
    assert item["decision"] == "abstain"
    assert item["raw_value"] is None
    assert item["normalized"] is None
    assert item["span"] is None


def test_span_mismatch_fails_closed(tmp_path: Path) -> None:
    source = tmp_path / "0000000000-00-000003-primary.txt"
    source.write_text("Actual value is 12345.")
    specs = (
        control_module.ControlItemSpec(
            item_id="bad_span",
            accession="0000000000-00-000003",
            source_file=source.name,
            target_field="offering.shares_offered",
            decision="accept",
            rationale="fixture",
            raw_value="99999",
            normalized_value=99999,
            normalized_kind="integer",
            unit="shares",
            span_start=16,
        ),
    )

    try:
        control_module.build_control_set(tmp_path, specs=specs)
    except ValueError as exc:
        assert "span mismatch" in str(exc)
    else:
        raise AssertionError("expected ValueError for mismatched span")


def test_committed_artifact_matches_control_contract() -> None:
    artifact_path = Path(__file__).resolve().parents[1] / "docs" / "issue-128-extraction-control-set.json"
    artifact = json.loads(artifact_path.read_text())

    assert artifact["summary"] == {"items": 16, "filings": 5, "accept": 9, "reject": 4, "abstain": 3, "span_backed_items": 13}
    assert control_module.validate_control_set(artifact) == []
    assert "/var/folders/" not in artifact_path.read_text()
    decisions = {item["item_id"]: item["decision"] for item in artifact["items"]}
    assert decisions["smithfield_fee_table_aggregate_missing"] == "abstain"
    assert decisions["merger_proxy_exchange_ratio_trap"] == "reject"
    assert decisions["sanara_2021_gross_proceeds"] == "accept"
