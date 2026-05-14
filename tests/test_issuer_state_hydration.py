from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from eqi.cache import CacheStore
from eqi.dilution_schema import DilutionSchema
from eqi.issuer_state_hydration import run_issuer_state_hydration
from eqi.scoring_shadow import run_scoring_shadow


class _FakeSecClient:
    def __init__(self, payloads: dict[str, dict[str, object]]) -> None:
        self._payloads = payloads

    def fetch_json(self, url: str) -> dict[str, object]:
        for cik, payload in self._payloads.items():
            if f"CIK{cik}.json" in url:
                return payload
        raise AssertionError(f"unexpected url: {url}")


class _RaisingSecClient:
    def fetch_json(self, _url: str) -> dict[str, object]:
        raise RuntimeError("sec fetch failed")


class _StatusErrorSecClient:
    def __init__(self, status_code: int) -> None:
        self._status_code = status_code

    def fetch_json(self, _url: str) -> dict[str, object]:
        request = httpx.Request("GET", "https://data.sec.gov/api/xbrl/companyfacts/CIK0000000000.json")
        response = httpx.Response(self._status_code, request=request)
        raise httpx.HTTPStatusError("sec status error", request=request, response=response)


class _MixedSecClient:
    def __init__(self, outcomes: dict[str, dict[str, object] | int]) -> None:
        self._outcomes = outcomes

    def fetch_json(self, url: str) -> dict[str, object]:
        for cik, outcome in self._outcomes.items():
            if f"CIK{cik}.json" not in url:
                continue
            if isinstance(outcome, int):
                request = httpx.Request("GET", url)
                response = httpx.Response(outcome, request=request)
                raise httpx.HTTPStatusError("sec status error", request=request, response=response)
            return outcome
        raise AssertionError(f"unexpected url: {url}")


def _facts_payload(
    *,
    cash_entries: list[dict[str, object]] | None = None,
    ocf_entries: list[dict[str, object]],
    restricted_cash_entries: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    pure = cash_entries or []
    restricted = restricted_cash_entries if restricted_cash_entries is not None else pure
    return {
        "facts": {
            "us-gaap": {
                "CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": pure}},
                "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents": {"units": {"USD": restricted}},
                "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": ocf_entries}},
            }
        }
    }

def _stores(tmp_path: Path) -> tuple[CacheStore, DilutionSchema]:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    return cache, schema


def _score_count(schema: DilutionSchema) -> int:
    row = schema._conn.execute("SELECT COUNT(*) AS cnt FROM dilution_scores").fetchone()
    return int(row["cnt"] or 0) if row else 0


def _insert_filing_event_with_shares(
    cache: CacheStore,
    *,
    accession: str,
    cik: str,
    ticker: str,
    filed_date: str,
    updated_at: str,
    shares_outstanding: float | None,
    shares_authorized: float | None,
    as_of_date: str | None,
    tag_used_outstanding: str | None,
    tag_used_authorized: str | None,
) -> None:
    cache.insert_filing_event(
        {
            "accession": accession,
            "cik": cik,
            "ticker": ticker,
            "form_type": "8-K",
            "filed_date": filed_date,
            "updated_at": updated_at,
            "index_url": f"https://example.com/{accession}",
            "company_name": f"{ticker} CORP",
            "title": accession,
        }
    )
    cache.update_filing_event_shares(
        accession,
        shares_outstanding=shares_outstanding,
        shares_authorized=shares_authorized,
        as_of_date=as_of_date,
        tag_used_outstanding=tag_used_outstanding,
        tag_used_authorized=tag_used_authorized,
    )


def test_hydration_requires_bounded_selection(tmp_path: Path) -> None:
    _cache, schema = _stores(tmp_path)
    try:
        with pytest.raises(ValueError, match="requires explicit ciks/accessions or a positive max_ciks"):
            run_issuer_state_hydration(schema=schema)
    finally:
        schema.close()
        _cache.close()


