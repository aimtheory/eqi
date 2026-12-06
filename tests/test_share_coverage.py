import hashlib
import json
import os
from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import subprocess
import sys

import httpx
import pytest

import eqi.share_coverage
import eqi.share_recordings
from eqi.config import DEFAULT_USER_AGENT
from eqi.share_coverage import SHAPES, evaluate_bars, main, measure, parse_args, read_symbols
from eqi.share_facts import CONCEPTS, FLOAT, Fact, decode
from eqi.share_recordings import (
    Captor, CoverageFetchError, Replayer, Recordings, build_responder, concept_url,
    recording_fetcher, sha256)


import sqlite3
from datetime import date
from share_cases import fact, pair
from eqi.share_facts import COVER, BALANCE, AUTH, FORWARD, REVERSE, RATIO2
from eqi.share_coverage import measure

def test_tracking_set_denominator_includes_delisted_and_fetches_both_directions():
    conn = sqlite3.connect(':memory:')
    conn.execute('CREATE TABLE filing_events(cik,ticker,form_type,filed_date)')
    conn.executemany('INSERT INTO filing_events VALUES(?,?,?,?)', [
        ('0000000001','ONE','10-K','2024-01-03'),
        ('0000000002',None,'10-Q','2024-01-03')])
    conn.execute('PRAGMA query_only=1')
    calls = []
    def fetch(cik, concept):
        calls.append((cik,concept))
        return tuple(f for f in pair('2') if f.concept == concept) if cik.endswith('1') else ()
    report = measure(conn, fetch, date(2024,2,1))
    assert report['all']['ciks'] == 2
    assert report['recent_reporters']['ciks'] == 2
    assert report['recent_reporters']['cover_fraction'] == .5
    assert ('0000000001', RATIO2) in calls  # rise >20%, not only falls
    assert ('0000000002', FORWARD) not in calls
    assert report['cover_ciks'] == ['0000000001']
    conn.close()


ONE, TWO, THREE, FOUR = "0000000001", "0000000002", "0000000003", "0000000004"
AS_OF = date(2024, 2, 1)
BASE_CALLS = [(ONE, tag) for tag in (COVER, BALANCE, AUTH)]
LATER = {"2023-01-01": "2023-01-02", "2023-06-01": "2023-06-02",
        "2023-07-01": "2023-07-02", "2024-01-01": "2024-01-02"}


def connect(rows):
    """An in-memory tracking table with the columns measure reads, opened query-only."""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE filing_events(cik,ticker,form_type,filed_date)")
    conn.executemany("INSERT INTO filing_events VALUES(?,?,?,?)", rows)
    conn.execute("PRAGMA query_only=1")
    return conn


def reporters(*ciks, form="10-K"):
    return [(cik, None, form, "2024-01-03") for cik in ciks]


def recorded(by_cik):
    """A fetch boundary answering from {cik: facts}; it records every call."""
    calls = []

    def fetch(cik, concept):
        calls.append((cik, concept))
        return tuple(f for f in by_cik.get(cik, ()) if f.concept == concept)
    return fetch, calls


def share(concept, value, end="2024-01-01", filed=None, accession="b"):
    return fact(concept, value, end, filed or LATER[end], accession)


def shapes_of(facts, cik=ONE):
    """The A7 counters measure reports for one reporter holding exactly these facts."""
    fetch, _ = recorded({cik: facts})
    conn = connect(reporters(cik))
    return measure(conn, fetch, AS_OF)["shapes"]


@pytest.mark.parametrize("later", [120, 80], ids=["twenty-percent-up", "twenty-percent-down"])
def test_exactly_twenty_percent_makes_no_extra_calls(later):
    fetch, calls = recorded({ONE: [fact(), share(COVER, later)]})
    measure(connect(reporters(ONE)), fetch, AS_OF)
    assert sorted(calls) == sorted(BASE_CALLS)


@pytest.mark.parametrize("later", [121, 79], ids=["just-beyond-up", "just-beyond-down"])
def test_just_beyond_twenty_percent_fetches_forward_reverse_and_ratio2(later):
    fetch, calls = recorded({ONE: [fact(), share(COVER, later)]})
    measure(connect(reporters(ONE)), fetch, AS_OF)
    assert sorted(calls) == sorted(BASE_CALLS + [(ONE, tag) for tag in (FORWARD, REVERSE, RATIO2)])
    assert len(calls) == 6


@pytest.mark.parametrize("facts", [
    [fact(), share(COVER, 110, "2023-07-01"), share(COVER, 130, "2024-01-01", accession="c")],
    [fact(), fact(COVER, 130, "2023-01-01", "2023-06-01", "restated"),
     share(COVER, 128, "2023-07-01")]], ids=["nonconsecutive", "same-period-restatement"])
def test_a_nonconsecutive_or_same_period_change_is_not_a_phantom_interval(facts):
    fetch, calls = recorded({ONE: facts})
    report = measure(connect(reporters(ONE)), fetch, AS_OF)
    assert sorted(calls) == sorted(BASE_CALLS)
    assert report["shapes"]["unresolved_large_moves"] == 0


def test_failed_ciks_stay_in_both_denominators_and_are_counted_separately():
    def fetch(cik, concept):
        if cik in (TWO, FOUR):
            raise CoverageFetchError(concept_url(cik, concept), 503, "unexpected status")
        return tuple(f for f in pair("2") if f.concept == concept) if cik == THREE else ()
    conn = connect(reporters(ONE, TWO) + reporters(THREE, FOUR, form="8-K"))
    report = measure(conn, fetch, AS_OF)
    assert (report["all"]["ciks"], report["all"]["failed"], report["all"]["cover"]) == (4, 2, 1)
    assert (report["recent_reporters"]["ciks"], report["recent_reporters"]["failed"],
            report["recent_reporters"]["cover_fraction"]) == (2, 1, 0.0)
    assert (report["other_issuers"]["ciks"], report["other_issuers"]["failed"],
            report["other_issuers"]["cover_fraction"]) == (2, 1, 0.5)
    assert [d["cik"] for d in report["details"]] == [ONE, TWO, THREE, FOUR]
    assert [d["error_type"] for d in report["details"] if "error_type" in d] == [
        "CoverageFetchError"] * 2
    conn.close()


@pytest.mark.parametrize("form", ["10-K/A", "10-Q/A"])
def test_recent_reporters_are_annual_or_quarterly_filings_amended_or_not_dated_up_to_as_of(form):
    fetch, _ = recorded({ONE: pair("2")})
    rows = reporters(ONE, form=form) + [(TWO, None, "8-K", "2024-01-03"),
                                        (THREE, None, "10-K", "2024-02-02")]
    report = measure(connect(rows), fetch, AS_OF)
    assert (report["recent_reporters"]["ciks"], report["other_issuers"]["ciks"]) == (1, 2)
    assert report["recent_reporters"]["computable_fraction"] == 1.0


@pytest.mark.parametrize(("as_of", "since"), [
    (date(2024, 2, 29), date(2023, 2, 28)), (date(2024, 2, 28), date(2023, 2, 28)),
    (date(2023, 3, 1), date(2022, 3, 1))], ids=["leap-day", "day-before-leap-day", "plain"])
def test_recent_cutoff_is_twelve_calendar_months_with_leap_day_clamping(as_of, since):
    before = since - timedelta(days=1)
    rows = [(ONE, None, "10-K", since.isoformat()), (TWO, None, "10-K", before.isoformat())]
    fetch, _ = recorded({ONE: [fact(COVER, 200, "2024-01-01", since.isoformat(), "a")],
                         TWO: [fact(COVER, 200, "2024-01-01", before.isoformat(), "a")]})
    report = measure(connect(rows), fetch, as_of)
    assert report["recent_since"] == since.isoformat()
    assert report["recent_reporters"]["ciks"] == 1
    assert report["all"]["cover"] == 1 and report["cover_ciks"] == [ONE, TWO]


def test_symbols_subset_intersects_stored_ticker_rows_only():
    fetch, calls = recorded({ONE: pair("2"), TWO: pair("2")})
    conn = connect([(ONE, "ONE", "10-K", "2024-01-03"), (TWO, None, "10-Q", "2024-01-03")])
    only = measure(conn, fetch, AS_OF, {"ONE"})
    assert (only["all"]["ciks"], only["cover_ciks"], only["symbols"]) == (1, [ONE], ["ONE"])
    nothing = measure(conn, fetch, AS_OF, {"MISSING", "universe"})
    assert (nothing["all"]["ciks"], nothing["all"]["cover_fraction"], nothing["cover_ciks"]) == (
        0, None, [])
    assert {cik for cik, _ in calls} == {ONE}
    conn.close()


def test_zero_denominator_gives_a_null_fraction_not_zero():
    fetch, _ = recorded({ONE: pair("2")})
    report = measure(connect(reporters(ONE)), fetch, AS_OF)
    other = report["other_issuers"]
    assert other["ciks"] == 0
    assert [other[m + "_fraction"] for m in ("cover", "fallback", "authorized", "computable")] == [
        None] * 4
    assert report["recent_reporters"]["cover_fraction"] == 1.0


def test_computable_uses_derive_and_a_doubt_chain_does_not_count():
    doubt = [fact(), share(COVER, 10, "2023-07-01"), share(COVER, 11, "2024-01-01", accession="c")]
    fetch, _ = recorded({ONE: doubt, TWO: pair("2")})
    report = measure(connect(reporters(ONE, TWO)), fetch, AS_OF)
    doubted, clean = report["details"]
    # By hand: 100, 10, 11 gives three rows and none carries a twelve-month ratio. The first
    # has no earlier row, the second none 345 to 455 days before it, and the third sits on an
    # unexplained 90 percent fall. 100, 200 gives two rows and the second is 200 over 100.
    assert (doubted["observations"], doubted["latest"]["shares_outstanding"],
            doubted["latest"]["baseline_shares_12m"],
            doubted["latest"]["ratio_12m"]) == (3, 11, 100, None)
    assert (clean["observations"], clean["latest"]["shares_outstanding"],
            clean["latest"]["ratio_12m"], clean["source_tag"]) == (2, 200, D(1), COVER)
    recent = report["recent_reporters"]
    assert (recent["computable"], recent["computable_fraction"]) == (
        1, 0.5)


