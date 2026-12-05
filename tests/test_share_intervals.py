from datetime import date, timedelta
from decimal import Decimal as D
import json
from pathlib import Path

import pytest

from eqi.share_events import Events
from eqi.share_events import events
from eqi.share_facts import FORWARD, REVERSE, decode
from eqi.share_intervals import Outcome
from eqi.share_intervals import interval
from share_cases import fact

@pytest.mark.parametrize("c,m,reverse,ratio,flags", [
    ("3.06", "3", False, ".02", {"split_residual"}),       # 3.06/3-1
    (".15", ".1", True, ".5", {"split_residual"}),        # .15/.1-1
    (".5", ".1", True, "4", {"split_residual", "split_tag_unmatched"}),
    (".1", "10", False, "0", {"split_tag_inverted"}),      # .1*10-1
    (".3", "10", False, "2", {"split_tag_inverted", "split_residual", "split_tag_unmatched"}),
    (".09", "10", False, None, {"split_tag_withheld"}),
    (str(D(1)/D("4.495")), "4.5", False, str(D("4.5")/D("4.495")-1),
        {"split_tag_inverted"}),
    (str(D("1.3")/D("4.5")), "4.5", False, ".3",
        {"split_tag_inverted", "split_residual", "split_tag_unmatched"}),
    (".989", "4.5", False, "3.4505",
        {"split_tag_inverted", "split_residual", "split_tag_unmatched"}),
    (".99", "4.5", False, None, {"split_tag_withheld"}),
    ("1", "4.5", False, None, {"split_tag_withheld"}),
    (".97", "1.2", False, str(D(".97")/D("1.2")-1), {"split_residual"}),
    ("15", "3", False, "4", {"split_residual", "split_tag_unmatched"}),
    ("2.4", "3", False, "-.2", {"split_residual"}),       # residual=.8 inclusive
    (".025", ".1", True, None, {"split_tag_withheld"}),     # residual=.25 withheld
    ("12", "3", False, "3", {"split_residual", "split_tag_unmatched"}),
    ("4", "10", False, "3", {"split_tag_withheld", "large_increase"}),
    ("1.1", "10", False, None, {"split_tag_withheld"}),
    ("3", "2", True, ".5", {"split_residual"}),          # forward 4 with reverse 2, count tripled
    (".6", "2", True, None, {"split_tag_withheld"}),      # a net-forward set the count did not follow
    ("1", "2", True, None, {"split_tag_withheld"}),       # a flat count: the tag never divides a window
    ("1", ".5", True, "1", {"split_residual"}),           # later-period reverse tag on a flat count
])
def test_criterion_two(c, m, reverse, ratio, flags):
    out = interval(D(c), Events(D(m), reverse, False, True), None)
    assert out.ratio == (None if ratio is None else D(ratio))
    assert set(out.flags) == flags

@pytest.mark.parametrize("c,auth,ratio,flags", [
    (".5", ".5", "0", set()),
    ("2", ".5", "1", {"split_authorized_mismatch", "large_increase"}),
    ("1.1", ".5", None, {"split_authorized_mismatch"}),
    ("2", None, "1", {"large_increase", "possible_split_unconfirmed"}),
    (".8", None, None, {"unexplained_decrease"}),
    (".95", None, "-.05", {"decrease_unexplained"}),
    ("1.25", None, ".25", {"large_increase"}),
    ("1.249999", None, ".249999", set()),
])
def test_no_tag_outcomes(c, auth, ratio, flags):
    out = interval(D(c), Events(D(1), False, False, False), D(auth) if auth else None)
    assert out.ratio == (D(ratio) if ratio is not None else None)
    assert set(out.flags) == flags

ROOT = Path(__file__).parent / "fixtures" / "share_structure"
WINDOW = (date(2023, 7, 1), date(2023, 7, 31))
FOREVER = (date(2000, 1, 1), date(2100, 1, 1))
KNOWN = date(2023, 8, 31)
EPS = D("1e-20")
UNTAGGED = Events(D(1), False, False, False)
ONE_SPLIT = Events(D(4), False, False, True)


def tag(value, end, filed, accession, start=None, reverse=False):
    """One synthetic FORWARD tag fact, or a REVERSE one when `reverse` is set."""
    return fact(REVERSE if reverse else FORWARD, value, end, filed, accession, start=start)


def tagged(multiplier, reverse=False):
    return Events(D(multiplier), reverse, False, True)


def outcome(ratio, multiplier, source, flags, reverse=False):
    """Expected outcome carrying its complete flag set in the module's sorted order."""
    return Outcome(None if ratio is None else D(ratio), D(multiplier), source,
                   tuple(sorted(flags)), reverse)


def apple_reports():
    payload = json.loads((ROOT / "apple-split-reported-four-times.json").read_text(),
                         parse_float=D)
    return decode("0000320193", FORWARD, payload)


