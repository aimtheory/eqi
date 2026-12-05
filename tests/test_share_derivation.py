import ast
import inspect
import itertools
import json
from pathlib import Path
import subprocess
import sys

import eqi.share_derivation
import eqi.share_freshness

from eqi.share_derivation import OBS_FIELDS, chain_for, chain_outcomes, previous
from eqi.share_events import Events, events
from eqi.share_facts import REVERSE, UNLIMITED, decode, fact_key


from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
import pytest
from share_cases import fact, pair
from eqi.share_facts import COVER, BALANCE, AUTH, FLOAT, FORWARD
from eqi.share_derivation import derive
from eqi.share_freshness import is_stale

def test_correlated_reverse_is_carried_across_the_chain():
    rows = [fact(value=100_000_000),
        fact(value=200_000_000, end='2023-07-01', filed='2023-07-02', accession='b'),
        fact(value=100_000_000, end='2024-01-01', filed='2024-01-02', accession='c'),
        fact(AUTH, 400_000_000),
        fact(AUTH, 400_000_000, '2023-07-01', '2023-07-02', 'b'),
        fact(AUTH, 200_000_000, '2024-01-01', '2024-01-02', 'c')]
    last = derive(rows, COVER, {})[-1]
    assert last['split_factor_12m'] == D('.5')
    assert last['ratio_12m'] == D(1)  # (100M/100M)/.5 - 1 = 100%, not zero
    assert last['ratio_prev'] == 0   # (100M/200M)/.5 - 1 = 0
    assert 'large_increase' not in last['quality_flags_prev']
    assert 'large_increase' in last['quality_flags_12m']

def test_every_input_truncates_at_own_filing_date():
    rows = pair('4.08', '4')
    rows += [fact(FORWARD, 5, '2023-07-01', '2024-02-01', 'late-conflict'),
             fact(AUTH, 1_000_000, '2024-01-01', '2024-02-02', 'late-auth'),
             fact(value=700, end='2024-01-01', filed='2024-03-01', accession='restated')]
    full = derive(rows, COVER, {})
    for d in sorted({f.filed_date for f in rows}):
        truncated = derive([f for f in rows if f.filed_date <= d], COVER, {})
        assert truncated == [o for o in full if date.fromisoformat(o['filed_date']) <= d]

@pytest.mark.parametrize('value', [0, 1, -1])
def test_implausible_is_null_and_never_a_baseline(value):
    rows = [fact(value=value), fact(value=100, end='2024-01-01',
                                  filed='2024-01-02', accession='b')]
    first, last = derive(rows, COVER, {})
    assert first['shares_outstanding'] is None
    assert 'implausible_shares' in first['quality_flags']
    assert last['baseline_shares_prev'] is None

def test_zero_beside_a_large_other_tag_does_not_divide_by_zero():
    # The factor needs two positive values; a zero count is left to the plausibility test.
    rows = [fact(value=0), fact(BALANCE, 1000)]
    first, = derive(rows, COVER, {})
    assert first['shares_outstanding'] is None
    assert 'implausible_shares' in first['quality_flags']

def test_plausibility_runs_after_the_scale_check():
    # Previous 1,000, then cover 1 beside balance 1,000: the scale check keeps 1,000, so it is known.
    rows = [fact(value=1000), fact(value=1, end='2024-01-01', filed='2024-01-02', accession='b'),
            fact(BALANCE, 1000, '2024-01-01', '2024-01-02', 'b')]
    last = derive(rows, COVER, {})[-1]
    assert last['shares_outstanding'] == 1000
    assert 'suspect_scale' in last['quality_flags']
    assert 'implausible_shares' not in last['quality_flags']


ROOT = Path(__file__).parent / "fixtures" / "share_structure"
LEVEL = {"authorized_missing", "ticker_unresolved"}
WITH_AUTH = {"ticker_unresolved"}


def recorded(cik, concept, fixture):
    """Decode a recorded fixture without rounding its values."""
    return decode(cik, concept, json.loads((ROOT / fixture).read_text(), parse_float=D))


def blocks(row, ratio_prev, factor_prev, source_prev, flags_prev, ratio_12m, factor_12m,
           source_12m, flags_12m):
    """Assert both block ratios, factors, sources and complete flag lists of one row."""
    assert (row["ratio_prev"], row["split_factor_prev"], row["split_source_prev"],
            row["quality_flags_prev"]) == (ratio_prev, factor_prev, source_prev, flags_prev)
    assert (row["ratio_12m"], row["split_factor_12m"], row["split_source_12m"],
            row["quality_flags_12m"]) == (ratio_12m, factor_12m, source_12m, flags_12m)


