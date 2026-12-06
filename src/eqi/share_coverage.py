"""Read-only share-structure coverage measurement on the production derivation."""
from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, fields, is_dataclass
from datetime import date
from decimal import Decimal as D
from pathlib import Path

from eqi.share_derivation import (
    chain_for, chain_outcomes, derive, outcome, withheld_reverse_intervals)
from eqi.share_events import events
from eqi.share_facts import AUTH, BALANCE, COVER, FORWARD, RATIO2, REVERSE, Fact
from eqi.share_intervals import within
from eqi.share_recordings import build_responder, file_sha256, recording_fetcher, sha256

BASE_TAGS = (COVER, BALANCE, AUTH)
SPLIT_TAGS = (FORWARD, REVERSE, RATIO2)
REPORTER_FORMS = ("10-K", "10-Q", "10-K/A", "10-Q/A")
BUCKETS = ("all", "recent_reporters", "other_issuers")
METRICS = ("cover", "fallback", "authorized", "computable")
BARS = {"cover": D(".9"), "computable": D(".8")}
LARGE_MOVE = D(".2")
SQLITE_SIDECARS = ("-wal", "-shm", "-journal")
SHAPES = (
    "duration_tag_facts", "multi_period_tag_issuers", "multi_value_tag_issuers",
    "disjoint_period_issuers", "second_ratio_pairs", "first_one_second_other_pairs",
    "reverse_tag_facts", "reverse_tag_issuers", "forward_fraction_facts",
    "forward_fraction_intervals", "forward_fraction_in_band",
    "forward_tag_on_fall_intervals", "inverted_intervals", "inverted_remainder_intervals",
    "inverted_rows", "remainder_rows", "flat_after_tagged_move_pairs",
    "withheld_reverse_candidates", "implausible_series_facts", "latest_implausible_issuers",
    "unresolved_large_moves")


class InvalidCIKError(ValueError):
    """The source issuer key is not a canonical CIK."""


class OutputPathError(ValueError):
    """The cover list would overwrite an input or recording."""


class SnapshotError(ValueError):
    """The source is not a standalone rollback-journal SQLite snapshot."""


@dataclass(frozen=True, slots=True)
class SplitPeriods:
    cik: str
    tag: str
    value: D
    distinct_periods: int
    non_overlapping_groups: int


def recent_cutoff(as_of: date) -> date:
    """Twelve calendar months before `as_of`, clamping a leap day to the 28th."""
    try:
        return as_of.replace(year=as_of.year - 1)
    except ValueError:
        return as_of.replace(year=as_of.year - 1, day=28)