def test_apple_s_four_reports_at_one_date_are_one_split_of_four():
    reports = apple_reports()
    assert len(reports) == 4 and len({f.period_end for f in reports}) == 1
    assert events(reports, *FOREVER, KNOWN) == ONE_SPLIT
    assert events(reports, *FOREVER, KNOWN).multiplier != D(256)


@pytest.mark.parametrize(("cik", "fixture", "first_filed", "multiplier"), [
    ("0000320193", "apple-split-reported-four-times.json", date(2020, 10, 30), "4"),
    ("0000749647", "imunon-2013-inverted-late-tag.json", date(2014, 3, 13), "4.5")],
    ids=["apple", "imunon-late-tag"])
def test_a_recorded_tag_is_invisible_until_its_first_filing(cik, fixture, first_filed, multiplier):
    facts = decode(cik, FORWARD, json.loads((ROOT / fixture).read_text(), parse_float=D))
    before = first_filed - timedelta(days=1)
    assert events(facts, *FOREVER, before) == UNTAGGED
    assert events(facts, *FOREVER, first_filed) == Events(D(multiplier), False, False, True)


def test_equal_periods_touching_on_one_day_are_one_split_at_the_earliest_end():
    first = tag("4", "2023-07-10", "2023-07-11", "synthetic-1", "2023-07-01")
    later = tag("4", "2023-07-20", "2023-07-21", "synthetic-2", "2023-07-10")
    assert events([later, first], *WINDOW, KNOWN) == ONE_SPLIT
    assert events([later, first], date(2023, 7, 1), date(2023, 7, 10), KNOWN) == ONE_SPLIT
    assert events([later, first], date(2023, 7, 10), date(2023, 7, 31), KNOWN) == UNTAGGED


def test_unequal_periods_touching_on_one_day_are_a_conflict():
    first = tag("4", "2023-07-10", "2023-07-11", "synthetic-1", "2023-07-01")
    later = tag("7", "2023-07-20", "2023-07-21", "synthetic-2", "2023-07-10")
    assert events([first, later], *WINDOW, KNOWN) == Events(D(1), False, True, True)


def test_adjacent_days_without_a_shared_day_are_two_splits():
    first = tag("4", "2023-07-10", "2023-07-11", "synthetic-1", "2023-07-01")
    later = tag("4", "2023-07-20", "2023-07-21", "synthetic-2", "2023-07-11")
    assert events([first, later], *WINDOW, KNOWN) == Events(D(16), False, False, True)
    assert events([first, later], date(2023, 7, 10), date(2023, 7, 20), KNOWN) == ONE_SPLIT


def test_an_instant_overlaps_a_duration_only_on_the_duration_s_last_day():
    duration = tag("4", "2023-07-10", "2023-07-11", "synthetic-1", "2023-07-01")
    last_day = tag("4", "2023-07-10", "2023-07-12", "synthetic-2")
    next_day = tag("4", "2023-07-11", "2023-07-12", "synthetic-3")
    assert events([last_day, duration], *WINDOW, KNOWN) == ONE_SPLIT
    assert events([next_day, duration], *WINDOW, KNOWN) == Events(D(16), False, False, True)


@pytest.mark.parametrize("value", ["1", "0", "-1"])
def test_one_zero_and_minus_one_are_dropped_before_conflict_detection(value):
    first = tag("4", "2023-07-10", "2023-07-11", "synthetic-1", "2023-07-01")
    dropped = tag(value, "2023-07-20", "2023-07-12", "synthetic-2", "2023-07-10")
    last = tag("4", "2023-07-30", "2023-07-21", "synthetic-3", "2023-07-20")
    assert events([first, dropped, last], *WINDOW, KNOWN) == Events(D(16), False, False, True)
    assert events([dropped, tag("1", "2023-07-30", "2023-07-21", "synthetic-3")],
                  *WINDOW, KNOWN) == UNTAGGED


def test_a_fact_filed_after_known_on_cannot_change_the_earlier_evaluation():
    first = tag("4", "2023-07-10", "2023-07-11", "synthetic-1", "2023-07-01")
    differing = tag("7", "2023-07-10", "2023-08-01", "synthetic-2", "2023-07-01")
    earlier_end = tag("4", "2023-07-05", "2023-08-02", "synthetic-3", "2023-07-01")
    later = [first, differing, earlier_end]
    assert events(later, *WINDOW, date(2023, 7, 31)) == events([first], *WINDOW, KNOWN)
    assert events(later, *WINDOW, date(2023, 8, 1)) == Events(D(1), False, True, True)
    assert events(later, date(2023, 7, 1), date(2023, 7, 5), date(2023, 8, 2)) == Events(
        D(1), False, True, True)


