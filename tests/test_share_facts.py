import ast
from dataclasses import fields, replace
from datetime import date
from decimal import Decimal as D
import hashlib
import inspect
import json
from pathlib import Path

import pytest

import eqi.share_facts
from eqi.share_facts import (
    AUTH, BALANCE, CONCEPTS, FLOAT, UNLIMITED, Fact, FactDecodeError,
)
from eqi.share_facts import COVER, FORWARD, REVERSE, RATIO2, decode, fact_key
from share_cases import fact, pair

ROOT = Path(__file__).parent / "fixtures" / "share_structure"

def test_real_late_tag_and_implausible_value_are_preserved():
    payload = json.loads((ROOT / "imunon-2013-inverted-late-tag.json").read_text())
    tag, = decode("0000749647", FORWARD, payload)
    assert (tag.value, tag.period_start, tag.period_end, tag.filed_date) == (
        D("4.5"), date(2013, 10, 26), date(2013, 10, 28), date(2014, 3, 13))
    rows = decode("0000749647", COVER, json.loads(
        (ROOT / "imunon-implausible-one.json").read_text()))
    assert rows[0].value == 1  # A3, not the transport, makes this unknown.
    assert "Ratio1Reverse" in REVERSE and REVERSE != RATIO2
    assert len(fact_key(tag)) == 9

SYNTHETIC_CIK = "0000000001"
IDENTITY_KEYS = ("cik", "taxonomy", "tag")
HEX_DIGITS = set("0123456789abcdef")
# Synthetic output pinned byte for byte by Task S0.3's test_observation_golden_fixture; not recorded evidence.
SYNTHETIC_FILES = {"observation-golden.json"}


def entry(**changes):
    """One synthetic fact; recorded evidence is only ever read from the fixtures."""
    base = {"end": "2023-06-30", "val": 100, "accn": "synthetic-a",
            "fy": 2023, "fp": "Q2", "form": "10-Q", "filed": "2023-07-31"}
    return {**base, **changes}


def document(rows, *, cik=1, taxonomy="dei", tag="EntityCommonStockSharesOutstanding",
             unit="shares"):
    """A synthetic companyconcept document carrying `rows` under one unit."""
    return {"cik": cik, "taxonomy": taxonomy, "tag": tag, "units": {unit: rows}}


def decode_one(concept, rows, **document_changes) -> Fact:
    """Decode a synthetic document for `concept` and return its single fact."""
    taxonomy, tag = concept.split(":", 1)
    payload = document(rows, **{"taxonomy": taxonomy, "tag": tag, **document_changes})
    return decode(f"{payload['cik']:010d}", concept, payload)[0]


def without(*keys):
    return {key: value for key, value in entry().items() if key not in keys}


def differing(left, right):
    """Positions where two equal-length sequences differ."""
    return [i for i, (x, y) in enumerate(zip(left, right)) if x != y]


@pytest.mark.parametrize(("concept", "unit", "ingested"), [
    (COVER, "shares", True), (BALANCE, "shares", True), (AUTH, "shares", True),
    (UNLIMITED, "shares", True), (FLOAT, "USD", True), (FORWARD, "pure", True),
    (REVERSE, "pure", True), (RATIO2, "pure", False)])
def test_each_concept_decodes_in_its_own_unit(concept, unit, ingested) -> None:
    decoded = decode_one(concept, [entry()], unit=unit)
    assert (decoded.concept, decoded.unit) == (concept, unit)
    assert (concept in CONCEPTS) is ingested and len(CONCEPTS) == 7


KEY_COMPONENTS = [
    ("cik", {"cik": "0000000002"}, 0),
    ("taxonomy", {"concept": "us-gaap:EntityCommonStockSharesOutstanding"}, 1),
    ("tag", {"concept": "dei:SyntheticTagForIdentityTest"}, 2),
    ("unit", {"unit": "USD"}, 3), ("period_end", {"period_end": date(2023, 6, 29)}, 4),
    ("period_start", {"period_start": date(2023, 1, 1)}, 5),
    ("filed_date", {"filed_date": date(2023, 8, 1)}, 6),
    ("accession", {"accession": "synthetic-b"}, 7), ("form", {"form": "10-K"}, 8)]


@pytest.mark.parametrize(("_component", "change", "index"), KEY_COMPONENTS,
                         ids=[component for component, _, _ in KEY_COMPONENTS])