def measure(conn, fetch, as_of, symbols=None) -> dict:
    """Cover and computable-twelve-month fractions per CIK, read-only, on the real derivation."""
    rows = conn.execute(
        "SELECT DISTINCT cik,ticker,form_type,filed_date FROM filing_events").fetchall()
    ciks = sorted({r[0] for r in rows if symbols is None or r[1] in symbols}, key=repr)
    lower = recent_cutoff(as_of)
    reporters = {r[0] for r in rows if r[2] in REPORTER_FORMS
                 and r[3] and lower.isoformat() <= r[3] <= as_of.isoformat()}
    counts = {key: {name: 0 for name in ("ciks", *METRICS, "failed")} for key in BUCKETS}
    shapes = {name: 0 for name in SHAPES}
    split_breakdown: list[SplitPeriods] = []
    pair_counts: Counter[tuple[D, D]] = Counter()
    cover_ciks, details = [], []
    for cik in ciks:
        keys = ("all", "recent_reporters" if cik in reporters else "other_issuers")
        for key in keys:
            counts[key]["ciks"] += 1
        try:
            if not isinstance(cik, str) or len(cik) != 10 or not cik.isascii() or not cik.isdecimal():
                raise InvalidCIKError("expected ten ASCII digits")
            facts = [f for tag in BASE_TAGS for f in fetch(cik, tag)]
            source = COVER if any(f.concept == COVER for f in facts) else BALANCE
            probe = derive(facts, source, {})
            # A7 consecutive observations use A3 previous links, not adjacent filing-order rows.
            large = any(o["baseline_shares_prev"] and o["shares_outstanding"] is not None
                        and abs(o["shares_outstanding"] / o["baseline_shares_prev"] - 1)
                        > LARGE_MOVE for o in probe)
            extra = [f for tag in SPLIT_TAGS for f in fetch(cik, tag)] if large else []
            facts += [f for f in extra if f.concept != RATIO2]
            derived = derive(facts, source, {})
            current = [o for o in derived if o["filed_date"] <= as_of.isoformat()]
            cover = any(f.concept == COVER and lower <= f.filed_date <= as_of for f in facts)
            values = dict(cover=int(cover),
                          fallback=int(source == BALANCE and bool(current)),
                          authorized=int(any(f.concept == AUTH and f.filed_date <= as_of
                                            for f in facts)),
                          computable=int(bool(current) and current[-1]["ratio_12m"] is not None))
            shape_counts, split_periods, paired_filings = issuer_shapes(cik, facts, extra, derived)
            if any(f.concept == COVER for f in facts):
                cover_ciks.append(cik)
            for key in keys:
                for metric, value in values.items():
                    counts[key][metric] += value
            for name, value in shape_counts.items():
                shapes[name] += value
            split_breakdown.extend(split_periods)
            pair_counts.update((first, second) for pair in paired_filings
                               for first in pair[FORWARD] for second in pair[RATIO2])
            details.append({"cik": cik, "source_tag": source, "observations": len(current),
                            "latest": current[-1] if current else None})
        except (ValueError, OSError) as exc:
            for key in keys:
                counts[key]["failed"] += 1
            details.append({"cik": str(cik), "error_type": type(exc).__name__})
    buckets = {}
    for key, count in counts.items():
        share = count["ciks"]
        buckets[key] = {**count, **{m + "_fraction": count[m] / share if share else None
                                    for m in METRICS}}
    return dict(buckets, cover_ciks=sorted(cover_ciks), details=details,
                shapes=shapes, shape_breakdowns={
                    "split_periods": split_breakdown,
                    "second_ratio_pairs": [
                        {"first_ratio": canonical_decimal(first), "second_ratio": canonical_decimal(second),
                         "occurrences": count}
                        for (first, second), count in sorted(pair_counts.items())]},
                as_of=as_of.isoformat(),
                recent_since=lower.isoformat(),
                symbols=sorted(symbols) if symbols is not None else None)


def tag_groups(facts, concept, known):
    """One tag's known facts in the connected overlap groups `events` builds, earliest first:
    (group, event end). A fact counts when it is filed on or before `known`; a value of one or
    below is dropped, as `events` drops it."""
    groups: list[list[Fact]] = []
    for f in sorted((f for f in facts if f.concept == concept and f.filed_date <= known
                     and f.value > 0 and f.value != 1),
                    key=lambda f: (f.period_start or f.period_end, f.period_end,
                                   f.filed_date, f.accession)):
        low = f.period_start or f.period_end
        if groups and low <= max(g.period_end for g in groups[-1]):
            groups[-1].append(f)
        else:
            groups.append([f])
    return [(group, min(f.period_end for f in group)) for group in groups]


def tag_events(facts, known):
    """Every forward or reverse tag event `events` would see, as (concept, value, event end);
    the value is the first-filed fact's, the one `events` selects."""
    return [(concept, min(group, key=lambda f: (f.filed_date, f.accession, f.period_end)).value,
             end)
            for concept in (FORWARD, REVERSE)
            for group, end in tag_groups(facts, concept, known)]


def canonical_decimal(value: D) -> D:
    """Strip trailing zeros without applying the Decimal context's rounding."""
    if not value:
        return D(0)
    sign, digits, exponent = value.as_tuple()
    assert isinstance(exponent, int)  # Companyconcept decoding rejects nonfinite values.
    end = len(digits)
    while digits[end - 1] == 0:
        end -= 1
    return D((sign, digits[:end], exponent + len(digits) - end))