def test_authorized_counts_a_fact_filed_on_or_before_as_of():
    late = fact(AUTH, 1000, "2024-01-01", "2024-02-02", "a")
    fetch, _ = recorded({ONE: pair("2") + [fact(AUTH, 1000)],
                         TWO: pair("2") + [fact(AUTH, 1000)], THREE: pair("2") + [late]})
    report = measure(connect(reporters(ONE, TWO, THREE)), fetch, AS_OF)
    assert (report["all"]["authorized"], report["all"]["authorized_fraction"]) == (2, 2 / 3)


def test_a_balance_sheet_only_issuer_is_the_fallback_and_can_be_computable():
    balance = [fact(BALANCE, 100, accession="a"), share(BALANCE, 200, accession="b")]
    fetch, _ = recorded({ONE: balance, TWO: pair("2")})
    report = measure(connect(reporters(ONE, TWO)), fetch, AS_OF)
    assert (report["all"]["fallback"], report["all"]["cover"], report["all"]["computable"]) == (
        1, 1, 2)
    assert (report["details"][0]["source_tag"], report["details"][0]["observations"]) == (
        BALANCE, 2)


def test_only_observations_filed_on_or_before_as_of_decide_computability():
    later = share(COVER, 200, "2024-01-01", "2024-02-02", "b")
    fetch, _ = recorded({ONE: [fact(), later]})
    report = measure(connect(reporters(ONE)), fetch, AS_OF)
    (detail,) = report["details"]
    assert (detail["observations"], detail["latest"]["ratio_12m"]) == (1, None)
    assert (report["recent_reporters"]["computable_fraction"],
            report["recent_reporters"]["fallback"]) == (0.0, 0)


def test_ratio2_is_never_passed_to_derive(monkeypatch):
    seen, real = [], eqi.share_coverage.derive

    def spy(facts, source, tickers, conflicts=frozenset()):
        seen.append([f.concept for f in facts])
        return real(facts, source, tickers, conflicts)
    monkeypatch.setattr(eqi.share_coverage, "derive", spy)
    fetch, calls = recorded({ONE: [*pair("2", tag=4), fact(
        RATIO2, 4, "2023-07-01", "2024-01-02", "synthetic-split")]})
    report = measure(connect(reporters(ONE)), fetch, AS_OF)
    assert calls[-3:] == [(ONE, tag) for tag in (FORWARD, REVERSE, RATIO2)]
    assert len(seen) == 2 and RATIO2 not in [concept for call in seen for concept in call]
    assert report["shapes"]["second_ratio_pairs"] == 1


def test_cover_ciks_lists_every_cik_with_any_cover_fact_sorted():
    fetch, _ = recorded(
        {TWO: [fact(COVER, 500, "2022-06-01", "2022-07-01", "old")], ONE: pair("2")})
    report = measure(connect(reporters(ONE, TWO)), fetch, AS_OF)
    assert report["cover_ciks"] == [ONE, TWO]
    assert report["recent_reporters"]["cover"] == 1
    assert report["all"]["cover_fraction"] == 0.5


def tag(value, end="2023-07-01", filed="2023-07-02", accession="split", start=None, reverse=False):
    return fact(REVERSE if reverse else FORWARD, value, end, filed, accession, start=start)


RISE = [fact(), share(COVER, 400)]
FALL = [fact(), share(COVER, 50)]


@pytest.mark.parametrize(("first", "second", "expected"), [
    ((1, 2), (1, 4, 5), 1), ((1, 2), (1,), 0), ((2, 3), (4, 5), 0),
])
def test_a9_mixed_ratios_count_each_filing_period_once(first, second, expected):
    facts = RISE + [tag(value) for value in first]
    facts += [replace(tag(value), concept=RATIO2) for value in second]
    fetch, _ = recorded({ONE: facts})
    shapes = measure(connect(reporters(ONE)), fetch, AS_OF)["shapes"]
    assert shapes["second_ratio_pairs"] == 1
    assert shapes["first_one_second_other_pairs"] == expected


@pytest.mark.parametrize(("earlier_accession", "later_accession", "expected"), [
    ("a", "z", 1), ("z", "a", 0),
])
def test_a7_same_day_interval_matches_emitted_baseline(earlier_accession, later_accession, expected):
    filed = date(2024, 1, 3)
    earlier = replace(FALL[0], filed_date=filed, accession=earlier_accession)
    later = replace(FALL[1], filed_date=filed, accession=later_accession)
    facts = [later, tag(4), earlier]
    observations = eqi.share_coverage.derive(facts, COVER, {})
    current = next(row for row in observations if row["accession"] == later_accession)
    assert current["baseline_accession_prev"] == (earlier_accession if expected else None)
    shapes, _, _ = eqi.share_coverage.issuer_shapes(ONE, facts, [], observations)
    assert shapes["inverted_intervals"] == expected


FRACTION = [fact(), share(COVER, 50), tag(".5")]
WITH_TAG = FALL + [tag(4)]
RISE_THEN_FLAT = [fact(), share(COVER, 400, "2023-07-01"),
                  share(COVER, 400, "2024-01-01", accession="c")]
FALL_THEN_FLAT = [fact(COVER, 400), share(COVER, 100, "2023-07-01"),
                  share(COVER, 100, "2024-01-01", accession="c")]
SHAPES_CASES = [
    ("duration_tag_facts", RISE + [tag(4, start="2023-06-01")], 1),
    ("multi_period_tag_issuers", RISE + [tag(4), tag(4, "2023-08-01", "2023-08-02")], 1),
    ("multi_value_tag_issuers", RISE + [tag(4), tag(7)], 1),
    ("disjoint_period_issuers", RISE + [tag(4, "2023-02-10", "2023-02-11", start="2023-02-01"),
         tag(4, "2023-02-28", "2023-03-01", start="2023-02-20")], 1),
    ("second_ratio_pairs",
     RISE + [tag(4), fact(RATIO2, 4, "2023-07-01", "2023-07-02", "split")], 1),
    ("first_one_second_other_pairs", RISE + [
        tag(1), fact(RATIO2, 4, "2023-07-01", "2023-07-02", "split")], 1),
    ("first_one_second_other_pairs", RISE + [
        tag(1), fact(RATIO2, 1, "2023-07-01", "2023-07-02", "split")], 0),
    ("reverse_tag_facts", RISE + [tag(2, reverse=True)], 1),
    ("reverse_tag_issuers", RISE + [tag(2, reverse=True)], 1),
    ("forward_fraction_facts", FRACTION, 1),
    ("forward_fraction_intervals", FRACTION, 1),
    ("forward_fraction_in_band", FRACTION, 1),
    ("forward_fraction_in_band", [fact(), share(COVER, 60), tag(".5")], 0),
    ("forward_tag_on_fall_intervals", WITH_TAG, 1),
    ("forward_tag_on_fall_intervals", FALL, 0),
    ("inverted_intervals", WITH_TAG, 1),
    ("inverted_remainder_intervals", WITH_TAG, 1),
    ("inverted_remainder_intervals", [fact(), share(COVER, 28)] + [tag(4)], 0),
    ("inverted_rows", WITH_TAG, 1),
    ("remainder_rows", WITH_TAG, 1),
    ("flat_after_tagged_move_pairs", [fact(), share(COVER, 400, "2023-07-01"),
                                      tag(4, "2023-06-01", "2023-06-02"),
                                      share(COVER, 400, "2024-01-01", accession="c")], 0),
    ("flat_after_tagged_move_pairs", [fact(), share(COVER, 350, "2023-07-01"),
                                      tag(4, "2023-06-01", "2023-06-02"),
                                      share(COVER, 350, "2024-01-01", accession="c")], 0),
    ("withheld_reverse_candidates", [fact(), share(COVER, 30), tag(2, reverse=True)], 1),
    ("implausible_series_facts", [fact(), share(COVER, 1)], 1),
    ("latest_implausible_issuers", [fact(), share(COVER, 1)], 1),
    ("unresolved_large_moves", [fact(), share(COVER, 10, "2023-07-01")], 1),
    ("multi_period_tag_issuers", RISE + [tag(4)], 0),
    ("multi_period_tag_issuers", RISE + [tag(4), tag(2, "2023-08-01", "2023-08-02")], 0),
    ("multi_value_tag_issuers", RISE + [tag(4), tag(4, "2023-08-01", "2023-08-02")], 0),
    ("disjoint_period_issuers", RISE + [tag(4)], 0),
    ("disjoint_period_issuers", RISE + [
        tag(4), tag(1, "2023-10-01", "2023-10-02", start="2023-09-01")], 0),
    ("disjoint_period_issuers", RISE + [tag(4, "2023-06-30", start="2023-02-01"),
                                        tag(4, "2023-12-31", start="2023-06-30")], 0),
    ("second_ratio_pairs",
     RISE + [tag(4), fact(RATIO2, 4, "2023-07-01", "2023-08-02", "later")], 0),
    ("forward_fraction_facts", RISE + [tag(1)], 0),
    ("forward_fraction_intervals", [fact(), share(COVER, 30), tag(".5")], 0),
    ("forward_fraction_in_band", [fact(), share(COVER, "50.75"), tag(".5")], 0),
    ("forward_tag_on_fall_intervals", RISE + [tag(4)], 0),
    ("forward_tag_on_fall_intervals", FALL + [tag(".5", reverse=True)], 0),
    ("forward_tag_on_fall_intervals",
     [fact(), share(COVER, 50), tag(4, "2023-07-01", "2024-06-01")], 0),
    ("remainder_rows", [fact(), share(COVER, 28)] + [tag(4)], 0),
    ("inverted_rows", [fact(), share(COVER, 28)] + [tag(4)], 1),
    ("duration_tag_facts", RISE + [tag(2, start="2023-06-01", reverse=True)], 1),
    ("flat_after_tagged_move_pairs", [fact(), share(COVER, 25, "2023-07-01"), tag(4),
                                      share(COVER, 25, "2024-01-01", accession="c")], 0),
    ("flat_after_tagged_move_pairs", [fact(), share(COVER, 400, "2023-07-01"),
                                      tag(4, "2023-06-01", "2023-06-02"),
                                      share(COVER, 406, "2024-01-01", accession="c")], 0),
    ("flat_after_tagged_move_pairs", RISE_THEN_FLAT + [tag(4, "2023-10-01")], 1),
    ("flat_after_tagged_move_pairs", FALL_THEN_FLAT + [tag(4, "2023-10-01", reverse=True)], 1),
    ("flat_after_tagged_move_pairs", RISE_THEN_FLAT + [
        tag(4, "2023-08-01"), tag(4, "2023-11-01")], 2),
    ("flat_after_tagged_move_pairs", [fact(), share(COVER, 300, "2023-07-01"),
                                      share(COVER, 300, "2024-01-01", accession="c"),
                                      tag(4, "2023-10-01")], 0),
    ("flat_after_tagged_move_pairs", [fact(), share(COVER, 400, "2023-07-01"),
                                      share(COVER, 406, "2024-01-01", accession="c"),
                                      tag(4, "2023-10-01")], 0),
    ("flat_after_tagged_move_pairs", [fact(COVER, 400), share(COVER, 400, "2023-07-01"),
                                      tag(4, "2023-06-01"),
                                      share(COVER, 800, "2024-01-01", accession="c")], 0),
    ("flat_after_tagged_move_pairs", RISE_THEN_FLAT + [tag(4, "2023-10-01", "2024-06-01")], 0),
    ("disjoint_period_issuers", RISE + [tag(4, "2023-02-10", "2023-02-11", start="2023-02-01"),
                                        tag(7, "2023-02-28", "2023-03-01",
                                            start="2023-02-20")], 0),
    ("forward_fraction_intervals", [fact(), share(COVER, 200), tag(".5", reverse=True)], 0),
    ("forward_fraction_intervals", [fact(), share(COVER, 400), tag(4), tag(0, "2023-08-01")], 0),
]