def test_hydration_selects_latest_share_fact_and_writes_issuer_state(tmp_path: Path) -> None:
    cache, schema = _stores(tmp_path)
    try:
        _insert_filing_event_with_shares(
            cache,
            accession="0001111111-26-000001",
            cik="0000123456",
            ticker="ACME",
            filed_date="2026-01-01",
            updated_at="2026-01-01T01:00:00Z",
            shares_outstanding=100.0,
            shares_authorized=150.0,
            as_of_date="2025-12-30",
            tag_used_outstanding="dei:EntityCommonStockSharesOutstanding",
            tag_used_authorized="us-gaap:CommonStockSharesAuthorized",
        )
        _insert_filing_event_with_shares(
            cache,
            accession="0001111111-26-000002",
            cik="0000123456",
            ticker="ACME",
            filed_date="2026-02-01",
            updated_at="2026-02-01T01:00:00Z",
            shares_outstanding=200.0,
            shares_authorized=300.0,
            as_of_date="2026-01-31",
            tag_used_outstanding="dei:EntityCommonStockSharesOutstanding",
            tag_used_authorized="us-gaap:CommonStockSharesAuthorized",
        )

        report = run_issuer_state_hydration(
            schema=schema,
            ciks=["0000123456"],
            sec_client=_FakeSecClient(
                {
                    "0000123456": _facts_payload(
                        cash_entries=[{"val": 1000.0, "end": "2026-01-31", "filed": "2026-02-01", "accn": "X", "form": "10-Q"}],
                        ocf_entries=[{"val": -100.0, "start": "2026-01-01", "end": "2026-01-31", "filed": "2026-02-01", "accn": "X", "form": "10-Q"}],
                    )
                }
            ),
        )

        assert report.selected_ciks == ["0000123456"]
        current = schema.get_latest_issuer_state("0000123456")
        assert current is not None
        assert current["shares_outstanding"] == 200.0
        assert current["shares_authorized"] == 300.0
        provenance = json.loads(str(current["hydration_provenance_json"] or "{}"))
        assert provenance["hydration_source"] == "issuer_state_hydration_v2"
        assert provenance["component_sources"]["cash_burn"] == "sec_companyfacts_v1"
        out_src = provenance["fields"]["shares_outstanding"]
        auth_src = provenance["fields"]["shares_authorized"]
        assert out_src["source_accession"] == "0001111111-26-000002"
        assert out_src["source_ticker"] == "ACME"
        assert out_src["source_tag"] == "dei:EntityCommonStockSharesOutstanding"
        assert auth_src["source_accession"] == "0001111111-26-000002"
    finally:
        schema.close()
        cache.close()


def test_hydration_is_idempotent_and_preserves_non_share_fields(tmp_path: Path) -> None:
    cache, schema = _stores(tmp_path)
    try:
        schema.insert_issuer_state(
            "0000123456",
            "ACME",
            {
                "cash_on_hand": 500.0,
                "burn_rate": 50.0,
            },
        )
        _insert_filing_event_with_shares(
            cache,
            accession="0001111111-26-000003",
            cik="0000123456",
            ticker="ACME",
            filed_date="2026-02-05",
            updated_at="2026-02-05T01:00:00Z",
            shares_outstanding=210.0,
            shares_authorized=330.0,
            as_of_date="2026-02-04",
            tag_used_outstanding="dei:EntityCommonStockSharesOutstanding",
            tag_used_authorized="us-gaap:CommonStockSharesAuthorized",
        )

        sec_client = _FakeSecClient(
            {
                "0000123456": _facts_payload(
                    cash_entries=[{"val": 500.0, "end": "2026-02-04", "filed": "2026-02-05", "accn": "A", "form": "10-Q"}],
                    ocf_entries=[{"val": -500.0, "start": "2026-01-01", "end": "2026-01-31", "filed": "2026-02-05", "accn": "A", "form": "10-Q"}],
                )
            }
        )

        first = run_issuer_state_hydration(schema=schema, ciks=["0000123456"], sec_client=sec_client)
        first_state = schema.get_latest_issuer_state("0000123456")
        assert first_state is not None
        first_state_id = int(first_state["state_id"])
        assert first_state["cash_on_hand"] == 500.0
        assert first_state["burn_rate"] is not None
        assert float(first_state["burn_rate"]) > 400.0
        assert first_state["shares_outstanding"] == 210.0

        second = run_issuer_state_hydration(schema=schema, ciks=["0000123456"], sec_client=sec_client)
        second_state = schema.get_latest_issuer_state("0000123456")
        assert second_state is not None
        assert int(second_state["state_id"]) == first_state_id
        assert first.results[0].action == "inserted_or_updated"
        assert first.results[0].cash_on_hand == 500.0
        assert first.results[0].burn_rate is not None
        assert first.results[0].cash_source_accession == "A"
        assert first.results[0].burn_source_accession == "A"
        assert second.results[0].action == "unchanged"

        rows = schema._conn.execute("SELECT COUNT(*) AS cnt FROM issuer_state WHERE cik = ?", ("0000123456",)).fetchone()
        assert rows is not None
        assert int(rows["cnt"] or 0) == 2
    finally:
        schema.close()
        cache.close()


