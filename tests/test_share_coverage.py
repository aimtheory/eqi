import hashlib
import json
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from pathlib import Path
import sqlite3
import sys

import httpx
import pytest

import eqi.share_coverage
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
    assert len(Recordings(tmp_path)) == int(not isinstance(reply, Exception))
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
    settings = type("Settings", (), {"sec_user_agent": AGENT,
                                     "sec_timeout_seconds": TIMEOUT})()
    monkeypatch.setattr("eqi.share_recordings.TokenBucketRateLimiter", rates.append)
    monkeypatch.setattr("eqi.share_recordings.load_settings", lambda: settings)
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
    assert (conn.database, conn.kwargs) == (f"file:{source.resolve()}?mode=ro", {"uri": True})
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