def test_each_of_the_nine_identity_components_alone_changes_the_key(
        _component, change, index) -> None:
    base = decode_one(COVER, [entry()])
    before = fact_key(base)
    assert len(before) == 9 and fact_key(replace(base)) == before
    assert differing(before, fact_key(replace(base, **change))) == [index]


PAYLOAD_CHANGES = [
    ({"cik": 2}, "cik", 0), ({"taxonomy": "us-gaap"}, "concept", 1),
    ({"tag": "SyntheticTagForIdentityTest"}, "concept", 2),
    ({"end": "2023-06-29"}, "period_end", 4), ({"start": "2023-01-01"}, "period_start", 5),
    ({"filed": "2023-08-01"}, "filed_date", 6), ({"accn": "synthetic-b"}, "accession", 7),
    ({"form": "10-K"}, "form", 8)]


@pytest.mark.parametrize(("changes", "field", "index"), PAYLOAD_CHANGES,
                         ids=[list(changes)[0] for changes, _, _ in PAYLOAD_CHANGES])
def test_each_payload_field_reaches_exactly_its_own_fact_field(
        changes, field, index) -> None:
    identity = {key: value for key, value in changes.items() if key in IDENTITY_KEYS}
    payload = document([entry(**{k: v for k, v in changes.items() if k not in identity})],
                       **identity)
    concept = f"{payload['taxonomy']}:{payload['tag']}"
    changed = decode(f"{payload['cik']:010d}", concept, payload)[0]
    base = decode_one(COVER, [entry()])
    assert [f.name for f in fields(base)
            if getattr(base, f.name) != getattr(changed, f.name)] == [field]
    assert differing(fact_key(base), fact_key(changed)) == [index]


def test_absent_period_start_is_none_and_cannot_collide_with_a_dated_fact() -> None:
    absent = decode_one(FORWARD, [entry()], unit="pure")
    dated = decode_one(FORWARD, [entry(start="2023-04-01")], unit="pure")
    assert absent.period_start is None
    assert (fact_key(absent)[5], fact_key(dated)[5]) == ("", "2023-04-01")
    assert fact_key(absent) != fact_key(dated)


@pytest.mark.parametrize(("concept", "right", "wrong"), [
    (COVER, "shares", "USD"), (FLOAT, "USD", "shares"), (FORWARD, "pure", "shares"),
    (REVERSE, "pure", "USD"), (COVER, "shares", None)],
    ids=["cover-usd", "float-shares", "forward-shares", "reverse-usd", "cover-no-unit"])
def test_wrong_or_missing_unit_yields_no_accepted_rows(concept, right, wrong) -> None:
    taxonomy, tag = concept.split(":", 1)

    def rows(unit):
        payload = document([entry(val=7)], taxonomy=taxonomy, tag=tag, unit=unit)
        return decode(SYNTHETIC_CIK, concept, payload)
    assert rows(wrong) == () and len(rows(right)) == 1


@pytest.mark.parametrize(("cik", "broken"), [
    (SYNTHETIC_CIK, {"taxonomy": "us-gaap"}), (SYNTHETIC_CIK, {"tag": "AnotherTag"}),
    (SYNTHETIC_CIK, {"cik": 2}), ("1", {}), ("0000000002", {}),
    *[(SYNTHETIC_CIK, {key: None}) for key in IDENTITY_KEYS]],
    ids=["taxonomy", "tag", "cik", "unpadded-cik", "other-cik", "no-cik", "no-taxonomy", "no-tag"])
def test_identity_mismatch_raises_the_typed_parse_error(cik, broken) -> None:
    with pytest.raises(FactDecodeError):
        decode(cik, COVER, {**document([entry()]), **broken})


BASE = document([entry()])
MALFORMED = {
    **{f"no-{key}": document([without(key)]) for key in ("val", "end", "filed", "accn", "form")},
    **{f"val-{name}": document([entry(val=value)])
       for name, value in (("text", "abc"), ("null", None), ("object", {"n": 1}), ("bool", True))},
    "end-impossible-day": document([entry(end="2023-02-30")]),
    "end-text": document([entry(end="yesterday")]), "end-number": document([entry(end=20230630)]),
    "end-null": document([entry(end=None)]), "filed-empty": document([entry(filed="")]),
    "start-text": document([entry(start="yesterday")]), "row-is-text": document(["a fact"]),
    "row-is-null": document([None]), "row-is-number": document([7]),
    "row-is-list": document([["accn"]]),
    "no-units": {key: value for key, value in BASE.items() if key != "units"},
    "unit-is-null": {**BASE, "units": {"shares": None}},
    "unit-is-number": {**BASE, "units": {"shares": 3}},
    "unit-is-text": {**BASE, "units": {"shares": "accn"}},
    "unit-is-object": {**BASE, "units": {"shares": {"accn": "synthetic-a"}}}}