def test_hydration_does_not_mutate_dilution_scores_and_clears_missing_outstanding(tmp_path: Path) -> None:
    cache, schema = _stores(tmp_path)
    try:
        schema.insert_issuer_state(
            "0000123456",
            "ACME",
            {
                "cash_on_hand": 100.0,
                "burn_rate": 10.0,
            },
        )
        schema.insert_offering(
            "0000123456",
            "ACME",
            "0001111111-26-700001",
            "S-1",
            "2026-01-01",
            "FILED",
            shares_offered=10.0,
        )
        _insert_filing_event_with_shares(
            cache,
            accession="0001111111-26-000004",
            cik="0000123456",
            ticker="ACME",
            filed_date="2026-02-10",
            updated_at="2026-02-10T01:00:00Z",
            shares_outstanding=400.0,
            shares_authorized=None,
            as_of_date="2026-02-09",
            tag_used_outstanding="dei:EntityCommonStockSharesOutstanding",
            tag_used_authorized=None,
        )

        before = run_scoring_shadow(schema=schema, ciks=["0000123456"], max_ciks=1)
        assert "shares_outstanding_missing" in before.results[0].missing_inputs
        before_scores = _score_count(schema)

        run_issuer_state_hydration(
            schema=schema,
            accessions=["0001111111-26-000004"],
            sec_client=_FakeSecClient(
                {
                    "0000123456": _facts_payload(
                        cash_entries=[{"val": 1000.0, "end": "2026-02-10", "filed": "2026-02-10", "accn": "A", "form": "10-Q"}],
                        ocf_entries=[{"val": -100.0, "start": "2026-01-01", "end": "2026-01-31", "filed": "2026-02-10", "accn": "A", "form": "10-Q"}],
                    )
                }
            ),
        )

        after = run_scoring_shadow(schema=schema, ciks=["0000123456"], max_ciks=1)
        assert "shares_outstanding_missing" not in after.results[0].missing_inputs
        assert _score_count(schema) == before_scores
    finally:
        schema.close()
        cache.close()


def test_hydration_clears_outstanding_but_scoring_shadow_stays_stopped_for_other_required_gaps(tmp_path: Path) -> None:
    cache, schema = _stores(tmp_path)
    try:
        schema.insert_issuer_state(
            "0000123456",
            "ACME",
            {
                "shares_outstanding": None,
            },
        )
        schema.insert_offering(
            "0000123456",
            "ACME",
            "0001111111-26-700010",
            "S-1",
            "2026-01-01",
            "FILED",
            shares_offered=None,
            gross_proceeds=None,
            price_per_share=None,
        )
        _insert_filing_event_with_shares(
            cache,
            accession="0001111111-26-000040",
            cik="0000123456",
            ticker="ACME",
            filed_date="2026-03-20",
            updated_at="2026-03-20T01:00:00Z",
            shares_outstanding=401.0,
            shares_authorized=None,
            as_of_date="2026-03-19",
            tag_used_outstanding="dei:EntityCommonStockSharesOutstanding",
            tag_used_authorized=None,
        )

        before = run_scoring_shadow(schema=schema, ciks=["0000123456"], max_ciks=1)
        assert "shares_outstanding_missing" in before.results[0].missing_inputs

        run_issuer_state_hydration(
            schema=schema,
            accessions=["0001111111-26-000040"],
            sec_client=_FakeSecClient(
                {
                    "0000123456": _facts_payload(
                        cash_entries=[{"val": 1200.0, "end": "2026-03-20", "filed": "2026-03-20", "accn": "A", "form": "10-Q"}],
                        ocf_entries=[{"val": -90.0, "start": "2026-03-01", "end": "2026-03-30", "filed": "2026-03-20", "accn": "A", "form": "10-Q"}],
                    )
                }
            ),
        )

        after = run_scoring_shadow(schema=schema, ciks=["0000123456"], max_ciks=1)
        assert "shares_outstanding_missing" not in after.results[0].missing_inputs
        assert "cash_need_inputs_missing" not in after.results[0].missing_inputs
        assert "offering_terms_missing" in after.results[0].missing_inputs
        assert after.stop_the_line is True
        stop_codes = {finding.code for finding in after.findings if finding.severity == "stop"}
        assert "required_inputs_missing" in stop_codes
    finally:
        schema.close()
        cache.close()