def split_period_summary(cik: str, tags: list[Fact]) -> list[SplitPeriods]:
    periods_by_value: dict[tuple[str, D], set[tuple[date | None, date]]] = {}
    for f in tags:
        if f.concept in (FORWARD, REVERSE):
            periods_by_value.setdefault((f.concept, f.value), set()).add((f.period_start, f.period_end))
    summary = []
    for (tag, value), periods in sorted(periods_by_value.items()):
        groups = 0
        high = date.min
        for low, end in sorted((start or end, end) for start, end in periods):
            if groups == 0 or low > high:
                groups += 1
            high = max(high, end)
        summary.append(SplitPeriods(cik, tag, canonical_decimal(value), len(periods), groups))
    return summary


def ratio_pairs(facts):
    """Filing-and-period pairs of first- and second-ratio facts: {key: {concept: values}}."""
    pairs: dict[tuple[str, date], dict[str, set[D]]] = {}
    for f in facts:
        if f.concept in (FORWARD, RATIO2):
            pairs.setdefault((f.accession, f.period_end), {}).setdefault(
                f.concept, set()).add(f.value)
    return pairs


def tagged_multiplier(facts, earlier, later, known):
    """The event multiplier of an interval driven by a forward whole-number tag, else None."""
    e = events(facts, date.fromisoformat(earlier["period_end"]),
               date.fromisoformat(later["period_end"]), known)
    if e.present and not e.conflict and not e.reverse and e.multiplier >= 1:
        return e.multiplier
    return None


def issuer_shapes(cik, facts, probe, observations):
    """One issuer's contribution to every A7 shape: its fetched tag facts, its series tag, and
    each known observation's own previous interval as known on that observation's filing date."""
    tags = [f for f in dict.fromkeys(facts + probe) if f.concept in SPLIT_TAGS]
    forward = [f for f in tags if f.concept == FORWARD]
    split_periods = split_period_summary(cik, tags)
    forward_periods = [p for p in split_periods if p.tag == FORWARD]
    reverse = [f for f in tags if f.concept == REVERSE]
    both = [v for v in ratio_pairs(tags).values() if FORWARD in v and RATIO2 in v]
    series_tag = COVER if any(f.concept == COVER for f in facts) else BALANCE
    series = [f for f in facts if f.concept == series_tag]
    latest = max(series, key=lambda f: (f.filed_date, f.period_end, f.accession), default=None)
    counts: dict[str, int] = {name: 0 for name in SHAPES}
    counts.update(
        duration_tag_facts=sum(f.period_start is not None for f in forward + reverse),
        multi_period_tag_issuers=any(p.distinct_periods > 1 for p in forward_periods),
        multi_value_tag_issuers=len(forward_periods) > 1,
        disjoint_period_issuers=any(p.value > 0 and p.value != 1 and p.non_overlapping_groups > 1
                                    for p in forward_periods),
        second_ratio_pairs=len(both),
        first_one_second_other_pairs=sum(
            D(1) in v[FORWARD] and any(second != 1 for second in v[RATIO2]) for v in both),
        reverse_tag_facts=len(reverse),
        reverse_tag_issuers=bool(reverse),
        forward_fraction_facts=sum(f.value < 1 for f in forward),
        implausible_series_facts=sum(f.value <= 1 for f in series),
        latest_implausible_issuers=latest is not None and latest.value <= 1,
    )
    withheld = set()
    for index, row in enumerate(observations):
        if row["shares_outstanding"] is None:
            continue
        known = date.fromisoformat(row["filed_date"])
        prefix = observations[:index]
        links = chain_for(prefix, row)
        withheld |= withheld_reverse_intervals(facts, prefix, row, links, known)
        for name, value in row_shapes(facts, row, links, known).items():
            counts[name] += value
    counts["withheld_reverse_candidates"] = len(withheld)
    return counts, split_periods, both


