from pathlib import Path

import pytest

from eqi.xbrl_parser import XBRLParser


def test_parse_empty_file(tmp_path: Path) -> None:
    parser = XBRLParser()
    result = parser.parse_facts(tmp_path / "nonexistent.xbrl")
    assert result == {}


def test_parse_value_parsing() -> None:
    parser = XBRLParser()
    assert parser._parse_value("1,234,567") == 1234567.0
    assert parser._parse_value("$1,234.56") == 1234.56
    assert parser._parse_value("-123.45") == -123.45
    assert parser._parse_value(None) is None
    assert parser._parse_value("") is None
    assert parser._parse_value("N/A") is None


def test_calculate_metrics_with_data() -> None:
    parser = XBRLParser()
    facts = {
        "cash": 1000000.0,
        "operating_cash_flow": -300000.0,
        "net_income": None,
    }
    result = parser._calculate_metrics(facts)
    assert result["burn_rate"] == 100000.0
    assert result["runway_months"] == 10.0


def test_calculate_metrics_with_net_income_proxy() -> None:
    parser = XBRLParser()
    facts = {
        "cash": 500000.0,
        "operating_cash_flow": None,
        "net_income": -150000.0,
    }
    result = parser._calculate_metrics(facts)
    assert result["burn_rate"] == 50000.0
    assert result["runway_months"] == 10.0


def test_calculate_metrics_no_burn() -> None:
    parser = XBRLParser()
    facts = {
        "cash": 1000000.0,
        "operating_cash_flow": 50000.0,
        "net_income": None,
    }
    result = parser._calculate_metrics(facts)
    assert result["burn_rate"] is None
    assert result["runway_months"] is None


def test_cash_need_score_mapping() -> None:
    parser = XBRLParser()
    assert parser.cash_need_score({"runway_months": 3.0}) == "High"
    assert parser.cash_need_score({"runway_months": 9.0}) == "Medium"
    assert parser.cash_need_score({"runway_months": 18.0}) == "Low"
    assert parser.cash_need_score({"runway_months": 30.0}) == "Unknown"
    assert parser.cash_need_score({"runway_months": None}) == "Unknown"


def test_extract_contexts() -> None:
    parser = XBRLParser()
    xml = """<?xml version="1.0"?>
    <xbrl xmlns="http://www.xbrl.org/2003/instance">
        <context id="ctx-1">
            <period>
                <instant>2026-03-31</instant>
            </period>
        </context>
        <context id="ctx-2">
            <period>
                <startDate>2026-01-01</startDate>
                <endDate>2026-03-31</endDate>
            </period>
        </context>
    </xbrl>"""
    import xml.etree.ElementTree as ET
    root = ET.fromstring(xml)
    nsmap = {"xbrli": "http://www.xbrl.org/2003/instance"}
    contexts = parser._extract_contexts(root, nsmap)
    assert "ctx-1" in contexts
    assert contexts["ctx-1"]["instant"] == "2026-03-31"
    assert "ctx-2" in contexts
    assert contexts["ctx-2"]["start_date"] == "2026-01-01"
    assert contexts["ctx-2"]["end_date"] == "2026-03-31"