def test_hydration_preserves_existing_authorized_when_latest_row_has_outstanding_only(tmp_path: Path) -> None:
    cache, schema = _stores(tmp_path)
    try:
        schema.insert_issuer_state(
            "0000123456",
            "ACME",
            {
                "shares_authorized": 100_000_000.0,
            },
        )
        _insert_filing_event_with_shares(
            cache,
            accession="0001111111-26-000010",
            cik="0000123456",
            ticker="ACME",
            filed_date="2026-03-01",
            updated_at="2026-03-01T01:00:00Z",
            shares_outstanding=500.0,
            shares_authorized=None,
            as_of_date="2026-02-28",
            tag_used_outstanding="dei:EntityCommonStockSharesOutstanding",
            tag_used_authorized=None,
        )

        run_issuer_state_hydration(
            schema=schema,
            ciks=["0000123456"],
            sec_client=_FakeSecClient(
                {
                    "0000123456": _facts_payload(
                        cash_entries=[{"val": 1300.0, "end": "2026-03-01", "filed": "2026-03-01", "accn": "A", "form": "10-Q"}],
                        ocf_entries=[{"val": -62.0, "start": "2026-02-01", "end": "2026-02-28", "filed": "2026-03-01", "accn": "A", "form": "10-Q"}],
                    )
                }
            ),
        )

        current = schema.get_latest_issuer_state("0000123456")
        assert current is not None
        assert current["shares_outstanding"] == 500.0
        assert current["shares_authorized"] == 100_000_000.0
    finally:
        schema.close()
        cache.close()


def test_hydration_combines_fields_from_different_filing_event_rows_with_field_provenance(tmp_path: Path) -> None:
    cache, schema = _stores(tmp_path)
    try:
        _insert_filing_event_with_shares(
            cache,
            accession="0001111111-26-000020",
            cik="0000123456",
            ticker="ACME",
            filed_date="2026-03-01",
            updated_at="2026-03-01T01:00:00Z",
            shares_outstanding=None,
            shares_authorized=900.0,
            as_of_date="2026-02-27",
            tag_used_outstanding=None,
            tag_used_authorized="us-gaap:CommonStockSharesAuthorized",
        )
        _insert_filing_event_with_shares(
            cache,
            accession="0001111111-26-000021",
            cik="0000123456",
            ticker="ACME",
            filed_date="2026-03-02",
            updated_at="2026-03-02T01:00:00Z",
            shares_outstanding=800.0,
            shares_authorized=None,
            as_of_date="2026-03-01",
            tag_used_outstanding="dei:EntityCommonStockSharesOutstanding",
            tag_used_authorized=None,
        )

        run_issuer_state_hydration(
            schema=schema,
            ciks=["0000123456"],
            sec_client=_FakeSecClient(
                {
                    "0000123456": _facts_payload(
                        cash_entries=[{"val": 1400.0, "end": "2026-03-02", "filed": "2026-03-02", "accn": "A", "form": "10-Q"}],
                        ocf_entries=[{"val": -90.0, "start": "2026-02-01", "end": "2026-02-28", "filed": "2026-03-02", "accn": "A", "form": "10-Q"}],
                    )
                }
            ),
        )

        current = schema.get_latest_issuer_state("0000123456")
        assert current is not None
        assert current["shares_outstanding"] == 800.0
        assert current["shares_authorized"] == 900.0
        provenance = json.loads(str(current["hydration_provenance_json"] or "{}"))
        out_src = provenance["fields"]["shares_outstanding"]
        auth_src = provenance["fields"]["shares_authorized"]
        assert out_src["source_accession"] == "0001111111-26-000021"
        assert auth_src["source_accession"] == "0001111111-26-000020"
        assert out_src["source_tag"] == "dei:EntityCommonStockSharesOutstanding"
        assert auth_src["source_tag"] == "us-gaap:CommonStockSharesAuthorized"
    finally:
        schema.close()
        cache.close()