def row_shapes(facts, row, links, known):
    """Shapes of one known observation: its row flags and its own previous interval."""
    inverted = [o for _, o in chain_outcomes(facts, row, links, known)
                if "split_tag_inverted" in o.flags]
    baseline = row["baseline_shares_prev"]
    counts: dict[str, int] = {
        "inverted_rows": bool(inverted),
        "remainder_rows": bool(inverted) and max(o.ratio for o in inverted) >= D(".25"),
        "unresolved_large_moves": baseline is not None and row["ratio_prev"] is None
        and abs(row["shares_outstanding"] / baseline - 1) > LARGE_MOVE,
    }
    earlier = links[(row["accession"], row["period_end"])]
    if earlier is None:
        return counts
    start, end = (date.fromisoformat(o["period_end"]) for o in (earlier, row))
    c = row["shares_outstanding"] / earlier["shares_outstanding"]
    o = outcome(facts, earlier, row, known)
    inverted_interval = "split_tag_inverted" in o.flags
    in_band = o.ratio is not None and within(o.ratio + 1, D(1), 1)
    sitting = [(concept, value, event_end)
               for concept, value, event_end in tag_events(facts, known)
               if start < event_end <= end]
    fraction = any(concept == FORWARD and value < 1 for concept, value, _ in sitting)
    driven = tagged_multiplier(facts, earlier, row, known)
    before = links[(earlier["accession"], earlier["period_end"])]
    moved = earlier["shares_outstanding"] / before["shares_outstanding"] if before else None
    # A7: tag events sitting on a flat interval whose previous interval moved by their value
    # or its reciprocal, a split tagged over a later period.
    counts.update(
        forward_fraction_intervals=o.source == "xbrl_tag" and fraction,
        forward_fraction_in_band=o.source == "xbrl_tag" and fraction and in_band,
        forward_tag_on_fall_intervals=driven is not None and c < 1,
        inverted_intervals=inverted_interval,
        inverted_remainder_intervals=inverted_interval and o.ratio is not None
        and o.ratio >= D(".25"),
        flat_after_tagged_move_pairs=sum(
            within(moved, value, 1) or within(moved, D(1) / value, 1)
            for _, value, _ in sitting)
        if before is not None and within(c, D(1), 1) else 0,
    )
    return counts


def jsonable(value):
    """Dates as ISO text and Decimals as their exact string, recursively."""
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: jsonable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, D):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable(v) for v in value]
    return value


def code_commit() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True,
                              check=True, cwd=Path(__file__).resolve().parent).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m eqi.share_coverage")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--as-of", type=date.fromisoformat, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--recordings", type=Path)
    mode.add_argument("--capture", type=Path)
    parser.add_argument("--cover-ciks", type=Path, required=True)
    parser.add_argument("--symbols-file", type=Path)
    return parser.parse_args(argv)


def read_symbols(path: Path | None) -> set[str] | None:
    """Owner-supplied tickers, stripped and upper-cased; an explicitly empty file is rejected."""
    if path is None:
        return None
    symbols = {line.strip().upper() for line in path.read_text().splitlines() if line.strip()}
    if not symbols:
        raise ValueError(f"symbols file {path} is empty")
    return symbols


def evaluate_bars(measured: dict) -> dict[str, dict[str, object]]:
    """The two S0 bars on recent reporters: pass, fail, or null when the denominator is zero."""
    recent = measured["recent_reporters"]
    bars = {}
    for metric, floor in BARS.items():
        fraction = recent[metric + "_fraction"]
        bars[metric] = {"fraction": fraction, "minimum": floor,
                        "pass": None if fraction is None else fraction >= float(floor)}
    return bars