def test_late_apple_shape():
    rows = [fact(), fact(COVER, 408, "2024-01-01", "2024-01-03", "b"),
            fact(FORWARD, 4, "2023-07-01", "2024-02-01", "late-tag"),
            fact(COVER, 408, "2024-02-01", "2024-02-02", "c")]
    first, middle, last = derive(rows, COVER, {})
    assert middle["quality_flags"] == last["quality_flags"] == sorted(LEVEL)
    blocks(middle, D("3.08"), D(1), None, ["large_increase"],
           D("3.08"), D(1), None, ["large_increase"])
    assert (middle["baseline_accession_12m"], middle["baseline_shares_12m"]) == (
        first["accession"], 100)
    blocks(last, D(0), D(1), None, [], D(".02"), D(4), "xbrl_tag", ["split_residual"])
    assert (last["baseline_accession_12m"], last["baseline_shares_12m"],
            last["baseline_accession_prev"]) == (first["accession"], 100, middle["accession"])
    earlier = derive([f for f in rows if f.filed_date <= date(2024, 1, 3)], COVER, {})[1]
    assert middle == earlier


def test_real_imunon_late_inversion():
    cover = recorded("0000749647", COVER, "imunon-2013-cover.json")
    tag = recorded("0000749647", FORWARD, "imunon-2013-inverted-late-tag.json")
    q2, q3, annual = derive(cover + tag, COVER, {})
    assert q3["quality_flags"] == annual["quality_flags"] == sorted(LEVEL)
    blocks(q3, None, D(1), None, ["doubt_interval_carried", "unexplained_decrease"],
           None, None, None, ["no_baseline_in_window"])
    own = D(17215475) / D(13604975) - 1
    blocks(annual, own, D(1), None, ["large_increase", "short_window"],
           None, None, None, ["no_baseline_in_window"])
    assert (annual["baseline_accession_prev"], annual["ratio_window"]) == (q3["accession"], "prev")
    before = derive([f for f in cover + tag if f.filed_date <= date(2013, 11, 12)], COVER, {})
    assert q3 == before[1]
    intervals = dict(chain_outcomes(cover + tag, annual, chain_for([q2, q3], annual),
                                    date(2014, 3, 13)))
    repaired = intervals[(q3["accession"], q3["period_end"])]
    inverted = D(1) / D("4.5")
    assert (repaired.multiplier, repaired.source, repaired.flags) == (
        inverted, "xbrl_tag", ("split_tag_inverted",))
    base = fact(COVER, 61160961, "2013-02-01", "2013-02-02", "synthetic-base")
    enclosed = derive([base, *cover, *tag], COVER, {})[-1]
    assert (enclosed["baseline_accession_12m"], enclosed["baseline_shares_12m"]) == (
        "synthetic-base", 61160961)
    assert enclosed["ratio_12m"] == D(17215475) / D(61160961) / inverted - 1
    assert enclosed["ratio_12m"] != repaired.ratio
    assert (enclosed["split_factor_12m"], enclosed["split_source_12m"],
            enclosed["quality_flags_12m"]) == (inverted, "xbrl_tag",
                                              ["large_increase", "split_tag_inverted"])


def test_real_apple_rereport():
    cover = recorded("0000320193", COVER, "apple-2020-cover.json")
    tags = recorded("0000320193", FORWARD, "apple-split-reported-four-times.json")
    july, october = derive(cover + tags, COVER, {})
    assert october["quality_flags"] == sorted(LEVEL)
    residual = D(17001802000) / D(4275634000) / 4 - 1
    blocks(october, residual, D(4), "xbrl_tag", ["short_window"],
           None, None, None, ["no_baseline_in_window"])
    assert (october["baseline_accession_prev"], october["baseline_shares_prev"],
            october["ratio_window"], october["ratio_effective"]) == (
        july["accession"], 4275634000, "prev", residual)
    later = chain_outcomes(cover + tags, october, chain_for([july], october), date(2021, 7, 28))
    ((key, only),) = later
    assert key == (october["accession"], october["period_end"])
    assert (only.multiplier, only.flags) == (D(4), ())
    assert events(tags, date(2020, 7, 17), date(2020, 10, 16), date(2021, 7, 28)) == Events(
        D(4), False, False, True)


def test_authorized_mismatch_same_vs_next_interval():
    doubled = [fact(), fact(COVER, 200, "2024-01-01", "2024-01-02", "b"),
               fact(AUTH, 1000, "2023-01-01", "2023-01-02", "synthetic-a"),
               fact(AUTH, 500, "2024-01-01", "2024-01-02", "b")]
    first, last = derive(doubled, COVER, {})
    assert first["quality_flags"] == last["quality_flags"] == sorted(WITH_AUTH)
    blocks(last, D(1), D(1), None, ["large_increase", "split_authorized_mismatch"],
           D(1), D(1), None, ["large_increase", "split_authorized_mismatch"])
    reversed_then_up = [fact(), fact(COVER, 50, "2023-07-01", "2023-07-02", "b"),
                        fact(COVER, 200, "2024-01-01", "2024-01-02", "c"),
                        fact(AUTH, 1000, "2023-01-01", "2023-01-02", "synthetic-a"),
                        fact(AUTH, 500, "2023-07-01", "2023-07-02", "b")]
    first, halved, tripled = derive(reversed_then_up, COVER, {})
    assert first["quality_flags"] == halved["quality_flags"] == tripled["quality_flags"] == sorted(
        WITH_AUTH)
    blocks(halved, D(0), D(".5"), "authorized_ratio", ["short_window"],
           None, None, None, ["no_baseline_in_window"])
    blocks(tripled, D(3), D(1), None,
           ["large_increase", "possible_split_unconfirmed"],
           D(3), D(".5"), "authorized_ratio", ["large_increase", "possible_split_unconfirmed"])
    assert (tripled["baseline_accession_12m"], tripled["baseline_shares_12m"]) == (
        first["accession"], 100)


