from __future__ import annotations

import json
from pathlib import Path

import pytest

from eqi.cache import CacheStore
from eqi.dilution_schema import DilutionSchema
from eqi.issuer_state_hydration import run_issuer_state_hydration
from eqi.scoring_shadow import run_scoring_shadow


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

        report = run_issuer_state_hydration(schema=schema, ciks=["0000123456"])

        assert report.selected_ciks == ["0000123456"]
        current = schema.get_latest_issuer_state("0000123456")
        assert current is not None
        assert current["shares_outstanding"] == 200.0
        assert current["shares_authorized"] == 300.0
        provenance = json.loads(str(current["hydration_provenance_json"] or "{}"))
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

        first = run_issuer_state_hydration(schema=schema, ciks=["0000123456"])
        first_state = schema.get_latest_issuer_state("0000123456")
        assert first_state is not None
        first_state_id = int(first_state["state_id"])
        assert first_state["cash_on_hand"] == 500.0
        assert first_state["burn_rate"] == 50.0
        assert first_state["shares_outstanding"] == 210.0

        second = run_issuer_state_hydration(schema=schema, ciks=["0000123456"])
        second_state = schema.get_latest_issuer_state("0000123456")
        assert second_state is not None
        assert int(second_state["state_id"]) == first_state_id
        assert first.results[0].action == "inserted_or_updated"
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

        run_issuer_state_hydration(schema=schema, accessions=["0001111111-26-000004"])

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

        run_issuer_state_hydration(schema=schema, accessions=["0001111111-26-000040"])

        after = run_scoring_shadow(schema=schema, ciks=["0000123456"], max_ciks=1)
        assert "shares_outstanding_missing" not in after.results[0].missing_inputs
        assert "cash_need_inputs_missing" in after.results[0].missing_inputs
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

        run_issuer_state_hydration(schema=schema, ciks=["0000123456"])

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

        run_issuer_state_hydration(schema=schema, ciks=["0000123456"])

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

        run_issuer_state_hydration(schema=schema, ciks=["0000123456"])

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