@pytest.mark.parametrize(("shape", "facts", "expected"), SHAPES_CASES,
                         ids=[f"{shape}-{i}" for i, (shape, _, _) in enumerate(SHAPES_CASES)])
def test_each_a7_shape_counter_counts_its_own_shape_only(shape, facts, expected):
    assert shapes_of(facts)[shape] == expected


def test_every_a7_shape_counter_is_reported_and_zero_on_ordinary_facts():
    shapes = shapes_of(pair("2"))
    assert tuple(shapes) == SHAPES
    assert len(shapes) == 21 and set(shapes.values()) == {0}
    assert {shape for shape, _, expected in SHAPES_CASES if expected} == set(shapes)


XML_404 = b"<?xml version='1.0'?><Error><Code>NoSuchKey</Code></Error>"
AGENT, TIMEOUT = "EQI/test (contact: example@example.com)", 7


def decoder_unit(concept):
    """The unit eqi.share_facts.decode reads for a concept."""
    return ("USD" if concept == FLOAT else
            "pure" if concept in (FORWARD, REVERSE, RATIO2) else "shares")


def companyconcept(facts):
    """A companyconcept JSON document holding exactly these facts, each under the unit the
    decoder reads for its concept."""
    taxonomy, name = facts[0].concept.split(":", 1)
    units = {}
    for f in facts:
        units.setdefault(decoder_unit(f.concept), []).append({
            "end": f.period_end.isoformat(),
            "val": int(f.value) if f.value == f.value.to_integral_value() else str(f.value),
            "accn": f.accession, "fy": f.fiscal_year, "fp": f.fiscal_period,
            "form": f.form, "filed": f.filed_date.isoformat(),
            **({"start": f.period_start.isoformat()} if f.period_start else {})})
    return {"cik": int(facts[0].cik), "taxonomy": taxonomy, "tag": name, "units": units}


def ok(facts):
    return httpx.Response(200, content=json.dumps(companyconcept(facts)),
                          headers={"Content-Type": "application/json"})


def transport(responses):
    """A fake HTTP transport answering {url: response or exception}; it records every call."""
    calls = []

    def send(url, headers, timeout):
        calls.append((url, headers, timeout))
        reply = responses[url]
        if isinstance(reply, Exception):
            raise reply
        return reply
    return send, calls


def captor(tmp_path, send):
    return Captor(tmp_path, user_agent=AGENT, timeout=TIMEOUT, transport=send)


URL = concept_url(ONE, COVER)


def test_concept_url_is_the_sec_companyconcept_document():
    assert concept_url(ONE, BALANCE) == ("https://data.sec.gov/api/xbrl/companyconcept/"
                                         "CIK0000000001/us-gaap/CommonStockSharesOutstanding.json")


def test_capture_records_the_raw_body_status_and_hash_before_decoding(tmp_path):
    send, _ = transport({URL: httpx.Response(404, content=XML_404,
                                             headers={"Content-Type": "application/xml"})})
    assert recording_fetcher(ONE, COVER, captor(tmp_path, send).response) == ()
    index = json.loads((tmp_path / "index.json").read_text())
    (entry,) = index.values()
    assert set(entry) == {"status", "body_file", "sha256"}
    assert (entry["status"], entry["sha256"], (tmp_path / entry["body_file"]).read_bytes()) == (
        404, sha256(XML_404), XML_404)


def test_only_an_http_200_is_decoded_and_a_recorded_404_is_absence(tmp_path):
    send, _ = transport({URL: ok([fact()]), concept_url(ONE, BALANCE): httpx.Response(
        404, json={"units": {}}, headers={"Content-Type": "application/json"}),
        concept_url(ONE, AUTH): ok([fact(AUTH, 1000)])})
    respond = captor(tmp_path, send).response
    assert recording_fetcher(ONE, COVER, respond) == (fact(),)
    assert recording_fetcher(ONE, BALANCE, respond) == ()
    assert recording_fetcher(ONE, AUTH, respond) == (fact(AUTH, 1000),)
    assert len(Recordings(tmp_path)) == 3


@pytest.mark.parametrize(("reply", "reason"), [
    (httpx.ConnectError("socket closed"), "transport ConnectError"),
    (httpx.Response(503, text="later"), "unexpected status"),
    (httpx.Response(503, json=companyconcept([fact()])), "unexpected status"),
    (httpx.Response(200, content=b"not json"), "malformed companyconcept body"),
    (httpx.Response(200, json=[1, 2]), "malformed companyconcept body"),
    (httpx.Response(200, json=dict(companyconcept([fact()]), cik=2)),
     "malformed companyconcept body"),
    (httpx.Response(200, content=b"\xff\xfe{", headers={"Content-Type": "application/json"}),
     "malformed companyconcept body")],
    ids=["transport", "http-503", "http-503-json-body", "non-json-200", "non-object-200",
         "identity-mismatch-200", "non-utf8-200"])
def test_transport_http_and_decode_failures_raise_the_typed_error(tmp_path, reply, reason):
    send, _ = transport({URL: reply})
    with pytest.raises(CoverageFetchError) as caught:
        recording_fetcher(ONE, COVER, captor(tmp_path, send).response)
    assert isinstance(caught.value, ValueError) and caught.value.reason == reason
    assert caught.value.url == URL
    assert str(caught.value) == f"{reason} (HTTP {caught.value.status}) for {URL}"
    assert len(Recordings(tmp_path)) == int(
        isinstance(reply, httpx.Response) and reply.status_code == 200)
    assert caught.value.status == (None if isinstance(reply, Exception) else reply.status_code)


def test_a_json_number_is_decoded_losslessly(tmp_path):
    body = json.dumps(companyconcept([fact()])).replace(
        '"val": 100', '"val": 12345678901234567890.12345')
    send, _ = transport({URL: httpx.Response(200, content=body,
                                              headers={"Content-Type": "application/json"})})
    (decoded,) = recording_fetcher(ONE, COVER, captor(tmp_path, send).response)
    assert decoded == replace(fact(), value=D("12345678901234567890.12345"))


def test_replay_answers_from_the_index_and_never_the_network(tmp_path):
    send, calls = transport({URL: ok([fact()])})
    first = captor(tmp_path, send).response(URL)
    replayer = Replayer(tmp_path)
    assert replayer.response(URL) == first and len(calls) == 1
    assert recording_fetcher(ONE, COVER, replayer.response) == (fact(),)
    with pytest.raises(CoverageFetchError, match="not recorded"):
        replayer.response(concept_url(TWO, COVER))
    (index,) = json.loads((tmp_path / "index.json").read_text()).values()
    (tmp_path / index["body_file"]).write_bytes(b"tampered")
    with pytest.raises(CoverageFetchError, match="hash"):
        replayer.response(URL)


def test_capture_fetches_each_url_once_with_sec_client_headers_and_timeout(tmp_path):
    send, calls = transport({URL: ok([fact()])})
    limited = []
    captor_ = Captor(tmp_path, user_agent=AGENT, timeout=TIMEOUT, transport=send,
                     limiter=type("Limiter", (), {"acquire": lambda self: limited.append(1)})())
    captor_.response(URL)
    captor_.response(URL)
    ((url, headers, timeout),) = calls
    assert (url, headers, timeout) == (
        URL, {"User-Agent": AGENT, "Accept": "application/json",
              "Accept-Encoding": "gzip, deflate"},
        TIMEOUT)
    assert len(limited) == 1