def test_doubt_chain():
    rows = [fact(), fact(COVER, 10, "2023-07-01", "2023-07-02", "b"),
            fact(COVER, 11, "2024-01-01", "2024-01-02", "c")]
    first, halved, last = derive(rows, COVER, {})
    assert halved["quality_flags"] == last["quality_flags"] == sorted(LEVEL)
    blocks(halved, None, D(1), None, ["doubt_interval_carried", "unexplained_decrease"],
           None, None, None, ["no_baseline_in_window"])
    blocks(last, D(".1"), D(1), None, ["short_window"],
           None, D(1), None, ["doubt_interval_carried", "unexplained_decrease"])
    assert (last["baseline_accession_prev"], last["baseline_accession_12m"],
            last["baseline_shares_12m"], last["ratio_window"]) == (
        "b", first["accession"], 100, "prev")


def test_withheld_rise_flags_reach_window():
    ceiling = [fact(), fact(COVER, 400, "2024-01-01", "2024-01-03", "b"),
               fact(FORWARD, 10, "2023-07-01", "2024-01-02", "synthetic-split")]
    last = derive(ceiling, COVER, {})[-1]
    assert last["quality_flags"] == sorted(LEVEL)
    blocks(last, D(3), D(1), None, ["large_increase", "split_tag_withheld"],
           D(3), D(1), None, ["large_increase", "split_tag_withheld"])
    conflicting = [fact(), fact(COVER, 150, "2024-01-01", "2024-01-03", "b"),
                   fact(FORWARD, 4, "2023-07-01", "2024-01-02", "split-1"),
                   fact(FORWARD, 7, "2023-07-01", "2024-01-02", "split-2")]
    floor = derive(conflicting, COVER, {})[-1]
    assert floor["quality_flags"] == sorted(LEVEL)
    blocks(floor, D(".5"), D(1), None,
           ["large_increase", "split_conflict", "split_tag_withheld"],
           D(".5"), D(1), None, ["large_increase", "split_conflict", "split_tag_withheld"])


def test_block_large_flag_is_its_own():
    rise = fact(COVER, 150, "2023-07-01", "2023-07-02", "b")
    small_total, null_window, own_flags_only = (
        derive([fact(), rise, fact(COVER, 122, "2024-01-01", "2024-01-02", "c")], COVER, {}),
        derive([fact(), rise, fact(COVER, 100, "2024-01-01", "2024-01-02", "c")], COVER, {}),
        derive([fact(), rise, fact(COVER, 150, "2024-01-01", "2024-01-02", "c")], COVER, {}))
    assert all(o["quality_flags"] == sorted(LEVEL) for rows in (small_total, null_window)
               for o in rows)
    blocks(small_total[1], D(".5"), D(1), None,
           ["large_increase", "possible_split_unconfirmed", "short_window"],
           None, None, None, ["no_baseline_in_window"])
    blocks(small_total[2], D(122) / D(150) - 1, D(1), None, ["decrease_unexplained"],
           D(".22"), D(1), None, ["decrease_unexplained", "possible_split_unconfirmed"])
    blocks(null_window[2], None, D(1), None, ["doubt_interval_carried", "unexplained_decrease"],
           None, D(1), None,
           ["doubt_interval_carried", "large_increase", "possible_split_unconfirmed",
            "unexplained_decrease"])
    blocks(own_flags_only[2], D(0), D(1), None, [],
           D(".5"), D(1), None, ["large_increase", "possible_split_unconfirmed"])


