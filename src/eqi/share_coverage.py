"""Read-only share-structure coverage measurement on the production derivation."""
# allow: SIZE_OK — the plan fixes one module for measure, shape counters, report and CLI.
from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from dataclasses import fields, is_dataclass
from datetime import date
from decimal import Decimal as D
from pathlib import Path

from eqi.share_derivation import (
    chain_for, chain_outcomes, derive, outcome, withheld_reverse_intervals)
from eqi.share_events import events
from eqi.share_facts import AUTH, BALANCE, COVER, FORWARD, RATIO2, REVERSE
from eqi.share_intervals import within
from eqi.share_recordings import build_responder, file_sha256, recording_fetcher, sha256

BASE_TAGS = (COVER, BALANCE, AUTH)
SPLIT_TAGS = (FORWARD, REVERSE, RATIO2)
REPORTER_FORMS = ("10-K", "10-Q", "10-K/A", "10-Q/A")
BUCKETS = ("all", "recent_reporters", "other_issuers")
METRICS = ("cover", "fallback", "authorized", "computable")
BARS = {"cover": D(".9"), "computable": D(".8")}
LARGE_MOVE = D(".2")
SHAPES = (
    "duration_tag_facts", "multi_period_tag_issuers", "multi_value_tag_issuers",
    "disjoint_period_issuers", "second_ratio_pairs", "first_one_second_other_pairs",
    "reverse_tag_facts", "reverse_tag_issuers", "forward_fraction_facts",
    "forward_fraction_intervals", "forward_fraction_in_band",
    "forward_tag_on_fall_intervals", "inverted_intervals", "inverted_remainder_intervals",
    "inverted_rows", "remainder_rows", "flat_after_tagged_move_pairs",
    "withheld_reverse_candidates", "implausible_series_facts", "latest_implausible_issuers",
    "unresolved_large_moves")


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
    ciks = sorted({r[0] for r in rows if r[0] and (symbols is None or r[1] in symbols)})
    lower = recent_cutoff(as_of)
    reporters = {r[0] for r in rows if r[2] in REPORTER_FORMS
                 and r[3] and lower.isoformat() <= r[3] <= as_of.isoformat()}
    counts = {key: {name: 0 for name in ("ciks", *METRICS, "failed")} for key in BUCKETS}
    cover_ciks, details = [], []
    for cik in ciks:
        keys = ("all", "recent_reporters" if cik in reporters else "other_issuers")
        for key in keys:
            counts[key]["ciks"] += 1
        try:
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
            if any(f.concept == COVER for f in facts):
                cover_ciks.append(cik)
            values = dict(cover=int(cover),
                          fallback=int(source == BALANCE and bool(current)),
                          authorized=int(any(f.concept == AUTH and f.filed_date <= as_of
                                            for f in facts)),
                          computable=int(bool(current) and current[-1]["ratio_12m"] is not None))
            for key in keys:
                for metric, value in values.items():
                    counts[key][metric] += value
            details.append({"cik": cik, "facts": facts, "probe_facts": extra,
                           "observations": derived})
        except (ValueError, OSError) as exc:
            for key in keys:
                counts[key]["failed"] += 1
            details.append({"cik": cik, "error_type": type(exc).__name__})
    buckets = {}
    for key, count in counts.items():
        share = count["ciks"]
        buckets[key] = {**count, **{m + "_fraction": count[m] / share if share else None
                                    for m in METRICS}}
    return dict(buckets, cover_ciks=sorted(cover_ciks), details=details,
                shapes=shape_counts(details), as_of=as_of.isoformat(),
                recent_since=lower.isoformat(),
                symbols=sorted(symbols) if symbols is not None else None)


def tag_facts(facts, concept, known):
    """Known tag facts in the event normalizer's order and with its value filter."""
    return sorted((f for f in facts if f.concept == concept and f.filed_date <= known
                   and f.value > 0 and f.value != 1),
                  key=lambda f: (f.period_start or f.period_end, f.period_end,
                                 f.filed_date, f.accession))


def split_periods(facts, concept, known):
    """Connected closed-day overlap components of one tag's periods, as `events` groups them."""
    components: list[list[date]] = []
    for f in tag_facts(facts, concept, known):
        low = f.period_start or f.period_end
        if components and low <= components[-1][1]:
            components[-1][1] = max(components[-1][1], f.period_end)
        else:
            components.append([low, f.period_end])
    return components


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


