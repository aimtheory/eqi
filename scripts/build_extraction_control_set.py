#!/usr/bin/env python3
"""Build an adjudicated EQI extraction control set from cached filing text.

The artifact produced here is a benchmark/control fixture: every accepted or
rejected candidate is tied to an exact primary-text offset and hash, while
fields unavailable from the cited primary text are explicit abstentions. This
script is read-only with respect to EQI runtime state.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
from typing import Literal, Sequence


Decision = Literal["accept", "reject", "abstain"]


@dataclass(frozen=True)
class ControlItemSpec:
    item_id: str
    accession: str
    source_file: str
    target_field: str
    decision: Decision
    rationale: str
    raw_value: str | None = None
    normalized_value: int | float | None = None
    normalized_kind: str | None = None
    unit: str | None = None
    currency: str | None = None
    span_start: int | None = None


CONTROL_ITEMS: tuple[ControlItemSpec, ...] = (
    ControlItemSpec("nrc_offering_shares", "0001437749-21-017306", "0001437749-21-017306-primary.txt", "offering.shares_offered", "accept", "Prospectus supplement cover states common stock offered by selling shareholders.", "14,524,566", 14524566, "integer", "shares", None, 176),
    ControlItemSpec("smithfield_base_offering_shares", "0001628280-25-001928", "0001628280-25-001928-primary.txt", "offering.shares_offered", "accept", "Cover page states total common stock shares in the offering.", "34,800,000", 34800000, "integer", "shares", None, 4083),
    ControlItemSpec("smithfield_offering_shares_with_option", "0001628280-25-001928", "0001628280-25-001928-primary.txt", "offering.shares_offered_including_underwriter_option", "accept", "Prospectus states total shares if the underwriters exercise their option in full.", "40,020,000", 40020000, "integer", "shares", None, 695671),
    ControlItemSpec("smithfield_outstanding_after_offering", "0001628280-25-001928", "0001628280-25-001928-primary.txt", "issuer.shares_outstanding_after_offering", "accept", "Offering summary states common stock outstanding after the offering.", "397,469,232", 397469232, "integer", "shares", None, 90326),
    ControlItemSpec("smithfield_assumed_midpoint_price", "0001628280-25-001928", "0001628280-25-001928-primary.txt", "offering.price_per_share", "reject", "This is an assumed midpoint of a price range, not an exact offering price.", "$25.00", 25.0, "money", "per_share", "USD", 90911),
    ControlItemSpec("smithfield_fee_table_aggregate_missing", "0001628280-25-001928", "0001628280-25-001928-primary.txt", "registration_capacity.maximum_aggregate_offering_price", "abstain", "The previously curated fee-table aggregate value is not present in this cached primary text; primary-text-only extraction must abstain."),
    ControlItemSpec("sanara_2021_offering_shares", "0001493152-21-004012", "0001493152-21-004012-primary.txt", "offering.shares_offered", "accept", "Prospectus supplement cover states the shares being offered.", "1,100,000", 1100000, "integer", "shares", None, 190),
    ControlItemSpec("sanara_2021_price_per_share", "0001493152-21-004012", "0001493152-21-004012-primary.txt", "offering.price_per_share", "accept", "Offering table states the public offering price per share.", "$ 25.00", 25.0, "money", "per_share", "USD", 1184),
    ControlItemSpec("sanara_2021_gross_proceeds", "0001493152-21-004012", "0001493152-21-004012-primary.txt", "offering.gross_proceeds", "accept", "Offering table states the total public offering price before discounts.", "$ 27,500,000.00", 27500000.0, "money", "total", "USD", 1192),
    ControlItemSpec("microvision_2026_convertible_underlying_shares", "0001493152-26-018973", "0001493152-26-018973-primary.txt", "convertible.underlying_shares", "accept", "MicroVision prospectus states shares offered are issuable pursuant to the Convertible Notes.", "61,315,970", 61315970, "integer", "shares", None, 4728),
    ControlItemSpec("microvision_2026_issuer_outstanding", "0001493152-26-018973", "0001493152-26-018973-primary.txt", "issuer.shares_outstanding", "accept", "MicroVision prospectus states common stock outstanding as of April 20, 2026.", "326,982,727", 326982727, "integer", "shares", None, 23264),
    ControlItemSpec("microvision_2026_warrant_underlying_absent", "0001493152-26-018973", "0001493152-26-018973-primary.txt", "warrant.underlying_shares", "abstain", "This MicroVision control filing supports convertible underlying shares, not a distinct exact warrant-underlying share count."),
    ControlItemSpec("merger_proxy_exchange_ratio_trap", "0001193125-21-318592", "0001193125-21-318592-primary.txt", "negative_control.merger_exchange_ratio", "reject", "This is merger consideration, not an EQI offering, registration, warrant, or convertible dilution fact.", "2.884", 2.884, "decimal", "exchange_ratio", None, 1842),
    ControlItemSpec("merger_proxy_cash_consideration_trap", "0001193125-21-318592", "0001193125-21-318592-primary.txt", "negative_control.merger_cash_consideration", "reject", "This is merger cash consideration, not an offering price or registration-capacity fact.", "$90.00", 90.0, "money", "per_share_cash_consideration", "USD", 1974),
    ControlItemSpec("merger_proxy_preferred_par_value_trap", "0001193125-21-318592", "0001193125-21-318592-primary.txt", "negative_control.preferred_par_value", "reject", "This is preferred-stock par value in a merger proxy, not an EQI offering price.", "$25.00", 25.0, "money", "par_value", "USD", 2142),
    ControlItemSpec("merger_proxy_economic_dilution_fields_absent", "0001193125-21-318592", "0001193125-21-318592-primary.txt", "extraction.eqi_dilution_fields", "abstain", "The document is a merger/proxy negative control; EQI dilution extraction fields should remain empty."),
)


def build_control_set(source_dir: Path, specs: Sequence[ControlItemSpec] = CONTROL_ITEMS) -> dict[str, object]:
    sources = _load_sources(source_dir, specs)
    items = [_build_item(spec, sources[spec.source_file]) for spec in specs]
    return {
        "schema": "eqi.extraction_control_set.v1",
        "purpose": "adjudicated ground truth for small-model EQI extraction evaluation",
        "source_contract": "cached primary text only; unavailable fields require abstention",
        "summary": _summary(items),
        "items": items,
    }


def validate_control_set(artifact: dict[str, object]) -> list[str]:
    errors: list[str] = []
    if artifact.get("schema") != "eqi.extraction_control_set.v1":
        errors.append("unexpected schema")
    seen: set[str] = set()
    items = artifact.get("items")
    if not isinstance(items, list):
        return errors + ["items must be a list"]
    for item in items:
        if not isinstance(item, dict):
            errors.append("item must be an object")
            continue
        item_id = str(item.get("item_id", ""))
        if item_id in seen:
            errors.append(f"duplicate item_id {item_id}")
        seen.add(item_id)
        decision = item.get("decision")
        span = item.get("span")
        if decision not in {"accept", "reject", "abstain"}:
            errors.append(f"{item_id} has invalid decision {decision!r}")
        if decision in {"accept", "reject"} and not span:
            errors.append(f"{item_id} requires a span")
        if decision == "abstain" and span is not None:
            errors.append(f"{item_id} abstain item must not have a span")
        if isinstance(span, dict):
            text = str(span.get("text", ""))
            if span.get("sha256") != _sha256(text):
                errors.append(f"{item_id} span sha mismatch")
            if item.get("raw_value") != text:
                errors.append(f"{item_id} raw value does not match span text")
            if int(span.get("end", 0)) - int(span.get("start", 0)) != len(text):
                errors.append(f"{item_id} span length mismatch")
        if decision == "abstain" and item.get("normalized") is not None:
            errors.append(f"{item_id} abstain item must not have normalized value")
    return errors


def _load_sources(source_dir: Path, specs: Sequence[ControlItemSpec]) -> dict[str, str]:
    sources: dict[str, str] = {}
    for source_file in sorted({spec.source_file for spec in specs}):
        path = source_dir / source_file
        if not path.exists():
            raise FileNotFoundError(path)
        sources[source_file] = path.read_text(errors="replace")
    return sources


def _build_item(spec: ControlItemSpec, source_text: str) -> dict[str, object]:
    return {
        "item_id": spec.item_id,
        "accession": spec.accession,
        "source": {
            "document": spec.source_file,
            "sha256": _sha256(source_text),
            "char_count": len(source_text),
        },
        "target_field": spec.target_field,
        "decision": spec.decision,
        "raw_value": spec.raw_value,
        "normalized": _normalized(spec),
        "span": _span(spec, source_text),
        "rationale": spec.rationale,
    }


def _normalized(spec: ControlItemSpec) -> dict[str, object] | None:
    if spec.normalized_value is None:
        return None
    normalized: dict[str, object] = {"kind": spec.normalized_kind or "unknown", "value": spec.normalized_value}
    if spec.unit is not None:
        normalized["unit"] = spec.unit
    if spec.currency is not None:
        normalized["currency"] = spec.currency
    return normalized


def _span(spec: ControlItemSpec, source_text: str) -> dict[str, object] | None:
    if spec.raw_value is None:
        return None
    if spec.span_start is None:
        raise ValueError(f"{spec.item_id} has raw_value but no span_start")
    start = spec.span_start
    end = start + len(spec.raw_value)
    actual = source_text[start:end]
    if actual != spec.raw_value:
        raise ValueError(f"{spec.item_id} span mismatch at {start}: expected {spec.raw_value!r}, got {actual!r}")
    return {
        "start": start,
        "end": end,
        "text": actual,
        "sha256": _sha256(actual),
        "context_before": source_text[max(0, start - 160) : start],
        "context_after": source_text[end : min(len(source_text), end + 220)],
    }


def _summary(items: Sequence[dict[str, object]]) -> dict[str, object]:
    decisions = {"accept": 0, "reject": 0, "abstain": 0}
    for item in items:
        decisions[str(item["decision"])] += 1
    return {
        "items": len(items),
        "filings": len({str(item["accession"]) for item in items}),
        "accept": decisions["accept"],
        "reject": decisions["reject"],
        "abstain": decisions["abstain"],
        "span_backed_items": sum(1 for item in items if item["span"] is not None),
    }


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", required=True, type=Path)
    parser.add_argument("--output", "-o", type=Path)
    parser.add_argument("--validate", action="store_true")
    args = parser.parse_args()

    artifact = build_control_set(args.source_dir)
    if args.validate:
        errors = validate_control_set(artifact)
        if errors:
            for error in errors:
                print(error)
            return 1
    encoded = json.dumps(artifact, indent=2, sort_keys=True)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = args.output.with_suffix(args.output.suffix + ".tmp")
        tmp_path.write_text(encoded + "\n")
        tmp_path.replace(args.output)
    else:
        print(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