def test_order_and_previous():
    rows = [fact(COVER, 160, "2024-01-01", "2024-01-02", "c"),
            fact(COVER, 150, "2023-07-01", "2023-07-02", "b"),
            fact(COVER, 130, "2023-01-01", "2023-03-01", "a-restated"), fact()]
    first, restated, middle, last = derive(rows, COVER, {})
    assert [o["accession"] for o in (first, restated, middle, last)] == [
        "synthetic-a", "a-restated", "b", "c"]
    assert restated["quality_flags"] == sorted(LEVEL)
    assert restated["quality_flags_prev"] == ["no_previous_observation"]
    blocks(middle, D(150) / D(130) - 1, D(1), None, ["short_window"],
           None, None, None, ["no_baseline_in_window"])
    assert middle["baseline_accession_prev"] == "a-restated"
    blocks(last, D(160) / D(150) - 1, D(1), None, [],
           D(160) / D(130) - 1, D(1), None, [])
    assert (last["baseline_accession_prev"], last["baseline_accession_12m"],
            last["baseline_shares_12m"]) == ("b", "a-restated", 130)
    tied = [fact(COVER, 100, "2023-01-01", "2023-01-02", "zzz"),
            fact(COVER, 120, "2023-01-01", "2023-01-02", "aaa"),
            fact(COVER, 140, "2023-07-01", "2023-07-02", "y")]
    lowest, other, later = derive(tied, COVER, {})
    assert (lowest["accession"], other["accession"]) == ("aaa", "zzz")
    assert other["quality_flags_prev"] == ["no_previous_observation"]
    assert (later["baseline_accession_prev"], later["ratio_prev"]) == (
        "aaa", D(140) / D(120) - 1)
    balance = [fact(BALANCE, 1000, "2023-01-01", "2024-01-02", "synthetic-a"),
               fact(BALANCE, 1200, "2024-01-01", "2024-01-02", "synthetic-a")]
    comparative, current = derive(balance, BALANCE, {})
    assert [o["period_end"] for o in (comparative, current)] == ["2023-01-01", "2024-01-01"]
    assert (current["source_tag"], current["quality_flags"]) == (
        BALANCE, sorted(LEVEL | {"balance_sheet_source"}))
    blocks(current, D(".2"), D(1), None, [], D(".2"), D(1), None, [])
    assert (current["baseline_accession_prev"], current["baseline_period_end_prev"]) == (
        "synthetic-a", "2023-01-01")


@pytest.mark.parametrize(("days", "present"),
                         [(344, False), (345, True), (455, True), (456, False)])
def test_annual_baseline_edges(days, present):
    end = date(2023, 1, 1) + timedelta(days=days)
    base, later = derive([fact(), fact(COVER, 200, end.isoformat(),
                                       (end + timedelta(days=1)).isoformat(), "b")],
                         COVER, {})
    assert later["quality_flags"] == sorted(LEVEL)
    rise = ["large_increase", "possible_split_unconfirmed"]
    blocks(later, D(1), D(1), None, rise + ([] if present else ["short_window"]),
           D(1) if present else None, D(1) if present else None, None,
           rise if present else ["no_baseline_in_window"])
    assert later["baseline_accession_12m"] == (base["accession"] if present else None)


def test_annual_baseline_edges_prefers_the_greatest_eligible_period():
    rows = [fact(COVER, 100, "2023-03-15", "2023-03-16", "greater-period"),
            fact(COVER, 100, "2023-02-01", "2023-06-01", "late-filing"),
            fact(COVER, 120, "2024-03-01", "2024-03-02", "now")]
    last = derive(rows, COVER, {})[-1]
    assert last["quality_flags"] == sorted(LEVEL)
    blocks(last, D(".2"), D(1), None, [], D(".2"), D(1), None, [])
    assert last["baseline_accession_12m"] == "greater-period"


SCALE_EDGES = [(990000, True), (1010000, True), (989999, False), (1010001, False),
               (990000000, True), (1010000000, True), (989999999, False),
               (1010000001, False)]


@pytest.mark.parametrize(("shares", "scaled"), SCALE_EDGES)
def test_scale_references_edges(shares, scaled):
    first = derive([fact(COVER, shares), fact(BALANCE, 1000)], COVER, {})[0]
    assert (first["shares_outstanding"], first["quality_flags"]) == (
        shares, sorted(LEVEL | ({"suspect_scale"} if scaled else set())))


def test_scale_references():
    # From the row: 100,000 beside 100 against a previous 100 keeps 100; with a 3-for-1
    # tag the references are 300 and 33.33; no match or two matches are unresolved; a
    # first cover of 1 beside 1,000 is unknown. Completed from the code: the kept value
    # beside a reverse 3 tag (33.4) and the level flag lists.
    tag3 = fact(FORWARD, 3, "2023-07-01", "2024-01-02", "synthetic-split")
    reverse3 = fact(REVERSE, 3, "2023-07-01", "2024-01-02", "synthetic-split")

    def last(shares, balance, *tags):
        return derive([fact(), fact(COVER, shares, "2024-01-01", "2024-01-02", "b"),
                       fact(BALANCE, balance, "2024-01-01", "2024-01-02", "b"), *tags],
                      COVER, {})[-1]

    scaled, unresolved = sorted(LEVEL | {"suspect_scale"}), sorted(
        LEVEL | {"suspect_scale_unresolved"})
    assert (last(100000, 100)["shares_outstanding"], last(100000, 100)["quality_flags"]) == (
        100, scaled)
    assert (last(100000, 100, tag3)["shares_outstanding"],
            last(100000, 100, tag3)["quality_flags"]) == (None, unresolved)
    assert (last(300000, 300, tag3)["shares_outstanding"],
            last(33400, "33.4", reverse3)["shares_outstanding"]) == (300, D("33.4"))
    assert last(300000, 300, tag3)["quality_flags"] == scaled
    assert last(33400, "33.4", reverse3)["quality_flags"] == scaled
    two_matches = last(100000, "0.1", fact(FORWARD, 1000, "2023-07-01", "2024-01-02", "x"))
    assert (two_matches["shares_outstanding"], two_matches["quality_flags"]) == (
        None, unresolved)
    unknown = derive([fact(COVER, 1), fact(BALANCE, 1000)], COVER, {})[0]
    assert (unknown["shares_outstanding"], unknown["quality_flags"]) == (
        None, sorted(LEVEL | {"implausible_shares"}))