def issuer_shapes(facts, probe, series_tag):
    """Shapes of one issuer's fetched tag facts and of its series tag."""
    tags = [f for f in dict.fromkeys(facts + probe) if f.concept in SPLIT_TAGS]
    forward = [f for f in tags if f.concept == FORWARD]
    reverse = [f for f in tags if f.concept == REVERSE]
    both = [v for v in ratio_pairs(tags).values() if FORWARD in v and RATIO2 in v]
    series = [f for f in facts if f.concept == series_tag]
    latest = max(series, key=lambda f: (f.filed_date, f.period_end, f.accession), default=None)
    return {
        "duration_tag_facts": sum(f.period_start is not None for f in forward + reverse),
        "multi_period_tag_issuers": len({(f.period_start, f.period_end) for f in forward}) > 1,
        "multi_value_tag_issuers": len({f.value for f in forward}) > 1,
        "disjoint_period_issuers": len(split_periods(facts, FORWARD, date.max)) > 1,
        "second_ratio_pairs": len(both),
        "first_one_second_other_pairs": sum(
            v[FORWARD] == {D(1)} and v[RATIO2] != {D(1)} for v in both),
        "reverse_tag_facts": len(reverse),
        "reverse_tag_issuers": bool(reverse),
        "forward_fraction_facts": sum(f.value < 1 for f in forward),
        "implausible_series_facts": sum(f.value <= 1 for f in series),
        "latest_implausible_issuers": latest is not None and latest.value <= 1,
    }


def row_shapes(facts, output, row, links, known):
    """Shapes of one known observation: its row flags and its own previous interval."""
    start = date.fromisoformat(row["period_end"])
    inverted = [o for _, o in chain_outcomes(facts, row, links, known)
                if "split_tag_inverted" in o.flags]
    baseline = row["baseline_shares_prev"]
    counts = {
        "inverted_rows": bool(inverted),
        "remainder_rows": bool(inverted) and max(o.ratio for o in inverted) >= D(".25"),
        "unresolved_large_moves": baseline is not None and row["ratio_prev"] is None
        and abs(row["shares_outstanding"] / baseline - 1) > LARGE_MOVE,
    }
    earlier = links[(row["accession"], row["period_end"])]
    if earlier is None:
        return counts
    c = row["shares_outstanding"] / earlier["shares_outstanding"]
    o = outcome(facts, earlier, row, known)
    inverted_interval = "split_tag_inverted" in o.flags
    in_band = o.ratio is not None and within(o.ratio + 1, D(1), 1)
    fraction = any(f.concept == FORWARD and f.value < 1
                   and date.fromisoformat(earlier["period_end"]) < f.period_end <= start
                   for f in facts)
    driven = tagged_multiplier(facts, earlier, row, known)
    before = links[(earlier["accession"], earlier["period_end"])]
    m = tagged_multiplier(facts, before, earlier, known) if before is not None else None
    moved = earlier["shares_outstanding"] / before["shares_outstanding"] if before else None
    counts.update(
        forward_fraction_intervals=o.source == "xbrl_tag" and fraction,
        forward_fraction_in_band=o.source == "xbrl_tag" and fraction and in_band,
        forward_tag_on_fall_intervals=driven is not None and c < 1,
        inverted_intervals=inverted_interval,
        inverted_remainder_intervals=inverted_interval and o.ratio is not None
        and o.ratio >= D(".25"),
        flat_after_tagged_move_pairs=in_band and m is not None and (
            within(moved, m, 1) or within(moved, D(1) / m, 1)),
    )
    return counts


def shape_counts(details) -> dict[str, int]:
    """A7 assumption shapes: per issuer on the fetched tag facts, per observation on its own
    previous interval as known on its filing date."""
    counts = {name: 0 for name in SHAPES}
    withheld: set[tuple] = set()
    for detail in details:
        if "error_type" in detail:
            continue
        facts, output, cik = detail["facts"], detail["observations"], detail["cik"]
        series_tag = COVER if any(f.concept == COVER for f in facts) else BALANCE
        for name, value in issuer_shapes(facts, detail["probe_facts"], series_tag).items():
            counts[name] += value
        for row in output:
            if row["shares_outstanding"] is None:
                continue
            known = date.fromisoformat(row["filed_date"])
            links = chain_for(output, row)
            withheld |= {(cik, *key) for key in
                         withheld_reverse_intervals(facts, output, row, links, known)}
            for name, value in row_shapes(facts, output, row, links, known).items():
                counts[name] += value
    counts["withheld_reverse_candidates"] = len(withheld)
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


def run(args: argparse.Namespace, command: list[str]) -> dict:
    """Measure one read-only source snapshot and assemble the report."""
    responder = build_responder(args.recordings, args.capture)
    symbols = read_symbols(args.symbols_file)
    report: dict = {"as_of": args.as_of, "code_commit": code_commit(), "command": command,
                    "source": {"path": str(Path(args.db).resolve()),
                               "sha256": file_sha256(Path(args.db))}}
    conn = sqlite3.connect(f"file:{Path(args.db).resolve()}?mode=ro", uri=True)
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
    known = [d for d in details if "error_type" not in d and d["observations"]]
    report.update(
        measured, bars=evaluate_bars(measured),
        issuers=[{"cik": d["cik"], "source_tag": d["observations"][0]["source_tag"],
                  "observations": len(d["observations"]), "latest": d["observations"][-1]}
                 for d in known],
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