def test_hydration_preserves_existing_field_provenance_when_partial_source_update(tmp_path: Path) -> None:
    cache, schema = _stores(tmp_path)
    try:
        schema.insert_issuer_state(
            "0000123456",
            "ACME",
            {
                "shares_authorized": 100_000_000.0,
                "hydration_provenance_json": json.dumps(
                    {
                        "hydration_source": "filing_events_shares_v1",
                        "fields": {
                            "shares_outstanding": None,
                            "shares_authorized": {
                                "source_accession": "0001111111-25-999999",
                                "source_ticker": "ACME",
                                "source_value": 100000000.0,
                                "source_as_of_date": "2025-12-31",
                                "source_filed_date": "2026-01-02",
                                "source_updated_at": "2026-01-02T01:00:00Z",
                                "source_discovered_at": 1700000000,
                                "source_tag": "us-gaap:CommonStockSharesAuthorized",
                            },
                        },
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            },
        )
        _insert_filing_event_with_shares(
            cache,
            accession="0001111111-26-000030",
            cik="0000123456",
            ticker="ACME",
            filed_date="2026-03-15",
            updated_at="2026-03-15T01:00:00Z",
            shares_outstanding=700.0,
            shares_authorized=None,
            as_of_date="2026-03-14",
            tag_used_outstanding="dei:EntityCommonStockSharesOutstanding",
            tag_used_authorized=None,
        )

        run_issuer_state_hydration(
            schema=schema,
            ciks=["0000123456"],
            sec_client=_FakeSecClient(
                {
                    "0000123456": _facts_payload(
                        cash_entries=[{"val": 1500.0, "end": "2026-03-15", "filed": "2026-03-15", "accn": "A", "form": "10-Q"}],
                        ocf_entries=[{"val": -100.0, "start": "2026-03-01", "end": "2026-03-31", "filed": "2026-03-15", "accn": "A", "form": "10-Q"}],
                    )
                }
            ),
        )

        current = schema.get_latest_issuer_state("0000123456")
        assert current is not None
        assert current["shares_outstanding"] == 700.0
        assert current["shares_authorized"] == 100_000_000.0
        provenance = json.loads(str(current["hydration_provenance_json"] or "{}"))
        out_src = provenance["fields"]["shares_outstanding"]
        auth_src = provenance["fields"]["shares_authorized"]
        assert out_src["source_accession"] == "0001111111-26-000030"
        assert auth_src["source_accession"] == "0001111111-25-999999"
        assert auth_src["source_tag"] == "us-gaap:CommonStockSharesAuthorized"
    finally:
        schema.close()
        cache.close()


def test_hydration_clears_cash_need_missing_with_positive_ocf_no_burn(tmp_path: Path) -> None:
    cache, schema = _stores(tmp_path)
    try:
        schema.insert_issuer_state("0000123456", "ACME", {"shares_outstanding": 200.0})
        schema.insert_offering("0000123456", "ACME", "0001111111-26-700050", "S-1", "2026-01-01", "FILED", shares_offered=5.0)

        before = run_scoring_shadow(schema=schema, ciks=["0000123456"], max_ciks=1)
        assert "cash_need_inputs_missing" in before.results[0].missing_inputs
        before_scores = _score_count(schema)

        run_issuer_state_hydration(
            schema=schema,
            ciks=["0000123456"],
            sec_client=_FakeSecClient(
                {
                    "0000123456": _facts_payload(
                        cash_entries=[{"val": 87054000.0, "end": "2026-03-31", "filed": "2026-05-07", "accn": "0001193125-26-209674", "form": "10-Q", "fp": "Q1", "fy": 2026, "frame": "CY2026Q1I"}],
                        ocf_entries=[{"val": 12086000.0, "start": "2026-01-01", "end": "2026-03-31", "filed": "2026-05-07", "accn": "0001193125-26-209674", "form": "10-Q", "fp": "Q1", "fy": 2026, "frame": "CY2026Q1"}],
                    )
                }
            ),
        )

        after = run_scoring_shadow(schema=schema, ciks=["0000123456"], max_ciks=1)
        assert "cash_need_inputs_missing" not in after.results[0].missing_inputs
        current = schema.get_latest_issuer_state("0000123456")
        assert current is not None
        assert current["burn_rate"] == 0.0
        assert current["cash_on_hand"] == 87054000.0
        assert current["cash_runway_months"] is None
        assert _score_count(schema) == before_scores
    finally:
        schema.close()
        cache.close()


def test_hydration_uses_newer_restricted_cash_and_preserves_tag_provenance(tmp_path: Path) -> None:
    cache, schema = _stores(tmp_path)
    try:
        _insert_filing_event_with_shares(
            cache,
            accession="0001111111-26-000060",
            cik="0001711754",
            ticker="INMB",
            filed_date="2026-05-07",
            updated_at="2026-05-07T01:00:00Z",
            shares_outstanding=1000.0,
            shares_authorized=2000.0,
            as_of_date="2026-05-06",
            tag_used_outstanding="dei:EntityCommonStockSharesOutstanding",
            tag_used_authorized="us-gaap:CommonStockSharesAuthorized",
        )

        run_issuer_state_hydration(
            schema=schema,
            ciks=["0001711754"],
            sec_client=_FakeSecClient(
                {
                    "0001711754": _facts_payload(
                        cash_entries=[{"val": 24751000.0, "end": "2025-12-31", "filed": "2026-03-30", "accn": "0001213900-26-036370", "form": "10-K"}],
                        restricted_cash_entries=[{"val": 21358000.0, "end": "2026-03-31", "filed": "2026-05-07", "accn": "0001213900-26-053338", "form": "10-Q", "frame": "CY2026Q1I"}],
                        ocf_entries=[{"val": -3403000.0, "start": "2026-01-01", "end": "2026-03-31", "filed": "2026-05-07", "accn": "0001213900-26-053338", "form": "10-Q", "frame": "CY2026Q1"}],
                    )
                }
            ),
        )

        current = schema.get_latest_issuer_state("0001711754")
        assert current is not None
        assert current["cash_on_hand"] == 21358000.0
        provenance = json.loads(str(current["hydration_provenance_json"] or "{}"))
        assert provenance["fields"]["cash_on_hand"]["source_taxonomy_tag"] == "us-gaap:CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"
        assert provenance["fields"]["cash_on_hand"]["source_accession"] == "0001213900-26-053338"
    finally:
        schema.close()
        cache.close()


def test_hydration_clears_stale_cash_fields_when_companyfacts_missing(tmp_path: Path) -> None:
    cache, schema = _stores(tmp_path)
    try:
        schema.insert_issuer_state(
            "0000123999",
            "ACME",
            {
                "shares_outstanding": 123.0,
                "cash_on_hand": 9999.0,
                "burn_rate": 99.0,
                "cash_runway_months": 101.0,
            },
        )
        schema.insert_offering("0000123999", "ACME", "0001111111-26-700099", "S-1", "2026-01-01", "FILED", shares_offered=2.0)

        run_issuer_state_hydration(
            schema=schema,
            ciks=["0000123999"],
            sec_client=_FakeSecClient(
                {
                    "0000123999": {
                        "facts": {
                            "us-gaap": {
                                "CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": []}},
                                "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents": {"units": {"USD": []}},
                                "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": []}},
                            }
                        }
                    }
                }
            ),
        )

        current = schema.get_latest_issuer_state("0000123999")
        assert current is not None
        assert current["cash_on_hand"] is None
        assert current["burn_rate"] is None
        assert current["cash_runway_months"] is None
        provenance = json.loads(str(current["hydration_provenance_json"] or "{}"))
        assert provenance["fields"]["cash_on_hand"]["source_system"] == "sec_companyfacts"
        assert provenance["fields"]["cash_on_hand"]["source"] == "canonical_fact_missing"

        shadow = run_scoring_shadow(schema=schema, ciks=["0000123999"], max_ciks=1)
        assert "cash_need_inputs_missing" in shadow.results[0].missing_inputs
    finally:
        schema.close()
        cache.close()