@pytest.mark.parametrize("payload", MALFORMED.values(), ids=list(MALFORMED))
def test_malformed_200_raises_the_typed_parse_error(payload) -> None:
    with pytest.raises(FactDecodeError) as excinfo:
        decode(SYNTHETIC_CIK, COVER, payload)
    assert excinfo.value.__cause__ is not None


NONFINITE = [document([entry(val=value)]) for value in ("NaN", "Infinity", "-Infinity")] + [
    json.loads(json.dumps(document([entry()])).replace('"val": 100', f'"val": {numeral}'))
    for numeral in ("NaN", "Infinity", "-Infinity", "1e400")]


@pytest.mark.parametrize("payload", NONFINITE, ids=[
    "text-NaN", "text-Infinity", "text-neg-Infinity",
    "body-NaN", "body-Infinity", "body-neg-Infinity", "body-1e400"])
def test_nonfinite_number_raises_the_typed_parse_error(payload) -> None:
    with pytest.raises(FactDecodeError):
        decode(SYNTHETIC_CIK, COVER, payload)


@pytest.mark.parametrize(("value", "expected"), [
    (1, D(1)), (0, D(0)), (0.5, D("0.5")), (-3, D(-3)), ("0.05", D("0.05")),
    (D("4.495"), D("4.495")), (2 ** 53 + 1, D(2 ** 53 + 1))], ids=repr)
def test_values_pass_unchanged_for_the_derivation_to_flag(value, expected) -> None:
    assert decode_one(COVER, [entry(val=value)]).value == expected


def test_absent_optional_fields_stay_unknown_not_zero() -> None:
    bare = decode_one(COVER, [without("fy", "fp")])
    nulled = decode_one(COVER, [entry(fy=None, fp=None)])
    assert (bare.fiscal_year, bare.fiscal_period, bare.period_start) == (None, None, None)
    assert (nulled.fiscal_year, nulled.fiscal_period) == (None, None)


def test_frame_is_neither_part_of_the_key_nor_of_the_fact() -> None:
    plain, framed, reframed = decode(SYNTHETIC_CIK, COVER, document(
        [entry(), entry(frame="CY2023Q2I"), entry(frame="CY2023Q3I")]))
    assert fact_key(plain) == fact_key(framed) == fact_key(reframed)
    assert plain == framed == reframed and "frame" not in {f.name for f in fields(plain)}


def test_recorded_404_is_classified_before_this_decoder() -> None:
    responses = json.loads((ROOT / "responses.json").read_text())["responses"]
    assert len(responses) == 4 and {r["http_status"] for r in responses} == {404}
    for response in responses:
        body = (ROOT / response["fixture"]).read_bytes()
        assert hashlib.sha256(body).hexdigest() == response["body_sha256"]
        with pytest.raises(ValueError):
            json.loads(body)
    assert list(inspect.signature(decode).parameters) == ["cik", "concept", "payload"]


def test_fixture_provenance_is_verified_by_hash_not_by_issuer_alias() -> None:
    provenance = json.loads((ROOT / "provenance.json").read_text())["fixtures"]
    names = [item["fixture"] for item in provenance]
    assert len(set(names)) == len(names)
    assert set(names) == {p.name for p in ROOT.iterdir()
                          if p.is_file()} - {"provenance.json", "responses.json"} - SYNTHETIC_FILES
    responses = {r["fixture"]: r
                 for r in json.loads((ROOT / "responses.json").read_text())["responses"]}
    for item in provenance:
        assert item["synthetic"] is False
        assert len(item["original_sha256"]) == 64 and set(item["original_sha256"]) <= HEX_DIGITS
        assert item["reduced_sha256"] == hashlib.sha256(
            (ROOT / item["fixture"]).read_bytes()).hexdigest()
        if item["kind"] == "companyconcept":
            payload = json.loads((ROOT / item["fixture"]).read_text(), parse_float=D)
            assert f"{payload['cik']:010d}" == item["cik"]
            rows = [row for unit in payload["units"].values() for row in unit]
            assert [(row["accn"], row["end"]) for row in rows] == [
                (s["accn"], s["end"]) for s in item["selected"]]
            assert item["original_sha256"] != item["reduced_sha256"]
        elif item["kind"] == "http_404_body":
            assert item["original_sha256"] == item["reduced_sha256"]
            assert responses[item["fixture"]]["body_sha256"] == item["reduced_sha256"]
            assert responses[item["fixture"]]["http_status"] == 404
        else:
            assert item["kind"] == "evidence_copy"
            assert item["original_sha256"] == item["reduced_sha256"]
    assert {item["kind"] for item in provenance} == {
        "companyconcept", "http_404_body", "evidence_copy"}


