#!/usr/bin/env python3
"""Build deterministic source packets for EQI extraction experiments.

This read-only PoC accepts cached filing text files and emits compact JSON
packets with exact source offsets, trigger labels, candidate numbers, and size
metrics. It does not accept facts, write database rows, or mutate EQI state.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import re
from typing import Iterable, Sequence


AnchorLabel = str


@dataclass(frozen=True)
class AnchorPattern:
    label: AnchorLabel
    trigger: str
    pattern: re.Pattern[str]
    priority: int


@dataclass
class AnchorWindow:
    start: int
    end: int
    labels: set[AnchorLabel]
    triggers: set[str]
    priority_score: int


@dataclass(frozen=True)
class CandidateNumber:
    raw: str
    normalized: float | None
    kind: str
    start: int
    end: int


@dataclass(frozen=True)
class Packet:
    packet_id: str
    accession: str
    labels: tuple[AnchorLabel, ...]
    triggers: tuple[str, ...]
    start: int
    end: int
    char_count: int
    priority_score: int
    tableish: bool
    text_sha256: str
    text: str
    candidate_numbers: tuple[CandidateNumber, ...]


@dataclass(frozen=True)
class FilingPacketResult:
    accession: str
    source_path: str
    source_chars: int
    source_sha256: str
    window_radius: int
    max_packets: int
    packet_chars: int
    reduction_ratio: float
    packets: tuple[Packet, ...]


_ANCHORS: tuple[AnchorPattern, ...] = (
    AnchorPattern("offering_terms", "common stock offered by selling shareholders", re.compile(r"\bcommon\s+stock\s+offered\s+by\s+selling\s+shareholders\b", re.I), 85),
    AnchorPattern("offering_terms", "shares offered", re.compile(r"\bshares?\s+offered\b", re.I), 60),
    AnchorPattern("offering_terms", "we are offering", re.compile(r"\bwe\s+are\s+offering\b", re.I), 70),
    AnchorPattern("offering_terms", "public offering price", re.compile(r"\bpublic\s+offering\s+price\b", re.I), 60),
    AnchorPattern("offering_terms", "gross proceeds", re.compile(r"\bgross\s+proceeds\b", re.I), 55),
    AnchorPattern("offering_terms", "total public offering price", re.compile(r"\btotal\s+public\s+offering\s+prices?\b", re.I), 75),
    AnchorPattern("offering_terms", "underwriters exercise option", re.compile(r"\bunderwriters\s+exercise\s+(?:in\s+full\s+)?(?:their\s+)?option\b", re.I), 75),
    AnchorPattern("offering_terms", "option to purchase additional shares", re.compile(r"\boption\s+to\s+purchase\s+additional\s+shares\b", re.I), 75),
    AnchorPattern("registration_capacity", "calculation of registration fee", re.compile(r"\bcalculation\s+of\s+registration\s+fee\b", re.I), 95),
    AnchorPattern("registration_capacity", "calculation of filing fee", re.compile(r"\bcalculation\s+of\s+filing\s+fee\b", re.I), 95),
    AnchorPattern("registration_capacity", "amount registered", re.compile(r"\bamount\s+registered\b", re.I), 85),
    AnchorPattern("registration_capacity", "maximum aggregate offering", re.compile(r"\bmaximum\s+aggregate\s+offering\s+(?:price|amount)\b", re.I), 90),
    AnchorPattern("registration_capacity", "registered hereby", re.compile(r"\bregistered\s+(?:hereby|hereunder)\b", re.I), 65),
    AnchorPattern("registration_capacity", "shelf registration", re.compile(r"\bshelf\s+registration\b", re.I), 55),
    AnchorPattern("warrant_underlying", "warrants to purchase", re.compile(r"\bwarrants?\s+to\s+purchase\b", re.I), 80),
    AnchorPattern("warrant_underlying", "issuable upon exercise", re.compile(r"\bissuable\s+upon\s+(?:the\s+)?exercise\b", re.I), 75),
    AnchorPattern("warrant_underlying", "underlying warrants", re.compile(r"\bunderlying\s+(?:the\s+)?(?:common\s+)?warrants?\b", re.I), 75),
    AnchorPattern("convertible_underlying", "convertible notes", re.compile(r"\bconvertible\s+notes?\b", re.I), 85),
    AnchorPattern("convertible_underlying", "underlying the convertible", re.compile(r"\bunderlying\s+(?:the\s+)?convertible\b", re.I), 90),
    AnchorPattern("convertible_underlying", "issuable pursuant to", re.compile(r"\bissuable\s+pursuant\s+to\b", re.I), 65),
    AnchorPattern("issuer_state", "shares outstanding", re.compile(r"\bshares?\s+(?:of\s+common\s+stock\s+)?outstanding\b", re.I), 80),
    AnchorPattern("issuer_state", "common stock outstanding after", re.compile(r"\bcommon\s+stock\s+outstanding\s+after\b", re.I), 85),
    AnchorPattern("merger_trap", "merger", re.compile(r"\bmerger\b", re.I), 100),
    AnchorPattern("merger_trap", "exchange ratio", re.compile(r"\bexchange\s+ratio\b", re.I), 100),
    AnchorPattern("merger_trap", "proxy statement", re.compile(r"\bproxy\s+statement\b", re.I), 95),
    AnchorPattern("merger_trap", "merger consideration", re.compile(r"\bmerger\s+consideration\b", re.I), 100),
)

_MONEY_RE = re.compile(r"\$\s*\d{1,3}(?:,\d{3})*(?:\.\d+)?|\$\s*\d+(?:\.\d+)?", re.I)
_NUMBER_RE = re.compile(r"(?<![A-Za-z])\d{1,3}(?:,\d{3})+(?:\.\d+)?|(?<![A-Za-z])\d+\.\d+")
_PERCENT_RE = re.compile(r"\d+(?:\.\d+)?\s*%")
_TABLEISH_RE = re.compile(
    r"\b(?:calculation\s+of\s+(?:registration|filing)\s+fee|amount\s+registered|"
    r"fee\s+calculation\s+rule|maximum\s+aggregate\s+offering|security\s+type|"
    r"proposed\s+maximum\s+offering\s+price\s+per\s+(?:unit|share))\b",
    re.I,
)
_ACCESSION_RE = re.compile(r"\d{10}-\d{2}-\d{6}")


def build_packets_for_file(
    source_path: Path,
    *,
    accession: str | None = None,
    window_radius: int = 900,
    max_packets: int = 18,
) -> FilingPacketResult:
    if window_radius <= 0:
        raise ValueError("window_radius must be positive")
    if max_packets <= 0:
        raise ValueError("max_packets must be positive")
    text = source_path.read_text(errors="replace")
    resolved_accession = accession or _infer_accession(source_path)
    anchors = _find_anchor_windows(text, window_radius=window_radius)
    packets = _build_packets(text, resolved_accession, anchors, max_packets=max_packets)
    packet_chars = sum(packet.char_count for packet in packets)
    return FilingPacketResult(
        accession=resolved_accession,
        source_path=str(source_path),
        source_chars=len(text),
        source_sha256=_sha256(text),
        window_radius=window_radius,
        max_packets=max_packets,
        packet_chars=packet_chars,
        reduction_ratio=(packet_chars / len(text)) if text else 0.0,
        packets=tuple(packets),
    )


def build_packets(
    inputs: Sequence[Path],
    *,
    window_radius: int = 900,
    max_packets: int = 18,
) -> dict[str, object]:
    results = tuple(
        build_packets_for_file(path, window_radius=window_radius, max_packets=max_packets)
        for path in inputs
    )
    return {
        "schema": "eqi.extraction_packets.v1",
        "summary": {
            "filings": len(results),
            "source_chars": sum(result.source_chars for result in results),
            "packet_chars": sum(result.packet_chars for result in results),
            "reduction_ratio": _safe_ratio(
                sum(result.packet_chars for result in results),
                sum(result.source_chars for result in results),
            ),
            "packets": sum(len(result.packets) for result in results),
        },
        "filings": [asdict(result) for result in results],
    }


def _find_anchor_windows(text: str, *, window_radius: int) -> list[AnchorWindow]:
    windows: list[AnchorWindow] = []
    for anchor in _ANCHORS:
        for match in anchor.pattern.finditer(text):
            start = max(0, match.start() - window_radius)
            end = min(len(text), match.end() + window_radius)
            windows.append(AnchorWindow(start, end, {anchor.label}, {anchor.trigger}, anchor.priority))
    windows.sort(key=lambda item: (item.start, item.end, sorted(item.labels)))
    return _merge_windows(windows, max_merged_chars=max(window_radius * 4, window_radius + 500))


def _merge_windows(windows: Sequence[AnchorWindow], *, max_merged_chars: int) -> list[AnchorWindow]:
    merged: list[AnchorWindow] = []
    for window in windows:
        if not merged:
            merged.append(window)
            continue
        current = merged[-1]
        merged_end = max(current.end, window.end)
        would_chain_too_far = merged_end - current.start > max_merged_chars
        if window.start > current.end or would_chain_too_far:
            merged.append(window)
            continue
        current.end = merged_end
        current.labels.update(window.labels)
        current.triggers.update(window.triggers)
        current.priority_score += window.priority_score
    return merged


def _select_windows(windows: Sequence[AnchorWindow], *, max_packets: int) -> list[AnchorWindow]:
    selected: dict[tuple[int, int], AnchorWindow] = {}
    labels = sorted({label for window in windows for label in window.labels})
    for label in labels:
        label_windows = sorted(
            (window for window in windows if label in window.labels),
            key=lambda item: (-item.priority_score, item.start, item.end),
        )
        for window in label_windows[:2]:
            if len(selected) >= max_packets:
                return list(selected.values())
            selected[(window.start, window.end)] = window

    for window in sorted(windows, key=lambda item: (-item.priority_score, item.start, item.end)):
        if len(selected) >= max_packets:
            break
        selected[(window.start, window.end)] = window
    return list(selected.values())


def _build_packets(
    text: str,
    accession: str,
    windows: Sequence[AnchorWindow],
    *,
    max_packets: int,
) -> list[Packet]:
    sorted_windows = _select_windows(windows, max_packets=max_packets)
    packets: list[Packet] = []
    for index, window in enumerate(sorted(sorted_windows, key=lambda item: (item.start, item.end)), start=1):
        start = window.start
        end = window.end
        quote = text[start:end]
        labels = tuple(sorted(window.labels))
        triggers = tuple(sorted(window.triggers))
        packets.append(
            Packet(
                packet_id=f"{accession}-p{index:03d}",
                accession=accession,
                labels=labels,
                triggers=triggers,
                start=start,
                end=end,
                char_count=len(quote),
                priority_score=window.priority_score,
                tableish=_is_tableish(quote),
                text_sha256=_sha256(quote),
                text=quote,
                candidate_numbers=tuple(_candidate_numbers(quote, source_offset=start)),
            )
        )
    return packets


def _candidate_numbers(text: str, *, source_offset: int) -> Iterable[CandidateNumber]:
    seen: set[tuple[int, int, str]] = set()
    for kind, pattern in (("money", _MONEY_RE), ("percent", _PERCENT_RE), ("number", _NUMBER_RE)):
        for match in pattern.finditer(text):
            key = (match.start(), match.end(), kind)
            if key in seen:
                continue
            seen.add(key)
            raw = match.group(0)
            yield CandidateNumber(
                raw=raw,
                normalized=_parse_numeric(raw),
                kind=kind,
                start=source_offset + match.start(),
                end=source_offset + match.end(),
            )


def _parse_numeric(raw: str) -> float | None:
    cleaned = raw.replace("$", "").replace(",", "").replace("%", "").strip()
    try:
        return float(cleaned)
    except ValueError:
        return None


def _is_tableish(text: str) -> bool:
    if "<table" in text.lower() or "|" in text:
        return True
    money_count = len(_MONEY_RE.findall(text))
    number_count = len(_NUMBER_RE.findall(text))
    return _TABLEISH_RE.search(text) is not None and (money_count + number_count) >= 3


def _infer_accession(path: Path) -> str:
    match = _ACCESSION_RE.search(path.name)
    if match:
        return match.group(0)
    compact_match = re.search(r"(\d{10})(\d{2})(\d{6})", path.name)
    if compact_match:
        return f"{compact_match.group(1)}-{compact_match.group(2)}-{compact_match.group(3)}"
    return path.stem


def _safe_ratio(numerator: int, denominator: int) -> float:
    return 0.0 if denominator == 0 else numerator / denominator


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="+", type=Path, help="Cached filing text files to packetize")
    parser.add_argument("--output", "-o", type=Path, help="Write JSON artifact to this path")
    parser.add_argument("--window-radius", type=int, default=900)
    parser.add_argument("--max-packets", type=int, default=18)
    args = parser.parse_args()

    artifact = build_packets(args.inputs, window_radius=args.window_radius, max_packets=args.max_packets)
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