def test_build_responder_selects_replay_or_capture(tmp_path, monkeypatch):
    rates = []
    monkeypatch.setenv("EQI_SEC_USER_AGENT", AGENT)
    monkeypatch.setenv("EQI_SEC_TIMEOUT_SECONDS", str(TIMEOUT))
    monkeypatch.setattr("eqi.share_recordings.TokenBucketRateLimiter", rates.append)
    send, calls = transport({URL: ok([fact()])})
    monkeypatch.setattr(httpx, "get", send)
    captured = tmp_path / "new"
    responder = build_responder(None, captured)
    assert captured.is_dir()
    first = responder.response(URL)
    assert rates == [8]
    ((url, headers, timeout),) = calls
    assert (headers["User-Agent"], timeout) == (AGENT, TIMEOUT)
    assert (captured / "index.json").exists()
    assert first == (200, json.dumps(companyconcept([fact()])).encode())
    replay = build_responder(captured, None)
    assert replay.response(URL) == first and len(calls) == 1
    with pytest.raises(CoverageFetchError, match="not recorded"):
        replay.response(concept_url(TWO, COVER))
    assert len(calls) == 1



def scripted(*replies):
    """A transport that answers each call with the next reply, repeating the last one, and
    records every call."""
    calls = []

    def send(url, headers, timeout):
        calls.append(url)
        reply = replies[min(len(calls), len(replies)) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply
    return send, calls


def write_index(directory, document):
    """An index.json holding exactly this document, whatever its shape."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "index.json"
    path.write_text(document if isinstance(document, str) else json.dumps(document))
    return path


def index_entry(digest, status=200, body_file=None):
    return {"status": status, "body_file": f"{digest}.body" if body_file is None else body_file,
            "sha256": digest}


ABSENT = concept_url(TWO, COVER)


@pytest.mark.parametrize("document", ["[]", "null", '"text"', "12"])
def test_an_index_that_is_not_an_object_is_refused_with_the_file_named(tmp_path, document):
    path = write_index(tmp_path, document)
    with pytest.raises(eqi.share_recordings.RecordingIndexError) as caught:
        Recordings(tmp_path)
    assert isinstance(caught.value, ValueError) and str(path) in str(caught.value)


@pytest.mark.parametrize("body_file", [
    "../other.body", "/fixture.body", "sub/" + "a" * 64 + ".body", f"{'a' * 64}.body/x",
    f"{'b' * 64}.body"])
def test_a_body_file_that_is_not_its_digest_name_is_refused_at_load(tmp_path, body_file):
    path = write_index(tmp_path, {URL: index_entry("a" * 64, body_file=body_file)})
    with pytest.raises(eqi.share_recordings.RecordingIndexError) as caught:
        Recordings(tmp_path)
    message = str(caught.value)
    assert str(path) in message and URL in message and "body_file" in message


@pytest.mark.parametrize(("field", "value"), [
    ("status", "200"), ("status", 200.5), ("status", True), ("status", None),
    ("sha256", "A" * 64), ("sha256", "a" * 63), ("sha256", "g" * 64), ("sha256", 5),
    ("body_file", 5), ("body_file", None)])
def test_an_entry_with_a_mistyped_field_is_refused_at_load(tmp_path, field, value):
    path = write_index(tmp_path, {URL: index_entry("a" * 64) | {field: value}})
    with pytest.raises(eqi.share_recordings.RecordingIndexError) as caught:
        Recordings(tmp_path)
    message = str(caught.value)
    assert str(path) in message and URL in message and field in message


@pytest.mark.parametrize("entry", [
    {"status": 200, "sha256": "a" * 64}, {"status": 200, "body_file": f"{'a' * 64}.body"},
    index_entry("a" * 64) | {"extra": 1}, [200, f"{'a' * 64}.body", "a" * 64], "x", None])
def test_an_entry_without_exactly_the_three_fields_is_refused_at_load(tmp_path, entry):
    path = write_index(tmp_path, {URL: entry})
    with pytest.raises(eqi.share_recordings.RecordingIndexError) as caught:
        Recordings(tmp_path)
    message = str(caught.value)
    assert str(path) in message and URL in message


def test_a_truncated_index_is_refused_with_the_file_named(tmp_path):
    path = write_index(tmp_path, '{"' + URL + '": {"status": 200, "body')
    with pytest.raises(eqi.share_recordings.RecordingIndexError) as caught:
        Recordings(tmp_path)
    message = str(caught.value)
    assert str(path) in message and "JSON" in message


def test_a_directory_written_by_the_first_version_loads_unchanged(tmp_path):
    body = json.dumps(companyconcept([fact()])).encode()
    absent = sha256(XML_404)
    (tmp_path / f"{sha256(body)}.body").write_bytes(body)
    (tmp_path / f"{absent}.body").write_bytes(XML_404)
    write_index(tmp_path, {URL: index_entry(sha256(body)), ABSENT: index_entry(absent, 404)})
    recordings = Recordings(tmp_path)
    assert recordings.answer(URL) == (200, body)
    assert recordings.answer(ABSENT) == (404, XML_404)
    assert Replayer(tmp_path).response(URL) == (200, body)


def test_a_symlinked_body_is_neither_read_nor_written_through(tmp_path):
    body = json.dumps(companyconcept([fact()])).encode()
    directory, outside = tmp_path / "recordings", tmp_path / "outside"
    outside.mkdir()
    Recordings(directory).record(URL, 200, body)
    filed = directory / f"{sha256(body)}.body"
    (outside / "copy.body").write_bytes(body)
    filed.unlink()
    filed.symlink_to(outside / "copy.body")
    assert Recordings(directory).answer(URL) is None
    with pytest.raises(CoverageFetchError, match="symlink"):
        Replayer(directory).response(URL)
    innocent = outside / "innocent.txt"
    innocent.write_text("keep me")
    filed.unlink()
    filed.symlink_to(innocent)
    Recordings(directory).record(URL, 200, body)
    assert not os.path.islink(filed) and filed.read_bytes() == body
    assert innocent.read_text() == "keep me"


def test_an_oversized_recorded_body_is_refused_and_requested_again(tmp_path, monkeypatch):
    final = ok([fact()])
    monkeypatch.setattr(eqi.share_recordings, "MAX_BODY_BYTES", len(final.content))
    oversized = b"x" * (len(final.content) + 1)
    (tmp_path / f"{sha256(oversized)}.body").write_bytes(oversized)
    write_index(tmp_path, {URL: index_entry(sha256(oversized))})
    assert Recordings(tmp_path).answer(URL) is None
    with pytest.raises(CoverageFetchError, match=f"more than the {len(final.content)}"):
        Replayer(tmp_path).response(URL)
    send, calls = scripted(final)
    with closing(captor(tmp_path, send)) as capture:
        assert capture.response(URL) == (200, final.content)
    assert calls == [URL] and Replayer(tmp_path).response(URL) == (200, final.content)


def test_a_body_over_the_cap_is_not_recorded(tmp_path, monkeypatch):
    final = ok([fact()])
    monkeypatch.setattr(eqi.share_recordings, "MAX_BODY_BYTES", len(final.content) - 1)
    send, calls = scripted(final)
    with closing(captor(tmp_path, send)) as capture:
        with pytest.raises(CoverageFetchError) as caught:
            capture.response(URL)
    assert (caught.value.status, caught.value.reason) == (
        200, f"body over the {len(final.content) - 1} byte cap")
    assert calls == [URL] and len(Recordings(tmp_path)) == 0
    assert not list(tmp_path.glob("*.body"))


@pytest.mark.parametrize("size_at_open", [8, 20], ids=["grew-after-stat", "oversized-at-stat"])
def test_an_oversized_body_is_refused_with_bounded_io(tmp_path, monkeypatch, size_at_open):
    oversized = b"x" * 20
    (tmp_path / f"{sha256(oversized)}.body").write_bytes(oversized)
    write_index(tmp_path, {URL: index_entry(sha256(oversized))})
    monkeypatch.setattr(eqi.share_recordings, "MAX_BODY_BYTES", 8)
    replay = Replayer(tmp_path)
    reads = []
    real_fdopen = os.fdopen
    real_fstat = os.fstat

    def reported_size(fd):
        return type("FileInfo", (), {"st_mode": real_fstat(fd).st_mode,
                                     "st_size": size_at_open})()

    class Spied:
        """A file handle that records how many bytes each read asks for."""

        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.handle.close()

        def fileno(self):
            return self.handle.fileno()

        def read(self, size=-1):
            reads.append(size)
            return self.handle.read(size)
    monkeypatch.setattr(os, "fdopen",
                        lambda fd, *args, **kwargs: Spied(real_fdopen(fd, *args, **kwargs)))
    monkeypatch.setattr(os, "fstat", reported_size)
    with pytest.raises(CoverageFetchError, match="more than the 8"):
        replay.response(URL)
    assert reads == ([9] if size_at_open == 8 else [])


def test_a_dangling_index_symlink_is_refused_without_creating_files(tmp_path):
    index = tmp_path / "index.json"
    index.symlink_to(tmp_path / "missing.json")
    with pytest.raises(eqi.share_recordings.RecordingIndexError, match="index.json.*symlink"):
        Replayer(tmp_path)
    assert list(tmp_path.iterdir()) == [index]


def test_a_body_that_is_not_a_regular_file_is_refused(tmp_path):
    body = b"body"
    (tmp_path / f"{sha256(body)}.body").mkdir()
    write_index(tmp_path, {URL: index_entry(sha256(body))})
    assert Recordings(tmp_path).answer(URL) is None
    with pytest.raises(CoverageFetchError, match="not a regular file"):
        Replayer(tmp_path).response(URL)


def test_an_interrupted_index_write_leaves_the_old_index_and_no_partial_file(
        tmp_path, monkeypatch):
    recordings = Recordings(tmp_path)
    recordings.record(URL, 200, b"first")
    index = tmp_path / "index.json"
    before = index.read_bytes()
    real_replace = os.replace

    def no_space_for_the_index(source, destination):
        if destination == index:
            raise OSError(28, "No space left on device")
        return real_replace(source, destination)
    monkeypatch.setattr(eqi.share_recordings.os, "replace", no_space_for_the_index)
    with pytest.raises(OSError, match="No space left"):
        recordings.record(ABSENT, 200, b"second")
    monkeypatch.undo()
    assert index.read_bytes() == before and recordings.entry(ABSENT) is None
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        ["index.json", f"{sha256(b'first')}.body", f"{sha256(b'second')}.body"])


def test_an_interrupted_body_write_leaves_no_body_and_no_entry(tmp_path, monkeypatch):
    recordings = Recordings(tmp_path)
    real_replace = os.replace

    def no_space_for_a_body(source, destination):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(eqi.share_recordings.os, "replace", no_space_for_a_body)
    with pytest.raises(OSError, match="No space left"):
        recordings.record(URL, 200, b"body")
    monkeypatch.undo()
    assert recordings.entry(URL) is None
    assert list(tmp_path.iterdir()) == []


def test_capture_cannot_replace_the_index_with_one_it_cannot_reload(tmp_path, monkeypatch):
    recordings = Recordings(tmp_path)
    recordings.record(URL, 200, b"first")
    index = tmp_path / "index.json"
    before = index.read_bytes()
    monkeypatch.setattr(eqi.share_recordings, "MAX_INDEX_BYTES", len(before))
    with pytest.raises(eqi.share_recordings.RecordingIndexError, match="index.json"):
        recordings.record(ABSENT, 200, b"second")
    assert index.read_bytes() == before
    assert Replayer(tmp_path).response(URL) == (200, b"first")
    assert not (tmp_path / f"{sha256(b'second')}.body").exists()


@pytest.mark.parametrize("status", [403, 429, 500, 503])
def test_a_status_other_than_200_or_404_records_nothing_and_a_later_capture_asks_again(
        tmp_path, status):
    final = ok([fact()])
    failing, failing_calls = scripted(httpx.Response(status, text="later"))
    with closing(captor(tmp_path, failing)) as first:
        with pytest.raises(CoverageFetchError) as caught:
            first.response(URL)
    assert (caught.value.status, caught.value.reason) == (status, "unexpected status")
    assert failing_calls == [URL] and len(Recordings(tmp_path)) == 0
    assert not list(tmp_path.glob("*.body"))
    again, again_calls = scripted(final)
    with closing(captor(tmp_path, again)) as second:
        assert second.response(URL) == (200, final.content)
    assert again_calls == [URL] and len(Recordings(tmp_path)) == 1


def test_a_transport_error_records_nothing_and_a_later_capture_asks_again(tmp_path):
    failing, failing_calls = scripted(httpx.ConnectError("socket closed"))
    with closing(captor(tmp_path, failing)) as first:
        with pytest.raises(CoverageFetchError) as caught:
            first.response(URL)
    assert caught.value.status is None and caught.value.reason.startswith("transport")
    assert failing_calls == [URL] and len(Recordings(tmp_path)) == 0
    final = ok([fact()])
    again, again_calls = scripted(final)
    with closing(captor(tmp_path, again)) as second:
        assert second.response(URL) == (200, final.content)
    assert again_calls == [URL] and len(Recordings(tmp_path)) == 1


def test_a_frozen_transient_answer_from_an_older_directory_is_asked_again_by_a_capture(
        tmp_path):
    refused = b"<Error><Code>AccessDenied</Code></Error>"
    (tmp_path / f"{sha256(refused)}.body").write_bytes(refused)
    write_index(tmp_path, {URL: index_entry(sha256(refused), status=503)})
    assert Replayer(tmp_path).response(URL) == (503, refused)
    final = ok([fact()])
    send, calls = scripted(final)
    with closing(captor(tmp_path, send)) as capture:
        assert capture.response(URL) == (200, final.content)
    assert calls == [URL] and Recordings(tmp_path).answer(URL) == (200, final.content)


def test_a_capture_asks_again_for_a_recorded_body_that_is_missing_or_altered(tmp_path):
    final = ok([fact()])
    Recordings(tmp_path).record(URL, 200, b"gone")
    (tmp_path / f"{sha256(b'gone')}.body").unlink()
    send, calls = scripted(final)
    with closing(captor(tmp_path, send)) as capture:
        assert capture.response(URL) == (200, final.content)
    assert calls == [URL] and Recordings(tmp_path).answer(URL) == (200, final.content)
    (tmp_path / f"{sha256(final.content)}.body").write_bytes(b"altered")
    send, calls = scripted(final)
    with closing(captor(tmp_path, send)) as capture:
        assert capture.response(URL) == (200, final.content)
    assert calls == [URL] and Replayer(tmp_path).response(URL) == (200, final.content)


def test_a_replay_refuses_a_recorded_body_that_is_missing_or_altered(tmp_path):
    Recordings(tmp_path).record(URL, 200, b"body")
    filed = tmp_path / f"{sha256(b'body')}.body"
    filed.unlink()
    with pytest.raises(CoverageFetchError, match="unusable") as caught:
        Replayer(tmp_path).response(URL)
    assert caught.value.status == 200
    filed.write_bytes(b"altered")
    with pytest.raises(CoverageFetchError, match="hash"):
        Replayer(tmp_path).response(URL)
    with pytest.raises(CoverageFetchError, match="not recorded"):
        Replayer(tmp_path).response(ABSENT)


def test_a_second_capture_on_a_locked_directory_fails_fast_and_replay_needs_no_lock(tmp_path):
    final = ok([fact()])
    send, _ = transport({URL: final})
    with closing(captor(tmp_path, send)) as first:
        assert first.response(URL) == (200, final.content)
        with pytest.raises(eqi.share_recordings.CaptureLockedError) as caught:
            captor(tmp_path, send)
        message = str(caught.value)
        assert isinstance(caught.value, ValueError) and "capture.lock" in message
        assert Replayer(tmp_path).response(URL) == (200, final.content)
    assert captor(tmp_path, send).response(URL) == (200, final.content)


def test_a_failed_index_load_releases_the_capture_lock(tmp_path):
    write_index(tmp_path, "{")
    send, _ = scripted(ok([fact()]))
    with pytest.raises(eqi.share_recordings.RecordingIndexError) as caught:
        captor(tmp_path, send)
    write_index(tmp_path, {})
    # Retain the exception traceback (and thus the failed constructor's frame).
    with closing(captor(tmp_path, send)):
        assert caught.value.__traceback__ is not None


def test_a_closed_capture_cannot_write_during_a_later_capture(tmp_path):
    send, calls = scripted(ok([fact()]))
    first = captor(tmp_path, send)
    first.close()
    with closing(captor(tmp_path, send)):
        with pytest.raises(CoverageFetchError) as caught:
            first.response(URL)
    assert caught.value.reason == "capture is closed"
    assert calls == []


def test_capture_reads_only_its_two_settings_from_the_environment(tmp_path, monkeypatch):
    read = []

    class Environ(dict):
        """An environment that records every key a capture asks for."""
        def get(self, key, default=None):
            read.append(key)
            return super().get(key, default)
    monkeypatch.setattr("eqi.share_recordings.TokenBucketRateLimiter", lambda rate: None)
    send, calls = transport({URL: ok([fact()])})
    monkeypatch.setattr(httpx, "get", send)
    monkeypatch.setattr(os, "environ", Environ(EQI_SEC_USER_AGENT=AGENT,
                                                EQI_SEC_TIMEOUT_SECONDS="3.5"))
    build_responder(None, tmp_path / "capture").response(URL)
    monkeypatch.setattr(os, "environ", Environ())
    build_responder(None, tmp_path / "defaults").response(URL)
    assert [(headers["User-Agent"], timeout) for _, headers, timeout in calls] == [
        (AGENT, 3.5), (DEFAULT_USER_AGENT, 20.0)]
    assert sorted(set(read)) == ["EQI_SEC_TIMEOUT_SECONDS", "EQI_SEC_USER_AGENT"]
    assert not hasattr(eqi.share_recordings, "load_settings")


def test_capture_needs_no_auth_secret_and_creates_no_eqi_data_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("EQI_AUTH_ENABLED", "true")
    monkeypatch.delenv("EQI_AUTH_SECRET", raising=False)
    monkeypatch.setattr("eqi.share_recordings.TokenBucketRateLimiter", lambda rate: None)
    send, _ = transport({URL: ok([fact()])})
    monkeypatch.setattr(httpx, "get", send)
    assert build_responder(None, tmp_path / "capture").response(URL)[0] == 200
    assert not (tmp_path / ".eqi-data").exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["capture"]


@pytest.mark.parametrize("raw", ["abc", "", "0", "-1", "inf", "nan"])
def test_a_timeout_that_is_not_a_finite_positive_number_is_a_typed_error(
        tmp_path, monkeypatch, raw):
    monkeypatch.setenv("EQI_SEC_TIMEOUT_SECONDS", raw)
    with pytest.raises(eqi.share_recordings.CaptureSettingsError) as caught:
        build_responder(None, tmp_path / "capture")
    message = str(caught.value)
    assert isinstance(caught.value, ValueError) and "EQI_SEC_TIMEOUT_SECONDS" in message
    assert not (tmp_path / "capture").exists()


FILING_EVENTS = """CREATE TABLE filing_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, accession TEXT NOT NULL, cik TEXT NOT NULL,
    ticker TEXT, form_type TEXT NOT NULL, filed_date TEXT, updated_at TEXT, index_url TEXT,
    company_name TEXT, title TEXT, discovered_at INTEGER NOT NULL, shares_outstanding REAL,
    shares_authorized REAL, as_of_date TEXT, tag_used_outstanding TEXT, tag_used_authorized TEXT,
    extracted_facts_json TEXT, version INTEGER NOT NULL DEFAULT 1,
    effective_from INTEGER NOT NULL, effective_until INTEGER, superseded_by INTEGER,
    content_hash TEXT NOT NULL DEFAULT '', UNIQUE(accession, version))"""
ROWS = [(ONE, "ONE", "10-K", "2024-01-03"), (TWO, None, "10-Q", "2024-01-03")]


def source_file(tmp_path, rows=ROWS):
    """A source store with the production filing_events columns."""
    path = tmp_path / "source.sqlite"
    conn = sqlite3.connect(path)
    conn.execute(FILING_EVENTS)
    conn.executemany("INSERT INTO filing_events(accession,cik,ticker,form_type,filed_date,"
                     "discovered_at,effective_from) VALUES(?,?,?,?,?,0,0)",
                     [("a" + row[0][-1], *row) for row in rows])
    conn.commit()
    conn.close()
    return path


def fingerprint(path):
    """The file's bytes and its logical tables."""
    conn = sqlite3.connect(path)
    dump = list(conn.iterdump())
    conn.close()
    return hashlib.sha256(path.read_bytes()).hexdigest(), dump