NAMED_FILINGS = [
    ("apple-2020-cover.json", "0000320193", COVER, [
        ("0000320193-20-000062", None, "2020-07-17", "2020-07-31", 4275634000),
        ("0000320193-20-000096", None, "2020-10-16", "2020-10-30", 17001802000)]),
    ("apple-split-reported-four-times.json", "0000320193", FORWARD, [
        ("0000320193-20-000096", None, "2020-08-28", "2020-10-30", 4),
        ("0000320193-21-000010", None, "2020-08-28", "2021-01-28", 4),
        ("0000320193-21-000056", None, "2020-08-28", "2021-04-29", 4),
        ("0000320193-21-000065", None, "2020-08-28", "2021-07-28", 4)]),
    ("imunon-2013-cover.json", "0000749647", COVER, [
        ("0001437749-13-010173", None, "2013-08-07", "2013-08-08", 61160961),
        ("0001437749-13-014406", None, "2013-11-11", "2013-11-12", 13604975),
        ("0001437749-14-004012", None, "2014-03-12", "2014-03-13", 17215475)]),
    ("imunon-2013-inverted-late-tag.json", "0000749647", FORWARD, [
        ("0001437749-14-004012", "2013-10-26", "2013-10-28", "2014-03-13", D("4.5"))]),
    ("imunon-implausible-one.json", "0000749647", COVER, [
        ("0000749647-11-000113", None, "2011-06-30", "2011-08-09", 1),
        ("0000749647-11-000142", None, "2011-11-09", "2011-11-10", 26689725)])]


@pytest.mark.parametrize(("fixture", "cik", "concept", "filings"), NAMED_FILINGS,
                         ids=[named[0] for named in NAMED_FILINGS])
def test_recorded_fixture_decodes_to_exactly_the_named_filings(
        fixture, cik, concept, filings) -> None:
    facts = decode(cik, concept, json.loads((ROOT / fixture).read_text(), parse_float=D))
    assert isinstance(facts, tuple)
    assert [(f.accession, f.period_start, f.period_end, f.filed_date, f.value) for f in facts] == [
        (accn, date.fromisoformat(start) if start else None, date.fromisoformat(end),
         date.fromisoformat(filed), value) for accn, start, end, filed, value in filings]
    assert {f.cik for f in facts} == {cik} and {f.concept for f in facts} == {concept}


def test_decoder_module_imports_nothing_beyond_its_three_type_modules() -> None:
    tree = ast.parse(inspect.getsource(eqi.share_facts))
    imported = {alias.name.split(".")[0] for node in ast.walk(tree)
                if isinstance(node, ast.Import) for alias in node.names}
    imported |= {node.module.split(".")[0] for node in ast.walk(tree)
                 if isinstance(node, ast.ImportFrom) and node.module}
    assert imported == {"dataclasses", "datetime", "decimal"}


def test_share_case_helpers_agree_with_the_decoder() -> None:
    decoded = decode_one(COVER, [entry(end="2023-01-01", val="100", accn="synthetic-a", fy=2023,
                                      fp="FY", form="10-K", filed="2023-01-02")])
    assert fact() == decoded and fact_key(fact()) == fact_key(decoded)
    first, second, split = pair(2, tag=4)
    assert (first, second.value, second.period_end, second.filed_date, second.accession) == (
        fact(), D("200"), date(2024, 1, 1), date(2024, 1, 3), "synthetic-b")
    assert (split.concept, split.value, split.unit, split.period_end, split.period_start) == (
        FORWARD, D("4"), "pure", date(2023, 7, 1), None)
    reverse = pair(2, tag="0.5", reverse=True)[2]
    assert (reverse.concept, reverse.value) == (REVERSE, D("0.5"))
    for concept in (*CONCEPTS, RATIO2):
        built = fact(concept)
        decoded = decode_one(concept, [entry(end="2023-01-01", accn="synthetic-a", fy=2023,
                                            fp="FY", form="10-K", filed="2023-01-02")],
                            unit=built.unit)
        assert decoded == built and fact_key(decoded) == fact_key(built)