def test_forward_and_reverse_tags_in_one_window_net_to_a_reverse_candidate():
    forward = tag("4", "2023-07-10", "2023-07-11", "synthetic-1", "2023-07-01")
    reverse = tag("2", "2023-07-20", "2023-07-21", "synthetic-2", "2023-07-01", reverse=True)
    mixed = events([forward, reverse], *WINDOW, KNOWN)
    assert mixed == Events(D(2), True, False, True)
    assert interval(D(3), mixed, None) == outcome(".5", 2, "xbrl_tag", {"split_residual"}, True)
    assert [interval(D(c), mixed, None) for c in (".6", "1")] == [
        outcome(None, 1, None, {"split_tag_withheld"}, True)] * 2
    fraction = tag(".5", "2023-07-10", "2023-07-11", "synthetic-3", "2023-07-01")
    assert events([fraction], *WINDOW, KNOWN) == Events(D(".5"), True, False, True)


def test_a_conflict_withholds_the_split_and_keeps_the_raw_increase():
    first = tag("4", "2023-07-10", "2023-07-11", "synthetic-1", "2023-07-01")
    differing = tag("7", "2023-07-10", "2023-07-12", "synthetic-2", "2023-07-01")
    conflicting = events([first, differing], *WINDOW, KNOWN)
    assert conflicting == Events(D(1), False, True, True)
    assert interval(D("1.5"), conflicting, None) == outcome(
        ".5", 1, None, {"split_conflict", "split_tag_withheld", "large_increase"})


DENOMINATORS = (2, 3, 4, 5, 6, 7, 8, 10, 12, 15, 20, 25, 30, 40, 50, 60, 75, 80, 100,
                150, 200, 250, 300, 400, 500, 1000)
COUNT_INCLUSIVE = (("minus-1pct", D(".99")), ("plus-1pct", D("1.01")))
COUNT_OUTSIDE = (("below-1pct", D(".99"), -EPS), ("above-1pct", D("1.01"), EPS))
AUTHORIZED_INCLUSIVE = (("minus-5pct", D(".95")), ("plus-5pct", D("1.05")))
AUTHORIZED_OUTSIDE = (("below-5pct", D(".95"), -EPS), ("above-5pct", D("1.05"), EPS))
NEIGHBOUR_WITHIN_FIVE_PERCENT = {(75, "below-5pct"), (80, "above-5pct")}


def cases(edges):
    """Keyword arguments that parametrize every (denominator, edge) pair with readable ids."""
    pairs = [(n, edge) for n in DENOMINATORS for edge in edges]
    return {"argvalues": pairs, "ids": [f"1-over-{n}-{edge[0]}" for n, edge in pairs]}


@pytest.mark.parametrize("n", DENOMINATORS, ids=[f"1-over-{n}" for n in DENOMINATORS])
def test_every_conventional_reciprocal_is_the_literal_one_over_n(n):
    reciprocal = D(1) / D(n)
    assert interval(reciprocal, UNTAGGED, reciprocal) == outcome(
        "0", reciprocal, "authorized_ratio", set())


@pytest.mark.parametrize(("n", "edge"), **cases(COUNT_INCLUSIVE))
def test_count_edges_of_one_percent_are_inclusive(n, edge):
    reciprocal = D(1) / D(n)
    count = reciprocal * edge[1]
    assert interval(count, UNTAGGED, count) == outcome(
        count / reciprocal - 1, reciprocal, "authorized_ratio", set())


@pytest.mark.parametrize(("n", "edge"), **cases(COUNT_OUTSIDE))
def test_a_count_just_outside_one_percent_matches_no_reciprocal(n, edge):
    count = D(1) / D(n) * edge[1] + edge[2]
    assert interval(count, UNTAGGED, count) == outcome(
        None, 1, None, {"split_authorized_mismatch"})


@pytest.mark.parametrize(("n", "edge"), **cases(AUTHORIZED_INCLUSIVE))
def test_authorized_edges_of_five_percent_are_inclusive(n, edge):
    count = D(1) / D(n)
    assert interval(count, UNTAGGED, count * edge[1]) == outcome(
        "0", count, "authorized_ratio", set())


@pytest.mark.parametrize(("n", "edge"), **cases(AUTHORIZED_OUTSIDE))
def test_an_authorized_ratio_just_outside_five_percent_confirms_no_split(n, edge):
    count = D(1) / D(n)
    flags = ({"split_authorized_mismatch"} if (n, edge[0]) in NEIGHBOUR_WITHIN_FIVE_PERCENT
             else {"unexplained_decrease"})
    assert interval(count, UNTAGGED, count * edge[1] + edge[2]) == outcome(None, 1, None, flags)


@pytest.mark.parametrize("multiple", ["1.5", "2", "2.5", "3", "4", "5", "6", "7", "8", "10", "20",
                                      "50", "100"])