def test_hydration_continues_when_one_cik_companyfacts_404s(tmp_path: Path) -> None:
    cache, schema = _stores(tmp_path)
    try:
        _insert_filing_event_with_shares(
            cache,
            accession="0001111111-26-000080",
            cik="0000123456",
            ticker="ACME",
            filed_date="2026-06-10",
            updated_at="2026-06-10T01:00:00Z",
            shares_outstanding=100.0,
            shares_authorized=200.0,
            as_of_date="2026-06-09",
            tag_used_outstanding="dei:EntityCommonStockSharesOutstanding",
            tag_used_authorized="us-gaap:CommonStockSharesAuthorized",
        )
        _insert_filing_event_with_shares(
            cache,
            accession="0001111111-26-000081",
            cik="0000654321",
            ticker="BETA",
            filed_date="2026-06-11",
            updated_at="2026-06-11T01:00:00Z",
            shares_outstanding=300.0,
            shares_authorized=400.0,
            as_of_date="2026-06-10",
            tag_used_outstanding="dei:EntityCommonStockSharesOutstanding",
            tag_used_authorized="us-gaap:CommonStockSharesAuthorized",
        )

        report = run_issuer_state_hydration(
            schema=schema,
            ciks=["0000123456", "0000654321"],
            sec_client=_MixedSecClient(
                {
                    "0000123456": 404,
                    "0000654321": _facts_payload(
                        cash_entries=[{"val": 2500.0, "end": "2026-06-10", "filed": "2026-06-11", "accn": "B", "form": "10-Q"}],
                        ocf_entries=[{"val": -125.0, "start": "2026-05-01", "end": "2026-05-31", "filed": "2026-06-11", "accn": "B", "form": "10-Q"}],
                    ),
                }
            ),
        )

        assert report.selected_ciks == ["0000123456", "0000654321"]
        first = schema.get_latest_issuer_state("0000123456")
        second = schema.get_latest_issuer_state("0000654321")
        assert first is not None
        assert first["cash_on_hand"] is None
        assert first["burn_rate"] is None
        assert first["cash_runway_months"] is None
        provenance = json.loads(str(first["hydration_provenance_json"] or "{}"))
        assert provenance["fields"]["cash_on_hand"]["source"] == "canonical_fact_missing"
        assert provenance["fields"]["burn_rate"]["source"] == "canonical_fact_missing"
        assert provenance["fields"]["cash_runway_months"]["source"] == "canonical_fact_missing"

        assert second is not None
        assert second["cash_on_hand"] == 2500.0
        assert second["burn_rate"] is not None
        assert second["cash_runway_months"] is not None
    finally:
        schema.close()
        cache.close()