def test_scale_greatest_other_period():
    counterpart = [fact(), fact(COVER, 100000, "2024-01-01", "2024-01-02", "synthetic-b"),
                   fact(BALANCE, 50, "2023-07-01", "2024-01-02", "synthetic-b"),
                   fact(BALANCE, 100, "2024-01-01", "2024-01-02", "synthetic-b")]
    last = derive(counterpart, COVER, {})[-1]
    assert (last["shares_outstanding"], last["quality_flags"]) == (
        100, sorted(LEVEL | {"suspect_scale"}))
    future = [fact(), fact(COVER, 100000, "2023-10-01", "2023-10-02", "synthetic-b"),
              fact(BALANCE, 100, "2024-01-01", "2024-01-02", "synthetic-b")]
    earlier = derive(future, COVER, {})[1]
    assert (earlier["shares_outstanding"], earlier["quality_flags"]) == (100000, sorted(LEVEL))


def test_suspect_baseline():
    rows = [fact(COVER, 100000), fact(BALANCE, 100),
            fact(COVER, 110000, "2024-01-01", "2024-01-02", "b")]
    first, last = derive(rows, COVER, {})
    assert first["quality_flags"] == sorted(LEVEL | {"suspect_scale"})
    assert last["quality_flags"] == sorted(LEVEL)
    blocks(last, None, D(1), None, ["baseline_suspect"],
           None, D(1), None, ["baseline_suspect"])
    assert (last["baseline_accession_12m"], last["baseline_shares_12m"], last["ratio_window"]) == (
        first["accession"], 100000, None)


def test_authorized_and_float():
    rows = [fact(), fact(AUTH, 500, "2023-12-31", "2024-01-02", "auth-old"),
            fact(AUTH, 700, "2023-09-30", "2024-02-02", "auth-new"),
            fact(COVER, 101, "2024-01-01", "2024-02-03", "b"),
            fact(AUTH, 300, "2023-12-31", "2024-03-02", "auth-b"),
            fact(AUTH, 400, "2023-12-31", "2024-03-02", "auth-c"),
            fact(AUTH, 200, "2024-01-31", "2024-03-02", "auth-a"),
            fact(COVER, 150, "2024-02-01", "2024-03-03", "c")]
    missing, over, greatest_period = derive(rows, COVER, {})
    assert (missing["quality_flags"], missing["headroom_shares"]) == (sorted(LEVEL), None)
    assert missing["authorized_shares"] is None
    assert (over["quality_flags"], over["authorized_shares"], over["authorized_as_of"],
            over["headroom_shares"]) == (sorted(WITH_AUTH), 700, "2023-09-30", 599)
    assert (greatest_period["authorized_shares"], greatest_period["authorized_as_of"],
            greatest_period["headroom_shares"]) == (200, "2024-01-31", 50)
    greatest_accession = derive(rows[4:6] + rows[7:], COVER, {})[0]
    assert (greatest_accession["authorized_shares"], greatest_accession["authorized_as_of"]) == (
        400, "2023-12-31")
    def single(value, *extra):
        return derive([fact(COVER, value, "2023-01-01", "2023-01-02", "b"), *extra],
                      COVER, {})[-1]

    exceeds = single(101, fact(AUTH, 100, "2023-01-01", "2023-01-02", "b"))
    assert (exceeds["headroom_shares"], exceeds["quality_flags"]) == (
        -1, sorted(WITH_AUTH | {"exceeds_authorized"}))
    unlimited = single(100, fact(UNLIMITED, 1, "2023-01-01", "2023-01-02", "b"))
    assert (unlimited["headroom_shares"], unlimited["authorized_shares"]) == (None, None)
    assert unlimited["quality_flags"] == sorted(WITH_AUTH | {"authorized_unlimited"})
    by_authorization = single(100, fact(AUTH, 100000, "2023-01-01", "2023-01-02", "b"))
    assert (by_authorization["headroom_shares"], by_authorization["quality_flags"]) == (
        None, sorted(WITH_AUTH | {"suspect_scale"}))
    floated = [fact(), fact(FLOAT, 1500000000, "2023-12-31", "2024-01-02", "f"),
               fact(COVER, 120, "2024-01-01", "2024-01-03", "b")]
    with_float = derive(floated, COVER, {})[-1]
    without = derive(floated[:1] + floated[2:], COVER, {})[-1]
    assert (with_float["public_float_value"], with_float["public_float_as_of"]) == (
        1500000000, "2023-12-31")
    assert {k: v for k, v in with_float.items() if not k.startswith("public_float")} == {
        k: v for k, v in without.items() if not k.startswith("public_float")}
    assert (with_float["ratio_prev"], with_float["ratio_12m"]) == (D(".2"), D(".2"))