def test_a_conventional_multiple_without_a_tag_is_a_possible_unconfirmed_split(multiple):
    assert interval(D(multiple), UNTAGGED, None) == outcome(
        D(multiple) - 1, 1, None, {"large_increase", "possible_split_unconfirmed"})


FOUR, ONE, TENTH_REVERSE = tagged("4"), tagged("1"), tagged(".1", True)
INVERTED = {"split_residual", "split_tag_inverted", "split_tag_unmatched"}
BOUNDARIES = [
    ("c*m exactly .99", ".2475", FOUR,
     outcome("-.01", ".25", "xbrl_tag", {"split_tag_inverted"})),
    ("c*m just below .99", ".24749999", FOUR, outcome(None, 1, None, {"split_tag_withheld"})),
    ("c*m exactly 1.01", ".2525", FOUR,
     outcome(".01", ".25", "xbrl_tag", {"split_tag_inverted"})),
    ("c*m just above 1.01", ".25250001", FOUR,
     outcome(".01000004", ".25", "xbrl_tag", INVERTED)),
    ("c exactly .99", ".99", FOUR, outcome(None, 1, None, {"split_tag_withheld"})),
    ("c just below .99", ".9899", FOUR, outcome("2.9596", ".25", "xbrl_tag", INVERTED)),
    ("c just above .99", ".9901", FOUR, outcome(None, 1, None, {"split_tag_withheld"})),
    ("residual exactly .8", "3.2", FOUR, outcome("-.2", 4, "xbrl_tag", {"split_residual"})),
    ("residual just below .8", "3.1992", FOUR,
     outcome("2.1992", 1, None, {"split_tag_withheld", "large_increase"})),
    ("residual just above .8", "3.2008", FOUR,
     outcome("-.1998", 4, "xbrl_tag", {"split_residual"})),
    ("residual exactly .25", ".025", TENTH_REVERSE,
     outcome(None, 1, None, {"split_tag_withheld"}, True)),
    ("residual just below .25", ".0249", TENTH_REVERSE,
     outcome(None, 1, None, {"split_tag_withheld"}, True)),
    ("residual just above .25", ".0251", TENTH_REVERSE,
     outcome(None, 1, None, {"split_tag_withheld"}, True)),
    ("residual exactly 4", "16", FOUR,
     outcome("3", 4, "xbrl_tag", {"split_residual", "split_tag_unmatched"})),
    ("residual just below 4", "15.9996", FOUR,
     outcome("2.9999", 4, "xbrl_tag", {"split_residual"})),
    ("residual just above 4", "16.0004", FOUR,
     outcome("3.0001", 4, "xbrl_tag", {"split_residual", "split_tag_unmatched"})),
    ("usable residual exactly .99", ".99", ONE, outcome("-.01", 1, "xbrl_tag", set())),
    ("usable residual just below .99", ".9899", ONE,
     outcome("-.0101", 1, "xbrl_tag", {"split_residual"})),
    ("usable residual exactly 1.01", "1.01", ONE, outcome(".01", 1, "xbrl_tag", set())),
    ("usable residual just above 1.01", "1.0101", ONE,
     outcome(".0101", 1, "xbrl_tag", {"split_residual"})),
    ("withheld count exactly 1.25", "1.25", FOUR,
     outcome(".25", 1, None, {"split_tag_withheld", "large_increase"})),
    ("withheld count just below 1.25", "1.2499", FOUR,
     outcome(None, 1, None, {"split_tag_withheld"})),
    ("untagged count just above .8", ".8001", UNTAGGED,
     outcome("-.1999", 1, None, {"decrease_unexplained"})),
    ("untagged count exactly 1", "1", UNTAGGED, outcome("0", 1, None, set())),
    ("untagged count just below 1", ".9999", UNTAGGED,
     outcome("-.0001", 1, None, {"decrease_unexplained"})),
    ("untagged count at 2 minus 1pct", "1.98", UNTAGGED,
     outcome(".98", 1, None, {"large_increase", "possible_split_unconfirmed"})),
    ("untagged count at 2 plus 1pct", "2.02", UNTAGGED,
     outcome("1.02", 1, None, {"large_increase", "possible_split_unconfirmed"})),
    ("untagged count just below 2 minus 1pct", "1.97999999", UNTAGGED,
     outcome(".97999999", 1, None, {"large_increase"})),
    ("untagged count just above 2 plus 1pct", "2.02000001", UNTAGGED,
     outcome("1.02000001", 1, None, {"large_increase"})),
]


@pytest.mark.parametrize(("_case", "c", "tags", "expected"), BOUNDARIES,
                         ids=[case[0] for case in BOUNDARIES])
def test_each_boundary_is_inclusive_and_its_neighbors_differ(_case, c, tags, expected):
    out = interval(D(c), tags, None)
    assert out == expected
    assert set(out.flags) == set(expected.flags)