def recorded_transport(by_cik):
    """A transport that answers each CIK's cover facts and a 404 for every other URL."""
    responses = {concept_url(cik, COVER): ok([f for f in facts if f.concept == COVER])
                 for cik, facts in by_cik.items() if any(f.concept == COVER for f in facts)}
    calls = []

    def send(url, headers, timeout):
        calls.append(url)
        return responses.get(url) or httpx.Response(404, content=XML_404,
                                                    headers={"Content-Type": "application/xml"})
    return send, calls


def cli(*paths, as_of="2024-02-01"):
    return ["--db", str(paths[0]), "--as-of", as_of, "--cover-ciks", str(paths[-1]),
            *[str(p) for p in paths[1:-1]]]


def without_run_specifics(report):
    """The measurement content: everything except the acquisition clock, the command and
    the output path."""
    stable = {k: v for k, v in report.items() if k not in ("acquisition", "command", "cover_ciks")}
    return dict(stable, cover_ciks={k: v for k, v in report["cover_ciks"].items() if k != "path"})


def test_cli_requires_db_as_of_one_mode_and_cover_ciks():
    valid = ["--db", "x", "--as-of", "2024-02-01", "--cover-ciks", "c"]
    for argv in ([], valid[:-2], valid + ["--recordings", "r", "--capture", "c"]):
        with pytest.raises(SystemExit) as caught:
            parse_args(argv)
        assert caught.value.code == 2
    parsed = parse_args(valid + ["--recordings", "r"])
    assert (parsed.db, parsed.as_of, parsed.recordings, parsed.capture, parsed.cover_ciks) == (
        Path("x"), date(2024, 2, 1), Path("r"), None, Path("c"))


