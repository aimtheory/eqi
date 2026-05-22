from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path


def _load_packet_module():
    module_path = Path(__file__).resolve().parents[1] / "scripts" / "build_extraction_packets.py"
    spec = importlib.util.spec_from_file_location("eqi_packet_poc", module_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["eqi_packet_poc"] = module
    spec.loader.exec_module(module)
    return module


packet_module = _load_packet_module()


def test_build_packets_preserves_exact_offsets_and_numeric_candidates(tmp_path: Path) -> None:
    source = tmp_path / "0001493152-21-004012-primary.txt"
    text = (
        "Intro text. We are offering 1,100,000 shares of common stock. "
        "Per Share Total Public offering price $25.00 $27,500,000.00."
    )
    source.write_text(text)

    result = packet_module.build_packets_for_file(source, window_radius=80)

    assert result.accession == "0001493152-21-004012"
    assert result.packets
    packet = result.packets[0]
    assert packet.text == text[packet.start : packet.end]
    assert packet.start <= packet.end <= len(text)
    assert "offering_terms" in packet.labels
    numbers = {candidate.raw for candidate in packet.candidate_numbers}
    assert "1,100,000" in numbers
    assert "$25.00" in numbers
    assert "$27,500,000.00" in numbers


def test_registration_fee_packet_is_tableish_and_keeps_aggregate_candidates(tmp_path: Path) -> None:
    source = tmp_path / "0001628280-25-001928-primary.txt"
    source.write_text(
        "CALCULATION OF REGISTRATION FEE TABLE Amount Registered 40,020,000 "
        "Proposed Maximum Offering Price Per Unit $27.00 Maximum Aggregate "
        "Offering Price $1,080,540,000 Amount of Registration Fee $165,430.67"
    )

    result = packet_module.build_packets_for_file(source, window_radius=80)
    registration_packets = [packet for packet in result.packets if "registration_capacity" in packet.labels]

    assert registration_packets
    packet = registration_packets[0]
    assert packet.tableish
    assert "amount registered" in packet.triggers
    assert "maximum aggregate offering" in packet.triggers
    assert any(candidate.raw == "$1,080,540,000" for candidate in packet.candidate_numbers)
    assert any(candidate.raw == "40,020,000" for candidate in packet.candidate_numbers)


def test_uncommaed_integer_candidates_are_not_truncated(tmp_path: Path) -> None:
    source = tmp_path / "0001628280-25-001928-primary.txt"
    source.write_text(
        "We are offering 1000000 shares of common stock. "
        "Total public offering price is $1000 before expenses."
    )

    result = packet_module.build_packets_for_file(source, window_radius=80)
    candidates = {candidate.raw for packet in result.packets for candidate in packet.candidate_numbers}

    assert "1000000" in candidates
    assert "$1000" in candidates
    assert "$100" not in candidates


def test_negative_control_context_emits_merger_trap_packet(tmp_path: Path) -> None:
    source = tmp_path / "0001193125-21-318592-primary.txt"
    source.write_text(
        "This proxy statement describes the merger. The exchange ratio is 2.884 "
        "and each holder receives $90.00 in cash. This is not an offering."
    )

    result = packet_module.build_packets_for_file(source, window_radius=80)

    assert any("merger_trap" in packet.labels for packet in result.packets)
    assert any("exchange ratio" in packet.triggers for packet in result.packets)
    assert any(candidate.raw == "2.884" for packet in result.packets for candidate in packet.candidate_numbers)


def test_nearby_anchors_merge_into_bounded_window(tmp_path: Path) -> None:
    source = tmp_path / "0001493152-21-004012-primary.txt"
    source.write_text(
        "We are offering 1,000,000 shares. Total public offering price "
        "$25,000,000. Gross proceeds will be used for working capital."
    )

    result = packet_module.build_packets_for_file(source, window_radius=30)
    offering_packets = [packet for packet in result.packets if "offering_terms" in packet.labels]

    assert len(offering_packets) == 1
    assert "we are offering" in offering_packets[0].triggers
    assert "total public offering price" in offering_packets[0].triggers
    assert "gross proceeds" in offering_packets[0].triggers


def test_build_packets_artifact_reports_reduction_metrics(tmp_path: Path) -> None:
    source = tmp_path / "0001493152-26-018973-primary.txt"
    source.write_text(
        "Filler. " * 200
        + "Up to 61,315,970 shares of common stock underlying the Convertible Notes. "
        + "As of April 20, 2026, there were 326,982,727 shares of common stock outstanding."
    )

    artifact = packet_module.build_packets([source], window_radius=120)

    assert artifact["schema"] == "eqi.extraction_packets.v1"
    assert artifact["summary"]["filings"] == 1
    assert artifact["summary"]["packets"] >= 1
    assert 0 < artifact["summary"]["reduction_ratio"] < 1
    filing = artifact["filings"][0]
    assert filing["accession"] == "0001493152-26-018973"
    assert filing["source_path"] == source.name
    assert str(tmp_path) not in json.dumps(filing)
    labels = {label for packet in filing["packets"] for label in packet["labels"]}
    assert "convertible_underlying" in labels
    assert "issuer_state" in labels

    encoded = json.dumps(artifact, sort_keys=True)
    assert "61,315,970" in encoded