def validate_cover_output(args: argparse.Namespace, source: Path) -> None:
    """Check output aliases before SQLite or capture can create files."""
    output: Path = args.cover_ciks
    directory: Path = args.recordings if args.recordings is not None else args.capture
    try:
        resolved = output.resolve()
        root = directory.resolve()
        sidecars = tuple(source.with_name(source.name + suffix) for suffix in SQLITE_SIDECARS)
        if args.capture is not None:
            inputs: tuple[tuple[str, Path | None], ...] = (
                ("--db", args.db), ("--symbols-file", args.symbols_file))
            for option, path in inputs:
                if path is not None and (path.resolve().is_relative_to(root)
                                         or path.parent.resolve().is_relative_to(root)):
                    raise OutputPathError(f"{option} must be outside the --capture directory: {path}")
            # Recursive mkdir can create a prefix that disappears when resolving `..`.
            capture_paths = (root, *(parent.resolve() for parent in directory.absolute().parents))
            for sidecar in sidecars:
                if any(path.is_relative_to(sidecar) for path in capture_paths):
                    raise OutputPathError(f"--capture uses reserved SQLite sidecar path: {sidecar}")
        if resolved.is_relative_to(root) or output.parent.resolve().is_relative_to(root):
            raise OutputPathError(f"--cover-ciks must be outside the recordings directory: {output}")
        protected = [source, *sidecars]
        if args.symbols_file is not None:
            protected.append(args.symbols_file)
        for path in protected:
            try:
                aliases_input = resolved == path.resolve() or resolved.samefile(path)
            except FileNotFoundError:
                continue
            if aliases_input:
                raise OutputPathError(f"--cover-ciks aliases input {path}: {output}")
        if resolved.exists() and resolved.stat().st_nlink > 1:
            for path in root.rglob("*"):
                if not path.is_symlink() and path.is_file() and resolved.samefile(path):
                    raise OutputPathError(f"--cover-ciks aliases recording {path}: {output}")
    except RuntimeError as exc:
        raise OutputPathError(f"cannot resolve --cover-ciks or its inputs: {exc}") from exc


def require_standalone_snapshot(source: Path) -> None:
    for suffix in SQLITE_SIDECARS:
        sidecar = source.with_name(source.name + suffix)
        try:
            sidecar.lstat()
        except FileNotFoundError:
            continue
        raise SnapshotError(f"SQLite sidecar exists: {sidecar}; prepare a standalone copy")
    with source.open("rb") as handle:
        header = handle.read(100)
    if len(header) != 100 or not header.startswith(b"SQLite format 3\x00"):
        raise SnapshotError(f"not a SQLite snapshot: {source}")
    # SQLite file format offsets 18 and 19 are the write and read versions.
    if header[18:20] != b"\x01\x01":
        raise SnapshotError(f"not a rollback-journal snapshot: {source}; prepare a standalone copy")


def run(args: argparse.Namespace, command: list[str]) -> dict:
    """Measure one read-only source snapshot and assemble the report."""
    source = Path(args.db).resolve()
    validate_cover_output(args, source)
    symbols = read_symbols(args.symbols_file)
    require_standalone_snapshot(source)
    report: dict = {"as_of": args.as_of, "code_commit": code_commit(), "command": command,
                    "source": {"path": str(source), "sha256": file_sha256(source)}}
    responder = build_responder(args.recordings, args.capture)
    conn = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)
    try:
        conn.execute("PRAGMA query_only=1")
        measured = measure(
            conn, lambda cik, concept: recording_fetcher(cik, concept, responder.response),
            args.as_of, symbols)
    finally:
        conn.close()
    cover = "".join(f"{cik}\n" for cik in measured["cover_ciks"]).encode()
    args.cover_ciks.write_bytes(cover)
    details = measured.pop("details")
    report.update(
        measured, bars=evaluate_bars(measured),
        issuers=[d for d in details if "error_type" not in d],
        errors=[{"cik": d["cik"], "error_type": d["error_type"]}
                for d in details if "error_type" in d],
        cover_ciks={"count": len(cover.splitlines()), "sha256": sha256(cover),
                    "path": str(args.cover_ciks)},
        acquisition={"started_at": responder.started, "finished_at": responder.finished,
                     "requests": responder.requests})
    return report


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        report = run(args, [sys.executable, "-m", "eqi.share_coverage",
                            *(sys.argv[1:] if argv is None else argv)])
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"share-structure coverage failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    json.dump(jsonable(report), sys.stdout, indent=2, sort_keys=True)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