def test_cli_symbols_file_lines_are_normalized_and_an_empty_file_is_rejected(tmp_path):
    assert read_symbols(None) is None
    symbols = tmp_path / "symbols.txt"
    symbols.write_text(" abc \n\nTWO\n")
    assert read_symbols(symbols) == {"ABC", "TWO"}
    symbols.write_text("\n  \n")
    with pytest.raises(ValueError, match="empty"):
        read_symbols(symbols)


def test_cli_rejects_an_explicitly_empty_symbols_file(tmp_path, capsys):
    symbols = tmp_path / "symbols.txt"
    symbols.write_text("\n")
    report = tmp_path / "cover-ciks.txt"
    assert main(cli(tmp_path / "source.sqlite", "--recordings", tmp_path / "r",
                    "--symbols-file", symbols, report)) == 1
    assert "symbols file" in capsys.readouterr().err and not report.exists()


def test_cli_never_creates_or_rewrites_the_source_store(tmp_path, capsys):
    missing = tmp_path / "missing.sqlite"
    assert main(cli(missing, "--recordings", tmp_path / "r", tmp_path / "cover-ciks.txt")) == 1
    assert "missing.sqlite" in capsys.readouterr().err and not missing.exists()


@pytest.mark.parametrize("input_name", ["db", "symbols", "wal"])
@pytest.mark.parametrize("alias", ["direct", "symlink", "hardlink"])
def test_cli_rejects_cover_output_aliases_before_capture(tmp_path, capsys, monkeypatch,
                                                        input_name, alias):
    source = source_file(tmp_path)
    symbols = tmp_path / "symbols.txt"
    symbols.write_text("ONE\n")
    sidecar = source.with_name(source.name + "-wal")
    if input_name == "wal":
        sidecar.touch()
    target = {"db": source, "symbols": symbols, "wal": sidecar}[input_name]
    output = tmp_path / "cover.txt"
    if alias == "direct":
        output = target
    elif alias == "symlink":
        output.symlink_to(target)
    else:
        output.hardlink_to(target)
    before = target.read_bytes()
    capture = tmp_path / "capture"
    send, calls = recorded_transport({})
    monkeypatch.setattr(httpx, "get", send)
    assert main(cli(source, "--capture", capture, "--symbols-file", symbols, output)) == 1
    assert "--cover-ciks" in capsys.readouterr().err
    assert target.read_bytes() == before and not capture.exists() and not calls


@pytest.mark.parametrize("input_flag", ["--db", "--symbols-file"])
@pytest.mark.parametrize("layout", ["nested", "input-alias", "capture-alias", "link-entry"])
def test_cli_rejects_inputs_in_capture_tree_before_setup(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
        input_flag: str, layout: str) -> None:
    capture = tmp_path / "recordings"
    nested = capture / "inputs"
    nested.mkdir(parents=True)
    input_dir = tmp_path if layout == "link-entry" else nested
    source = source_file(input_dir if input_flag == "--db" else tmp_path)
    symbols = (input_dir if input_flag == "--symbols-file" else tmp_path) / "symbols.txt"
    symbols.write_text("ONE\n")
    supplied = target = source if input_flag == "--db" else symbols
    if layout in ("input-alias", "link-entry"):
        supplied = (tmp_path if layout == "input-alias" else nested) / "input-alias"
        supplied.symlink_to(target)
    if layout == "capture-alias":
        alias = tmp_path / "recordings-alias"
        alias.symlink_to(capture, target_is_directory=True)
        capture = alias
    if input_flag == "--db":
        source = supplied
    else:
        symbols = supplied

    def unexpected(*_args: str, **_kwargs: str) -> None:
        pytest.fail("preflight reached responder setup or SQLite open")

    before = set(tmp_path.rglob("*")), source.read_bytes(), symbols.read_bytes()
    monkeypatch.setattr(eqi.share_coverage, "build_responder", unexpected)
    monkeypatch.setattr(sqlite3, "connect", unexpected)
    assert main(cli(source, "--capture", capture, "--symbols-file", symbols,
                    tmp_path / "cover.txt")) == 1
    error = capsys.readouterr().err
    assert input_flag in error and "--capture" in error
    assert (set(tmp_path.rglob("*")), source.read_bytes(), symbols.read_bytes()) == before


def test_cli_replay_still_accepts_inputs_in_recordings(tmp_path: Path) -> None:
    directory = tmp_path / "recordings"
    directory.mkdir()
    source = source_file(directory, [ROWS[0]])
    symbols = directory / "symbols.txt"
    symbols.write_text("ONE\n")
    recordings = Recordings(directory)
    for tag_name in (COVER, BALANCE, AUTH):
        recordings.record(concept_url(ONE, tag_name), 404, b"")
    report = tmp_path / "cover.txt"
    assert main(cli(source, "--recordings", directory, "--symbols-file", symbols, report)) == 0
    assert report.read_bytes() == b""


@pytest.mark.parametrize("mode", ["--recordings", "--capture"])
@pytest.mark.parametrize("location", ["inside", "linked-parent", "linked-output", "hardlink"])
def test_cli_rejects_cover_output_in_recordings(tmp_path, capsys, monkeypatch, mode, location):
    source = source_file(tmp_path)
    directory = tmp_path / "recordings"
    directory.mkdir()
    output = directory / "cover.txt"
    if location == "linked-parent":
        link = tmp_path / "alias"
        link.symlink_to(directory, target_is_directory=True)
        output = link / "cover.txt"
    elif location == "linked-output":
        output = tmp_path / "cover.txt"
        output.symlink_to(directory / "cover.txt")
    elif location == "hardlink":
        (directory / "cover.txt").write_bytes(b"original")
        output = tmp_path / "alias.txt"
        output.hardlink_to(directory / "cover.txt")
    before = {p.name: p.read_bytes() for p in directory.iterdir()}
    send, calls = recorded_transport({})
    monkeypatch.setattr(httpx, "get", send)
    assert main(cli(source, mode, directory, output)) == 1
    assert "--cover-ciks" in capsys.readouterr().err
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == before and not calls


@pytest.mark.parametrize("bad_cik", ["invalid", "123", "", "１２３４５６７８９０", b"1234567890"])
def test_cli_counts_invalid_cik_without_requesting_it(tmp_path, capsys, monkeypatch, bad_cik):
    source = source_file(tmp_path, [ROWS[0]])
    with closing(sqlite3.connect(source)) as conn:
        conn.execute("INSERT INTO filing_events(accession,cik,ticker,form_type,filed_date,"
                     "discovered_at,effective_from) VALUES(?,?,?,?,?,0,0)",
                     ("bad", bad_cik, "BAD", "10-Q", "2024-01-03"))
        conn.commit()
    send, calls = recorded_transport({ONE: [fact()]})
    monkeypatch.setattr(httpx, "get", send)
    assert main(cli(source, "--capture", tmp_path / "capture", tmp_path / "cover.txt")) == 0
    report = json.loads(capsys.readouterr().out)
    assert (report["all"]["ciks"], report["all"]["failed"]) == (2, 1)
    assert report["errors"] == [{"cik": str(bad_cik), "error_type": "InvalidCIKError"}]
    assert [issuer["cik"] for issuer in report["issuers"]] == [ONE]
    assert calls == [concept_url(ONE, tag) for tag in (COVER, BALANCE, AUTH)]


