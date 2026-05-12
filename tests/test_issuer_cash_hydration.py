from __future__ import annotations

from eqi.issuer_cash_hydration import hydrate_cash_burn_for_cik


class _FakeSecClient:
    def __init__(self, payload: dict[str, object]) -> None:
        self._payload = payload

    def fetch_json(self, _url: str) -> dict[str, object]:
        return self._payload


def _facts(*, cash: dict[str, list[dict[str, object]]], ocf: list[dict[str, object]]) -> dict[str, object]:
    return {
        "facts": {
            "us-gaap": {
                "CashAndCashEquivalentsAtCarryingValue": {"units": cash.get("pure", {})},
                "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents": {"units": cash.get("restricted", {})},
                "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": ocf}},
            }
        }
    }


def test_selects_latest_cash_fact_and_normalizes_annual_burn() -> None:
    payload = _facts(
        cash={
            "pure": {
                "USD": [
                    {"val": 3000.0, "end": "2025-12-31", "filed": "2026-03-01", "accn": "A", "form": "10-K"},
                    {"val": 3707.0, "end": "2026-12-31", "filed": "2027-03-01", "accn": "B", "form": "10-K"},
                ]
            }
        },
        ocf=[{"val": -16118.0, "start": "2025-01-01", "end": "2025-12-31", "filed": "2026-03-27", "accn": "X", "form": "10-K"}],
    )
    hydrated = hydrate_cash_burn_for_cik(sec_client=_FakeSecClient(payload), cik="0001591956")
    assert hydrated is not None
    assert hydrated.cash_fact.value == 3707.0
    assert hydrated.cash_fact.accession == "B"
    assert hydrated.burn_rate > 1300 and hydrated.burn_rate < 1400


def test_positive_ocf_is_no_burn() -> None:
    payload = _facts(
        cash={"pure": {"USD": [{"val": 87054.0, "end": "2026-03-31", "filed": "2026-05-07", "accn": "A", "form": "10-Q"}]}},
        ocf=[{"val": 12086.0, "start": "2026-01-01", "end": "2026-03-31", "filed": "2026-05-07", "accn": "A", "form": "10-Q"}],
    )
    hydrated = hydrate_cash_burn_for_cik(sec_client=_FakeSecClient(payload), cik="0001692376")
    assert hydrated is not None
    assert hydrated.burn_rate == 0.0
    assert hydrated.runway_months is None


def test_accepts_restricted_cash_only_when_pure_cash_missing() -> None:
    payload = _facts(
        cash={
            "pure": {"USD": []},
            "restricted": {
                "USD": [
                    {
                        "val": 21358.0,
                        "end": "2026-03-31",
                        "filed": "2026-05-07",
                        "accn": "0001213900-26-053338",
                        "form": "10-Q",
                        "frame": "CY2026Q1I",
                    }
                ]
            },
        },
        ocf=[{"val": -3403.0, "start": "2026-01-01", "end": "2026-03-31", "filed": "2026-05-07", "accn": "0001213900-26-053338", "form": "10-Q"}],
    )
    hydrated = hydrate_cash_burn_for_cik(sec_client=_FakeSecClient(payload), cik="0001711754")
    assert hydrated is not None
    assert hydrated.cash_fact.taxonomy_tag == "us-gaap:CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"


def test_selects_newer_restricted_cash_over_older_pure_cash() -> None:
    payload = _facts(
        cash={
            "pure": {
                "USD": [
                    {"val": 24751.0, "end": "2025-12-31", "filed": "2026-03-30", "accn": "0001213900-26-036370", "form": "10-K"}
                ]
            },
            "restricted": {
                "USD": [
                    {"val": 21358.0, "end": "2026-03-31", "filed": "2026-05-07", "accn": "0001213900-26-053338", "form": "10-Q"}
                ]
            },
        },
        ocf=[{"val": -3403.0, "start": "2026-01-01", "end": "2026-03-31", "filed": "2026-05-07", "accn": "0001213900-26-053338", "form": "10-Q"}],
    )
    hydrated = hydrate_cash_burn_for_cik(sec_client=_FakeSecClient(payload), cik="0001711754")
    assert hydrated is not None
    assert hydrated.cash_fact.taxonomy_tag == "us-gaap:CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"
    assert hydrated.cash_fact.end == "2026-03-31"


def test_prefers_pure_cash_when_same_latest_period_exists() -> None:
    payload = _facts(
        cash={
            "pure": {
                "USD": [
                    {"val": 100.0, "end": "2026-03-31", "filed": "2026-05-07", "accn": "P", "form": "10-Q"}
                ]
            },
            "restricted": {
                "USD": [
                    {"val": 110.0, "end": "2026-03-31", "filed": "2026-05-07", "accn": "R", "form": "10-Q"}
                ]
            },
        },
        ocf=[{"val": -50.0, "start": "2026-01-01", "end": "2026-03-31", "filed": "2026-05-07", "accn": "O", "form": "10-Q"}],
    )
    hydrated = hydrate_cash_burn_for_cik(sec_client=_FakeSecClient(payload), cik="0000000001")
    assert hydrated is not None
    assert hydrated.cash_fact.taxonomy_tag == "us-gaap:CashAndCashEquivalentsAtCarryingValue"