def test_fixed_series_and_ticker():
    rows = [fact(), fact(BALANCE, 900, "2023-01-01", "2023-01-02", "synthetic-a"),
            fact(COVER, 150, "2023-07-01", "2023-07-02", "b")]
    tickers = {"synthetic-a": "AAAA", "b": "BBBB"}
    first, second = derive(rows, COVER, tickers)
    assert (first["source_tag"], second["source_tag"]) == (COVER, COVER)
    assert (first["shares_outstanding"], second["shares_outstanding"]) == (100, 150)
    assert (first["ticker"], first["quality_flags"]) == ("AAAA", ["authorized_missing"])
    assert (second["ticker"], second["quality_flags"]) == ("BBBB", ["authorized_missing"])
    (balance,) = derive(rows, BALANCE, tickers)
    assert (balance["source_tag"], balance["shares_outstanding"], balance["ticker"],
            balance["quality_flags"]) == (
        BALANCE, 900, "AAAA", ["authorized_missing", "balance_sheet_source"])
    unresolved = derive([fact(COVER, 160, "2024-01-01", "2024-01-02", "c")], COVER,
                        tickers)[-1]
    assert (unresolved["ticker"], unresolved["quality_flags"]) == (
        None, ["authorized_missing", "ticker_unresolved"])


def test_conflicts():
    comparative = fact(COVER, 150, "2023-01-01", "2024-01-02", "annual")
    rows = [fact(), comparative, fact(COVER, 180, "2024-01-01", "2024-01-02", "annual")]
    plain = derive(rows, COVER, {})
    first, conflicted, current = derive(rows, COVER, {}, frozenset({fact_key(comparative)}))
    assert (plain[1]["shares_outstanding"], plain[1]["baseline_accession_prev"]) == (
        150, None)
    blocks(plain[2], D(".2"), D(1), None, [], D(".2"), D(1), None, [])
    assert plain[2]["baseline_accession_prev"] == "annual"
    assert (conflicted["shares_outstanding"], conflicted["quality_flags"]) == (
        None, sorted(LEVEL | {"ambiguous_duplicate"}))
    assert conflicted["quality_flags_prev"] == ["no_previous_observation"]
    assert (current["shares_outstanding"], current["quality_flags"]) == (180, sorted(LEVEL))
    blocks(current, D(".8"), D(1), None, ["large_increase"], D(".8"), D(1), None,
           ["large_increase"])
    assert (current["baseline_accession_prev"], current["baseline_accession_12m"],
            current["baseline_shares_12m"]) == ("synthetic-a", "synthetic-a", 100)


def test_implausible_links_over():
    rows = [fact(), fact(COVER, 1, "2023-07-01", "2023-07-02", "b"),
            fact(COVER, 110, "2024-01-01", "2024-01-02", "c")]
    first, unknown, last = derive(rows, COVER, {})
    blocks(first, None, None, None, ["no_previous_observation"],
           None, None, None, ["no_baseline_in_window"])
    assert (unknown["shares_outstanding"], unknown["quality_flags"]) == (
        None, sorted(LEVEL | {"implausible_shares"}))
    blocks(unknown, None, None, None, ["observation_unknown"],
           None, None, None, ["no_baseline_in_window"])
    assert (unknown["baseline_accession_prev"], unknown["baseline_shares_prev"]) == (
        first["accession"], 100)
    assert last["quality_flags"] == sorted(LEVEL)
    blocks(last, D(".10"), D(1), None, [], D(".10"), D(1), None, [])
    assert (last["baseline_accession_prev"], last["baseline_accession_12m"],
            last["baseline_shares_prev"], last["baseline_shares_12m"]) == (
        first["accession"], first["accession"], 100, 100)


def test_colliding_facts():
    instant = fact(COVER, 120, "2024-01-01", "2024-01-02", "same")
    duration = replace(fact(COVER, 130, "2024-01-01", "2024-01-02", "same",
                            start="2023-07-01"), unit="USD")
    raw = [instant, duration]
    (only,) = derive(raw, COVER, {})
    assert (only["shares_outstanding"], only["quality_flags"], only["accession"]) == (
        None, sorted(LEVEL | {"ambiguous_duplicate"}), "same")
    assert raw == [instant, duration]
    (known,) = derive([instant, replace(duration, value=D(120))], COVER, {})
    assert (known["shares_outstanding"], known["quality_flags"]) == (120, sorted(LEVEL))


def test_block_source_mixed():
    rows = [fact(), fact(AUTH, 1000, "2023-01-01", "2023-01-02", "synthetic-a"),
            fact(COVER, 200, "2023-07-01", "2023-07-02", "b"),
            fact(FORWARD, 2, "2023-07-01", "2023-07-02", "split"),
            fact(AUTH, 4000, "2023-07-01", "2023-07-02", "b"),
            fact(COVER, 100, "2024-01-01", "2024-01-02", "c"),
            fact(AUTH, 2000, "2024-01-01", "2024-01-02", "c")]
    first, tagged, mixed = derive(rows, COVER, {})
    assert [o["quality_flags"] for o in (first, tagged, mixed)] == [sorted(WITH_AUTH)] * 3
    assert (first["headroom_shares"], tagged["headroom_shares"], mixed["headroom_shares"]) == (
        900, 3800, 1900)
    blocks(tagged, D(0), D(2), "xbrl_tag", ["short_window"],
           None, None, None, ["no_baseline_in_window"])
    blocks(mixed, D(0), D(".5"), "authorized_ratio", [], D(0), D(1), "mixed", [])
    assert mixed["baseline_accession_12m"] == first["accession"]