@pytest.mark.parametrize("broken", ["units-null", "entries-object", "accession-list", "form-null",
                                    "fiscal-year-text", "deep-document"])
def test_cli_counts_malformed_200_identically_in_capture_and_replay(
        tmp_path, capsys, monkeypatch, broken):
    source = source_file(tmp_path)
    payload = companyconcept([replace(fact(), cik=TWO)])
    if broken == "units-null":
        payload["units"] = None
    elif broken == "entries-object":
        payload["units"] = {"shares": {}}
    else:
        field, value = {"accession-list": ("accn", []), "form-null": ("form", None),
                        "fiscal-year-text": ("fy", "2024"), "deep-document": ("fy", 2024)}[broken]
        payload["units"]["shares"][0][field] = value
    body = (b"[" * 2000 + b"0" + b"]" * 2000 if broken == "deep-document"
            else json.dumps(payload).encode())
    bad_url = concept_url(TWO, COVER)
    good_url = concept_url(ONE, COVER)
    send, calls = transport({bad_url: httpx.Response(200, content=body), good_url: ok([fact()]),
                             **{concept_url(cik, tag): httpx.Response(404)
                                for cik in (ONE, TWO) for tag in (BALANCE, AUTH)}})
    monkeypatch.setattr(httpx, "get", send)
    directory = tmp_path / "capture"
    assert main(cli(source, "--capture", directory, tmp_path / "cover.txt")) == 0
    first = json.loads(capsys.readouterr().out)
    assert (first["all"]["failed"], first["errors"]) == (
        1, [{"cik": TWO, "error_type": "CoverageFetchError"}])
    assert [issuer["cik"] for issuer in first["issuers"]] == [ONE]
    assert Replayer(directory).response(bad_url) == (200, body)
    assert main(cli(source, "--recordings", directory, tmp_path / "replay.txt")) == 0
    assert without_run_specifics(first) == without_run_specifics(json.loads(capsys.readouterr().out))
    assert len(calls) == 4


def test_cli_continues_to_next_issuer_after_invalid_decimal(tmp_path, capsys, monkeypatch):
    source = source_file(tmp_path)
    payload = companyconcept([fact()])
    payload["units"]["shares"][0]["val"] = "number-placeholder"
    body = json.dumps(payload).encode().replace(b'"number-placeholder"', b"1e999999999999999999999")
    bad_url, good_url = concept_url(ONE, COVER), concept_url(TWO, COVER)
    send, calls = transport({bad_url: httpx.Response(200, content=body),
                             good_url: ok([replace(fact(), cik=TWO)]),
                             **{concept_url(TWO, tag): httpx.Response(404) for tag in (BALANCE, AUTH)}})
    monkeypatch.setattr(httpx, "get", send)
    directory = tmp_path / "capture"
    assert main(cli(source, "--capture", directory, tmp_path / "cover.txt")) == 0
    captured = json.loads(capsys.readouterr().out)
    assert captured["errors"] == [{"cik": ONE, "error_type": "CoverageFetchError"}]
    assert [issuer["cik"] for issuer in captured["issuers"]] == [TWO]
    assert calls[0][0] == bad_url and calls[1][0] == good_url
    assert Replayer(directory).response(bad_url) == (200, body)
    assert main(cli(source, "--recordings", directory, tmp_path / "replay.txt")) == 0
    assert without_run_specifics(captured) == without_run_specifics(json.loads(capsys.readouterr().out))
    assert len(calls) == 4


@pytest.mark.parametrize("kind", ["wal-header", "-wal", "-shm", "-journal", "dangling-sidecar"])
def test_cli_refuses_nonstandalone_snapshot_before_connect_or_capture(tmp_path, monkeypatch,
                                                                  capsys, kind):
    source = source_file(tmp_path)
    if kind == "wal-header":
        with closing(sqlite3.connect(source)) as conn:
            assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        assert set(tmp_path.iterdir()) == {source}
    elif kind == "dangling-sidecar":
        source.with_name(source.name + "-wal").symlink_to(tmp_path / "absent")
    else:
        source.with_name(source.name + kind).write_bytes(b"fixture sidecar")
    before = {p.name: p.readlink() if p.is_symlink() else p.read_bytes()
              for p in tmp_path.iterdir()}
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("opened refused DB"))
    assert main(cli(source, "--capture", tmp_path / "capture", tmp_path / "cover.txt")) == 1
    assert "SnapshotError" in capsys.readouterr().err
    assert {p.name: p.readlink() if p.is_symlink() else p.read_bytes()
            for p in tmp_path.iterdir()} == before


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
@pytest.mark.parametrize("location", ["equal", "nested", "linked-parent", "parent-segment"])
def test_cli_refuses_reserved_capture_paths_before_setup(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
        suffix: str, location: str) -> None:
    source = source_file(tmp_path)
    sidecar = source.with_name(source.name + suffix)
    parent_alias = tmp_path / "snapshot-directory"
    parent_alias.symlink_to(tmp_path, target_is_directory=True)
    capture = {
        "equal": sidecar,
        "nested": sidecar / "capture",
        "linked-parent": parent_alias / sidecar.name / "capture",
        "parent-segment": parent_alias / sidecar.name / ".." / "capture",
    }[location]
    before = set(tmp_path.iterdir()), source.read_bytes(), parent_alias.readlink()

    def unexpected(*_args: str, **_kwargs: str) -> None:
        pytest.fail("preflight allowed capture setup or SQLite open")

    monkeypatch.setattr(eqi.share_coverage, "build_responder", unexpected)
    monkeypatch.setattr(sqlite3, "connect", unexpected)
    assert main(cli(source, "--capture", capture, tmp_path / "cover.txt")) == 1
    error = capsys.readouterr().err
    assert "--capture" in error and str(sidecar) in error
    assert (set(tmp_path.iterdir()), source.read_bytes(), parent_alias.readlink()) == before


