import json
from decimal import Decimal
from pathlib import Path

from eqi.sec_client import AUTHORIZED_TAGS, OUTSTANDING_TAGS, pick_hq_country, select_latest_fact

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name: str):
    return json.loads((FIXTURES / name).read_text())


def test_select_latest_outstanding_prefers_most_recent_tag():
    facts = load_fixture("companyfacts_sample.json")
    fact = select_latest_fact(facts, OUTSTANDING_TAGS)
    assert fact is not None
    assert fact.value == 130
    assert fact.as_of == "2023-12-31"
    assert f"{fact.namespace}:{fact.tag}" == "us-gaap:CommonStockSharesOutstanding"


def test_select_latest_authorized_skips_non_numeric():
    facts = load_fixture("companyfacts_sample.json")
    fact = select_latest_fact(facts, AUTHORIZED_TAGS)
    assert fact is not None
    assert fact.value == 500
    assert fact.as_of == "2023-12-31"


def test_select_latest_fact_accepts_decimal_transport_values():
    facts = json.loads(
        (FIXTURES / "companyfacts_sample.json").read_text(),
        parse_float=Decimal,
        parse_int=Decimal,
    )

    fact = select_latest_fact(facts, OUTSTANDING_TAGS)

    assert fact is not None
    assert fact.value == 130


def test_pick_hq_country_from_submissions():
    submissions = load_fixture("submissions_sample.json")
    assert pick_hq_country(submissions) == "United States"