def test_restatement_rebuilds_chain():
    rows = [fact(COVER, 100, "2022-06-01", "2022-07-02", "a"),
            fact(COVER, 200, "2022-10-01", "2022-10-02", "x"),
            fact(COVER, 400, "2022-06-01", "2022-11-02", "r"),
            fact(COVER, 300, "2023-07-01", "2023-07-02", "f")]
    a, x, r, f = derive(rows, COVER, {})
    assert all(o["quality_flags"] == sorted(LEVEL) for o in (a, x, r, f))
    blocks(x, D(1), D(1), None,
           ["large_increase", "possible_split_unconfirmed", "short_window"],
           None, None, None, ["no_baseline_in_window"])
    assert (x["baseline_accession_prev"], x["baseline_shares_prev"]) == ("a", 100)
    blocks(r, None, None, None, ["no_previous_observation"],
           None, None, None, ["no_baseline_in_window"])
    blocks(f, D(".5"), D(1), None,
           ["large_increase", "possible_split_unconfirmed", "short_window"],
           None, D(1), None,
           ["doubt_interval_carried", "large_increase", "possible_split_unconfirmed",
            "unexplained_decrease"])
    assert (f["baseline_accession_12m"], f["baseline_shares_12m"],
            f["baseline_accession_prev"]) == ("r", 400, "x")
    assert chain_for([a, x, r], f) == {("f", "2023-07-01"): x, ("x", "2022-10-01"): r,
                                      ("r", "2022-06-01"): None}


def test_other_tag_tie():
    cover = fact(COVER, 1)
    tied = [fact(BALANCE, 1000, "2023-01-01", "2023-01-02", "synthetic-a"),
            fact(BALANCE, 5000, "2023-01-01", "2023-01-02", "synthetic-a")]
    for ordered in (tied, tied[::-1]):
        (row,) = derive([cover, *ordered], COVER, {})
        assert (row["shares_outstanding"], row["quality_flags"]) == (
            None, sorted(LEVEL | {"ambiguous_duplicate"}))
    untied = [cover, tied[0], fact(BALANCE, 5000, "2023-01-01", "2023-01-02", "other")]
    (row,) = derive(untied, COVER, {})
    assert (row["shares_outstanding"], row["quality_flags"]) == (
        None, sorted(LEVEL | {"implausible_shares"}))


def test_request_time_stale():
    quarterly = [fact(COVER, 100, "2023-01-01", "2023-01-02", "q1"),
                 fact(COVER, 101, "2023-04-01", "2023-04-02", "q2"),
                 fact(COVER, 102, "2023-07-01", "2023-07-02", "q3")]
    assert not is_stale(quarterly, date(2023, 7, 2) + timedelta(days=200))
    assert is_stale(quarterly, date(2023, 7, 2) + timedelta(days=201))
    annual = [fact(COVER, 100, "2022-01-01", "2022-01-02", "y1"),
              fact(COVER, 105, "2023-01-01", "2023-01-02", "y2"),
              fact(COVER, 1, "2023-12-31", "2024-01-02", "implausible")]
    assert not is_stale(annual, date(2024, 1, 2) + timedelta(days=455))
    assert is_stale(annual, date(2024, 1, 2) + timedelta(days=456))
    three_hundred = [fact(COVER, 100, "2023-01-01", "2023-01-02", "h1"),
                     fact(COVER, 100, "2023-10-28", "2023-10-29", "h2")]
    two_ninety_nine = [three_hundred[0],
                       fact(COVER, 100, "2023-10-27", "2023-10-29", "h2")]
    session = date(2023, 10, 29) + timedelta(days=300)
    assert not is_stale(three_hundred, session) and is_stale(two_ninety_nine, session)
    future = [annual[1], fact(COVER, 110, "2023-12-31", "2023-12-30", "later")]
    assert is_stale(future, date(2023, 1, 2) + timedelta(days=300))
    assert not is_stale(future, date(2024, 1, 15))
    assert is_stale([], date(2024, 1, 15)) and is_stale(annual, date(2022, 1, 2))
    assert not [field for field in OBS_FIELDS if "stale" in field]
    assert not any("stale" in key for key in derive(annual, COVER, {})[-1])


FIXTURE = [fact(), fact(BALANCE, 900, "2023-01-01", "2023-01-02", "synthetic-a"),
           fact(COVER, 260, "2023-07-01", "2023-07-02", "b"),
           fact(FORWARD, 2, "2023-07-01", "2023-07-02", "split"),
           fact(COVER, 130, "2023-01-01", "2023-03-01", "restated"),
           fact(COVER, 320, "2024-01-01", "2024-01-02", "c"),
           fact(AUTH, 100000, "2023-01-01", "2023-01-02", "synthetic-a")]