def test_hydration_raises_when_companyfacts_fetch_fails(tmp_path: Path) -> None:
    cache, schema = _stores(tmp_path)
    try:
        _insert_filing_event_with_shares(
            cache,
            accession="0001111111-26-000070",
            cik="0000123456",
            ticker="ACME",
            filed_date="2026-06-01",
            updated_at="2026-06-01T01:00:00Z",
            shares_outstanding=100.0,
            shares_authorized=200.0,
            as_of_date="2026-05-31",
            tag_used_outstanding="dei:EntityCommonStockSharesOutstanding",
            tag_used_authorized="us-gaap:CommonStockSharesAuthorized",
        )

        with pytest.raises(RuntimeError, match="sec fetch failed"):
            run_issuer_state_hydration(schema=schema, ciks=["0000123456"], sec_client=_RaisingSecClient())
    finally:
        schema.close()
        cache.close()


def test_hydration_raises_when_companyfacts_returns_non_404_status(tmp_path: Path) -> None:
    cache, schema = _stores(tmp_path)
    try:
        _insert_filing_event_with_shares(
            cache,
            accession="0001111111-26-000090",
            cik="0000123456",
            ticker="ACME",
            filed_date="2026-06-15",
            updated_at="2026-06-15T01:00:00Z",
            shares_outstanding=100.0,
            shares_authorized=200.0,
            as_of_date="2026-06-14",
            tag_used_outstanding="dei:EntityCommonStockSharesOutstanding",
            tag_used_authorized="us-gaap:CommonStockSharesAuthorized",
        )

        with pytest.raises(httpx.HTTPStatusError, match="sec status error"):
            run_issuer_state_hydration(
                schema=schema,
                ciks=["0000123456"],
                sec_client=_StatusErrorSecClient(500),
            )
    finally:
        schema.close()
        cache.close()