def test_cli_reads_standalone_snapshot_at_reserved_character_path(tmp_path):
    snapshot_dir = tmp_path / "snapshot"
    snapshot_dir.mkdir()
    source = source_file(snapshot_dir).rename(snapshot_dir / "source #?%.sqlite")
    before_bytes = source.read_bytes()
    directory = tmp_path / "recordings"
    recordings = Recordings(directory)
    for cik in (ONE, TWO):
        for tag in (COVER, BALANCE, AUTH):
            recordings.record(concept_url(cik, tag), 404, b"")
    result = subprocess.run([sys.executable, "-m", "eqi.share_coverage",
                             *cli(source, "--recordings", directory, tmp_path / "cover.txt")],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert (report["all"]["ciks"], report["all"]["failed"]) == (2, 0)
    assert report["source"]["sha256"] == hashlib.sha256(before_bytes).hexdigest()
    assert source.read_bytes() == before_bytes
    assert set(snapshot_dir.iterdir()) == {source}
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as conn:
        assert conn.execute("SELECT cik,ticker,form_type,filed_date FROM filing_events "
                            "ORDER BY cik").fetchall() == ROWS


def test_cli_reports_reproducible_a7_breakdowns_for_equal_pair_totals(tmp_path):
    source = source_file(tmp_path, [ROWS[0]])
    first = [tag(4, "2023-07-01", accession="a", start="2023-06-01"),
             tag(4, "2023-07-15", accession="b", start="2023-06-15"),
             tag(4, "2023-09-01", accession="c"),
             tag(2, "2023-09-01", accession="d")]

    def replay(directory):
        result = subprocess.run([sys.executable, "-m", "eqi.share_coverage",
                                 *cli(source, "--recordings", directory, tmp_path / "cover.txt")],
                                capture_output=True, text=True, check=False)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    reports = []
    for label, second in (("one", "1.234567890123456789012345678901"), ("two", "3")):
        directory = tmp_path / label
        recordings = Recordings(directory)
        paired = [replace(f, concept=RATIO2, value=D(second)) for f in first[:2]]
        unmatched = replace(paired[0], accession="c", value=D(9))
        for concept, facts in ((COVER, RISE), (BALANCE, []), (AUTH, []),
                               (FORWARD, list(reversed(first))), (REVERSE, []),
                               (RATIO2, [unmatched, *paired, paired[0]])):
            recordings.record(concept_url(ONE, concept), 200 if facts else 404,
                              json.dumps(companyconcept(facts), default=str).encode() if facts else b"")
        report = replay(directory)
        assert report["shapes"]["second_ratio_pairs"] == 2
        assert report["shape_breakdowns"] == replay(directory)["shape_breakdowns"]
        assert report["shape_breakdowns"]["second_ratio_pairs"] == [
            {"first_ratio": "4", "second_ratio": second, "occurrences": 2}]
        reports.append(report)
    assert reports[0]["shape_breakdowns"]["split_periods"] == [
        {"cik": ONE, "tag": FORWARD, "value": "2", "distinct_periods": 1, "non_overlapping_groups": 1},
        {"cik": ONE, "tag": FORWARD, "value": "4", "distinct_periods": 3, "non_overlapping_groups": 2}]
    assert reports[0]["shapes"] == reports[1]["shapes"]
    assert reports[0]["shape_breakdowns"] != reports[1]["shape_breakdowns"]


def test_recordings_normalizes_excessive_index_nesting(tmp_path):
    write_index(tmp_path, "[" * 2000 + "0" + "]" * 2000)
    with pytest.raises(eqi.share_recordings.RecordingIndexError, match="index.json"):
        Replayer(tmp_path)


def test_cli_captures_then_replays_one_report_and_leaves_the_source_unchanged(
        tmp_path, monkeypatch, capsys):
    source = source_file(tmp_path)
    before = fingerprint(source)
    send, _ = recorded_transport({ONE: pair("2"), TWO: []})
    monkeypatch.setattr(httpx, "get", send)
    cover, again = tmp_path / "cover-ciks.txt", tmp_path / "again.txt"
    capture_argv = cli(source, "--capture", tmp_path / "captured", cover)
    replay_argv = cli(source, "--recordings", tmp_path / "captured", again)
    assert main(capture_argv) == 0
    first = json.loads(capsys.readouterr().out)
    assert "details" not in first
    assert main(replay_argv) == 0
    second = json.loads(capsys.readouterr().out)
    assert fingerprint(source) == before
    assert without_run_specifics(first) == without_run_specifics(second)
    assert cover.read_bytes() == again.read_bytes() == b"0000000001\n"
    assert first["cover_ciks"]["count"] == 1
    assert first["cover_ciks"]["sha256"] == sha256(b"0000000001\n")
    assert first["source"]["sha256"] == before[0]
    assert first["code_commit"] not in ("", "unknown")
    assert first["command"] == [sys.executable, "-m", "eqi.share_coverage", *capture_argv]
    assert first["acquisition"]["requests"] == 9
    assert set(first["acquisition"]) == {"started_at", "finished_at", "requests"}
    assert first["symbols"] is None and first["errors"] == []
    assert first["recent_reporters"]["cover_fraction"] == 0.5
    assert first["bars"] == {
        "cover": {"fraction": 0.5, "minimum": "0.9", "pass": False},
        "computable": {"fraction": 0.5, "minimum": "0.8", "pass": False}}
    latest = first["issuers"][0]["latest"]
    assert (first["issuers"][0]["source_tag"], latest["shares_outstanding"],
            latest["ratio_12m"],
            latest["baseline_period_end_12m"]) == (COVER, "200", "1", "2023-01-01")
    assert json.dumps(first)


def test_cli_reports_a_failed_cik_and_applies_the_symbols_subset(tmp_path, capsys):
    source = source_file(tmp_path)
    recordings = tmp_path / "recordings"
    cover = [fact(), share(COVER, 200)]
    for concept in (COVER, BALANCE, AUTH, FORWARD, REVERSE, RATIO2):
        facts = [f for f in cover if f.concept == concept]
        body = json.dumps(companyconcept(facts)).encode() if facts else XML_404
        Recordings(recordings).record(concept_url(ONE, concept), 200 if facts else 404, body)
    symbols = tmp_path / "symbols.txt"
    symbols.write_text("one\n")
    report = tmp_path / "cover-ciks.txt"
    argv = cli(source, "--recordings", recordings, report)
    assert main([*argv, "--symbols-file", str(symbols)]) == 0
    subset = json.loads(capsys.readouterr().out)
    assert (subset["symbols"], subset["all"]["ciks"],
            subset["cover_ciks"]["count"]) == (["ONE"], 1, 1)
    assert main(argv) == 0
    whole = json.loads(capsys.readouterr().out)
    assert (whole["all"]["ciks"], whole["all"]["failed"], whole["errors"]) == (
        2, 1, [{"cik": TWO, "error_type": "CoverageFetchError"}])
    assert whole["recent_reporters"]["failed"] == 1
    assert whole["other_issuers"] == {k: None if k.endswith("fraction") else 0
                                      for k in whole["other_issuers"]}


def test_cli_opens_the_source_read_only_and_closes_it(monkeypatch, tmp_path):
    source = source_file(tmp_path)
    recordings = tmp_path / "recordings"
    for cik in (ONE, TWO):
        for concept in (COVER, BALANCE, AUTH):
            Recordings(recordings).record(concept_url(cik, concept), 404, b"")
    opened = []
    real_connect = sqlite3.connect

    class Spied:
        """The connection as share_coverage uses it: every statement it runs is recorded."""

        def __init__(self, database, **kwargs):
            self.conn = real_connect(database, **kwargs)
            self.database, self.kwargs = database, kwargs
            self.statements, self.flags = [], []
            opened.append(self)

        def execute(self, sql, *args, **kwargs):
            result = self.conn.execute(sql, *args, **kwargs)
            self.statements.append(sql)
            if sql.strip().upper().startswith("PRAGMA"):
                self.flags.append(self.conn.execute("PRAGMA query_only").fetchone()[0])
            return result

        def close(self):
            self.conn.close()

    class SpyingSqlite3:
        Error = sqlite3.Error
        connect = Spied

    monkeypatch.setattr(eqi.share_coverage, "sqlite3", SpyingSqlite3)
    assert main(cli(source, "--recordings", recordings, tmp_path / "cover.txt")) == 0
    (conn,) = opened
    assert (conn.database, conn.kwargs) == (source.resolve().as_uri() + "?mode=ro", {"uri": True})
    assert conn.statements[0] == "PRAGMA query_only=1"
    assert conn.flags == [1]
    assert all(sql.lstrip().upper().startswith("SELECT") for sql in conn.statements[1:])
    with pytest.raises(sqlite3.ProgrammingError):
        conn.conn.execute("SELECT 1")


def test_bars_pass_at_the_minimum_and_are_null_on_an_empty_bucket():
    def bars(cover, computable):
        return evaluate_bars({"recent_reporters": {
            "cover_fraction": cover, "computable_fraction": computable}})

    assert bars(.9, .8) == {
        "cover": {"fraction": .9, "minimum": D(".9"), "pass": True},
        "computable": {"fraction": .8, "minimum": D(".8"), "pass": True}}
    assert [bar["pass"] for bar in bars(.89, .79).values()] == [False, False]
    assert [bar["pass"] for bar in bars(None, None).values()] == [None, None]


@pytest.mark.parametrize("concept", [*CONCEPTS, RATIO2])
def test_the_document_builder_speaks_the_decoders_unit_for_every_concept(concept):
    built = fact(concept)
    assert decode(ONE, concept, companyconcept([built])) == (built,)


def nested(value):
    """Every leaf inside a nested structure."""
    if isinstance(value, dict):
        for item in value.values():
            yield from nested(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from nested(item)
    else:
        yield value


def test_measure_keeps_only_a_bounded_summary_of_each_issuer():
    second = fact(RATIO2, 4, "2023-07-01", "2024-01-02", "split")
    fetch, _ = recorded({ONE: WITH_TAG + [second], TWO: pair("2")})
    report = measure(connect(reporters(ONE, TWO)), fetch, AS_OF)
    assert [sorted(d) for d in report["details"]] == [
        ["cik", "latest", "observations", "source_tag"]] * 2
    assert not [leaf for leaf in nested(report) if isinstance(leaf, Fact)]
    assert (report["shapes"]["second_ratio_pairs"], report["shapes"]["inverted_intervals"],
            report["shapes"]["forward_tag_on_fall_intervals"]) == (1, 1, 1)


def test_cli_counts_observations_and_takes_latest_up_to_as_of(tmp_path, monkeypatch, capsys):
    source = source_file(tmp_path)
    later = share(COVER, 300, "2024-01-01", "2024-02-02", "c")
    send, _ = recorded_transport({ONE: pair("2") + [later], TWO: [replace(later, cik=TWO)]})
    monkeypatch.setattr(httpx, "get", send)
    argv = cli(source, "--capture", tmp_path / "captured", tmp_path / "cover.txt")
    assert main(argv) == 0
    issuers = {i["cik"]: i for i in json.loads(capsys.readouterr().out)["issuers"]}
    assert (issuers[ONE]["observations"], issuers[ONE]["latest"]["shares_outstanding"],
            issuers[ONE]["latest"]["filed_date"]) == (2, "200", "2024-01-03")
    assert (issuers[TWO]["observations"], issuers[TWO]["latest"]) == (0, None)


def test_cli_counts_a_second_ratio_beside_its_first_ratio_through_the_decoder(
        tmp_path, capsys):
    source = source_file(tmp_path)
    recordings = tmp_path / "recordings"
    second = fact(RATIO2, 4, "2023-07-01", "2024-01-02", "synthetic-split")
    beside_four = pair("2", tag=4) + [second]
    beside_one = [replace(f, cik=TWO) for f in pair("2", tag=1) + [second]]
    for cik, facts in ((ONE, beside_four), (TWO, beside_one)):
        for concept in (COVER, BALANCE, AUTH, FORWARD, REVERSE, RATIO2):
            body = [f for f in facts if f.concept == concept]
            Recordings(recordings).record(
                concept_url(cik, concept), 200 if body else 404,
                json.dumps(companyconcept(body)).encode() if body else XML_404)
    symbols = tmp_path / "symbols.txt"
    symbols.write_text("ONE\n")
    argv = cli(source, "--recordings", recordings, tmp_path / "cover-ciks.txt")
    assert main([*argv, "--symbols-file", str(symbols)]) == 0
    assert json.loads(capsys.readouterr().out)["shapes"]["second_ratio_pairs"] == 1
    assert main(argv) == 0
    shapes = json.loads(capsys.readouterr().out)["shapes"]
    assert (shapes["second_ratio_pairs"],
            shapes["first_one_second_other_pairs"]) == (2, 1)


def test_the_cli_reports_a_locked_capture_directory_in_one_line_and_exits_1(
        tmp_path, monkeypatch, capsys):
    source = source_file(tmp_path)
    send, _ = recorded_transport({ONE: pair("2")})
    monkeypatch.setattr(httpx, "get", send)
    directory, cover = tmp_path / "captured", tmp_path / "cover.txt"
    holder = captor(directory, send)
    try:
        assert main(cli(source, "--capture", directory, cover)) == 1
    finally:
        holder.close()
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "capture.lock" in err and not cover.exists()
    assert main(cli(source, "--capture", directory, cover)) == 0
    assert json.loads(capsys.readouterr().out)["all"]["failed"] == 0


def test_the_capture_lock_dies_with_its_captor_even_when_it_is_not_closed(tmp_path):
    import gc
    final = ok([fact()])
    send, _ = transport({URL: final})
    capture = captor(tmp_path, send)
    assert capture.response(URL) == (200, final.content)
    del capture
    gc.collect()
    assert captor(tmp_path, send).response(URL) == (200, final.content)
