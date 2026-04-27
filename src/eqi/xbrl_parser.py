from __future__ import annotations

import gzip
import logging
import re
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

LOGGER = logging.getLogger(__name__)

# US-GAAP taxonomy tags for cash/burn extraction
_CASH_TAGS = {
    "us-gaap:CashAndCashEquivalentsAtCarryingValue",
    "us-gaap:CashCashEquivalentsAndShortTermInvestments",
    "us-gaap:CashAndCashEquivalents",
}

_OPERATING_CASH_FLOW_TAGS = {
    "us-gaap:NetCashProvidedByUsedInOperatingActivities",
    "us-gaap:CashAndCashEquivalentsPeriodIncreaseDecrease",
}

_NET_INCOME_TAGS = {
    "us-gaap:NetIncomeLoss",
    "us-gaap:ProfitLoss",
}

_PERIOD_RE = re.compile(r"([A-Z][a-z]{2}\s+\d{1,2},?\s+\d{4})\s*[-–]\s*([A-Z][a-z]{2}\s+\d{1,2},?\s+\d{4})" )


class XBRLParser:
    """Parse XBRL financial statements for cash/burn data."""

    def __init__(self) -> None:
        self.ns = {
            "xbrli": "http://www.xbrl.org/2003/instance",
            "link": "http://www.xbrl.org/2003/linkbase",
        }

    def parse_facts(self, xbrl_path: str | Path) -> dict[str, Any]:
        """Extract cash/burn facts from XBRL instance document."""
        path = Path(xbrl_path)
        if not path.exists():
            return {}

        raw = path.read_bytes()
        if path.suffix == ".gz":
            raw = gzip.decompress(raw)

        try:
            root = ET.fromstring(raw)
        except ET.ParseError as exc:
            LOGGER.warning("XBRL parse error: %s", exc)
            return {}

        # Build namespace map from root
        nsmap = {"xbrli": "http://www.xbrl.org/2003/instance"}
        for key, value in root.attrib.items():
            if key.startswith("{"):
                continue
            if key.startswith("xmlns:"):
                nsmap[key[6:]] = value

        facts: dict[str, Any] = {
            "cash": None,
            "operating_cash_flow": None,
            "net_income": None,
            "period_start": None,
            "period_end": None,
            "fiscal_year": None,
            "fiscal_period": None,
        }

        # Extract context periods
        contexts = self._extract_contexts(root, nsmap)

        # Find facts
        for elem in root.iter():
            tag = elem.tag
            if tag.startswith("{"):
                tag = tag.split("}", 1)[1]
            tag_full = tag
            if ":" not in tag:
                # Try to resolve namespace
                for prefix, uri in nsmap.items():
                    if uri in elem.tag:
                        tag_full = f"{prefix}:{tag}"
                        break

            context_ref = elem.get("contextRef")
            value = self._parse_value(elem.text)
            if value is None:
                continue

            # Match cash tags
            if any(ct in tag_full for ct in _CASH_TAGS):
                period = contexts.get(context_ref, {}) if context_ref is not None else {}
                if period.get("instant") or period.get("end_date"):
                    facts["cash"] = value
                    facts["period_end"] = period.get("instant") or period.get("end_date")

            # Match operating cash flow
            if any(ct in tag_full for ct in _OPERATING_CASH_FLOW_TAGS):
                facts["operating_cash_flow"] = value

            # Match net income
            if any(ct in tag_full for ct in _NET_INCOME_TAGS):
                facts["net_income"] = value

        # Calculate burn rate and runway
        facts = self._calculate_metrics(facts)
        return facts

    def _extract_contexts(self, root: ET.Element, nsmap: dict[str, str]) -> dict[str, dict[str, str]]:
        """Extract context periods from XBRL."""
        contexts: dict[str, dict[str, str]] = {}
        xbrli_ns = nsmap.get("xbrli", "http://www.xbrl.org/2003/instance")

        for ctx in root.iter(f"{{{xbrli_ns}}}context"):
            ctx_id = ctx.get("id")
            if not ctx_id:
                continue

            period = {}
            for p in ctx.iter(f"{{{xbrli_ns}}}period"):
                for start in p.iter(f"{{{xbrli_ns}}}startDate"):
                    period["start_date"] = start.text
                for end in p.iter(f"{{{xbrli_ns}}}endDate"):
                    period["end_date"] = end.text
                for instant in p.iter(f"{{{xbrli_ns}}}instant"):
                    period["instant"] = instant.text
            contexts[ctx_id] = period

        return contexts

    def _parse_value(self, text: str | None) -> float | None:
        """Parse numeric value from text."""
        if not text:
            return None
        text = text.strip().replace(",", "").replace("$", "")
        try:
            return float(text)
        except ValueError:
            return None

    def _calculate_metrics(self, facts: dict[str, Any]) -> dict[str, Any]:
        """Calculate burn rate and runway from parsed facts."""
        cash = facts.get("cash")
        ocf = facts.get("operating_cash_flow")
        net_income = facts.get("net_income")

        # Burn rate: negative of operating cash flow (if negative, company is burning)
        # Or use net income as proxy
        burn_rate = None
        if ocf is not None and ocf < 0:
            burn_rate = abs(ocf) / 3  # Quarterly → monthly
        elif net_income is not None and net_income < 0:
            burn_rate = abs(net_income) / 3

        facts["burn_rate"] = burn_rate

        # Runway: cash / monthly burn
        if cash is not None and burn_rate is not None and burn_rate > 0:
            facts["runway_months"] = cash / burn_rate
        else:
            facts["runway_months"] = None

        return facts

    def cash_need_score(self, facts: dict[str, Any]) -> str:
        """Map cash/runway to Cash Need sub-score rating."""
        runway = facts.get("runway_months")
        if runway is None:
            return "Unknown"
        if runway < 6:
            return "High"
        if runway < 12:
            return "Medium"
        if runway < 24:
            return "Low"
        return "Unknown"