TICKERS = {"synthetic-a": "AAAA"}


def test_permutations_of_the_fixed_fixture_give_identical_rows():
    expected = derive(FIXTURE, COVER, TICKERS)
    assert len(expected) == 4 and any(o["ratio_12m"] is not None for o in expected)
    for order in itertools.permutations(FIXTURE):
        assert derive(list(order), COVER, TICKERS) == expected
    assert list(inspect.signature(derive).parameters) == [
        "facts", "source_tag", "tickers", "conflicts"]
    assert not [field for field in OBS_FIELDS if field.endswith("_at")]


def test_derivation_modules_import_no_store_and_no_clock():
    expected = ["eqi", "eqi.share_derivation", "eqi.share_events", "eqi.share_facts",
                "eqi.share_freshness", "eqi.share_intervals"]
    code = ("import sys, eqi.share_derivation, eqi.share_freshness; print(' '.join(sorted("
            "m for m in sys.modules if m in ('eqi', 'sqlite3', 'datetime') "
            "or m.startswith(('sqlite3.', 'eqi.')))))")
    loaded = subprocess.run([sys.executable, "-c", code], check=True, capture_output=True,
                            text=True).stdout.split()
    assert [m for m in loaded if m.startswith("eqi")] == expected
    assert "sqlite3" not in loaded and "eqi.cache" not in loaded
    assert loaded == sorted(expected + ["datetime"])
    roots = set()
    for module in (eqi.share_derivation, eqi.share_freshness):
        tree = ast.parse(inspect.getsource(module))
        roots |= {alias.name.split(".")[0] for node in ast.walk(tree)
                  if isinstance(node, ast.Import) for alias in node.names}
        roots |= {node.module.split(".")[0] for node in ast.walk(tree)
                  if isinstance(node, ast.ImportFrom) and node.module}
    assert roots == {"datetime", "decimal", "eqi"}


GOLDEN = ROOT / "observation-golden.json"


def test_observation_golden_fixture():
    rows = [fact(), fact(COVER, 306, "2024-01-01", "2024-01-03", "b"),
            fact(FORWARD, 3, "2023-07-01", "2024-01-02", "synthetic-split")]
    first, last = derive(rows, COVER, {})
    assert tuple(last) == OBS_FIELDS
    assert (last["shares_outstanding"], last["ratio_12m"], last["ratio_prev"],
            last["split_factor_12m"], last["split_factor_prev"]) == (
        306, D(".02"), D(".02"), D(3), D(3))
    assert (last["headroom_shares"], last["ticker"], last["quality_flags"]) == (
        None, None, ["authorized_missing", "ticker_unresolved"])
    assert (last["quality_flags_12m"], last["quality_flags_prev"], last["split_source_12m"],
            last["ratio_window"]) == (["split_residual"], ["split_residual"], "xbrl_tag", "12m")
    assert (last["baseline_accession_12m"], last["baseline_shares_12m"],
            last["baseline_accession_prev"]) == (first["accession"], 100, first["accession"])
    assert (last["public_float_value"], last["public_float_as_of"], last["authorized_shares"],
            last["ratio_effective"]) == (None, None, None, D(".02"))
    assert not any("float" in flag for flag in last["quality_flags"])
    golden = json.loads(GOLDEN.read_text())
    assert golden == {key: str(value) if isinstance(value, D) else value
                     for key, value in last.items()}


def test_previous_never_returns_the_row_itself():
    known = date(2023, 7, 2)
    (first,) = derive([fact()], COVER, {})
    (later,) = derive([fact(COVER, 150, "2023-07-01", "2023-07-02", "b")], COVER, {})
    assert previous([first], date.fromisoformat(first["period_end"]), known) is None
    assert previous([first, later], date.fromisoformat(later["period_end"]), known) == first


def test_a_value_first_filed_later_on_the_same_key_leaves_the_earlier_row_known():
    base = fact()
    second = fact(COVER, 200, "2024-01-01", "2024-01-02", "x")
    later = replace(second, value=D(400), filed_date=date(2024, 2, 1))
    rows = [later, second, base]
    full = derive(rows, COVER, {})
    first, known = full
    assert (first["shares_outstanding"], known["filed_date"],
            known["shares_outstanding"]) == (100, "2024-01-02", 200)
    assert "ambiguous_duplicate" not in known["quality_flags"]
    assert known["ratio_12m"] == D(1)
    for filed in sorted({f.filed_date for f in rows}):
        assert derive([f for f in rows if f.filed_date <= filed], COVER, {}) == [
            o for o in full if date.fromisoformat(o["filed_date"]) <= filed]


def test_a_same_key_value_conflict_within_one_filing_date_stays_null_ambiguous():
    first = fact(COVER, 120, "2024-01-01", "2024-01-02", "same")
    second = replace(first, value=D(130))
    (only,) = derive([second, first], COVER, {})
    assert (only["shares_outstanding"], only["quality_flags"]) == (
        None, sorted(LEVEL | {"ambiguous_duplicate"}))
