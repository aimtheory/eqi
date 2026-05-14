from __future__ import annotations

from pathlib import Path

import pytest

from eqi.cache import CacheStore
from eqi.dilution_schema import DilutionSchema
from eqi.dilution_scoring import DilutionScoringEngine
from eqi.scoring_shadow import ScoringShadowResult, run_scoring_shadow, validate_scoring_shadow


def _schema(tmp_path: Path) -> DilutionSchema:
    return DilutionSchema(str(tmp_path / "eqi.sqlite"))


def _seed_issuer(
    schema: DilutionSchema,
    *,
    cik: str = "0000123456",
    ticker: str = "ACME",
    shares_outstanding: float = 100.0,
    cash_on_hand: float = 1_000.0,
    burn_rate: float = 100.0,
) -> None:
    schema.insert_issuer_state(
        cik,
        ticker,
        {
            "shares_outstanding": shares_outstanding,
            "cash_on_hand": cash_on_hand,
            "burn_rate": burn_rate,
        },
    )


def _seed_offering(
    schema: DilutionSchema,
    *,
    cik: str = "0000123456",
    ticker: str = "ACME",
    accession: str = "0000000000-26-700001",
    form_type: str = "S-1",
    shares_offered: float = 1.0,
) -> None:
    schema.insert_offering(
        cik,
        ticker,
        accession,
        form_type,
        "2026-01-01",
        "FILED",
        shares_offered=shares_offered,
    )


def _score_count(schema: DilutionSchema) -> int:
    row = schema._conn.execute("SELECT COUNT(*) AS cnt FROM dilution_scores").fetchone()
    return int(row["cnt"] or 0) if row else 0


def _seed_dilution_score(
    schema: DilutionSchema,
    *,
    cik: str = "0000123456",
    ticker: str = "ACME",
    sub_scores: dict[str, object] | None = None,
    rating: str = "Low",
    score_version_id: str = "v1.0",
    weights_json: str = "{\"offering_ability\":1}",
    raw_inputs_json: str | None = None,
) -> int | None:
    return schema.insert_dilution_score(
        cik,
        ticker,
        sub_scores or {
            "offering_ability": 1.0,
            "dilution_pct": 1.0,
            "offering_frequency": 1.0,
            "cash_need": 1.0,
            "warrant_exercise_risk": 1.0,
        },
        rating,
        score_version_id,
        weights_json,
        raw_inputs_json,
    )


def test_candidate_dilution_rating_does_not_write_score_rows(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        _seed_issuer(schema)
        _seed_offering(schema)
        engine = DilutionScoringEngine(schema)

        candidate = engine.build_candidate_dilution_rating("0000123456", "ACME", "v1.0")

        assert candidate["score_id"] is None
        assert candidate["rating"] == "Low"
        assert _score_count(schema) == 0

        persisted = engine.compute_dilution_rating("0000123456", "ACME", "v1.0")
        assert persisted["score_id"] is not None
        assert _score_count(schema) == 1
    finally:
        schema.close()


def test_scoring_shadow_requires_positive_bound(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        with pytest.raises(ValueError, match="positive max_ciks"):
            run_scoring_shadow(schema=schema, ciks=["0000123456"])
    finally:
        schema.close()


def test_scoring_shadow_is_bounded_idempotent_and_non_mutating(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        _seed_issuer(schema)
        _seed_offering(schema, shares_offered=10.0)
        baseline = DilutionScoringEngine(schema).compute_dilution_rating("0000123456", "ACME", "v1.0")
        assert baseline["score_id"] is not None
        before_count = _score_count(schema)

        report = run_scoring_shadow(schema=schema, ciks=["0000123456"], max_ciks=1)

        assert report.mode == "bounded_candidate_scoring_shadow"
        assert report.before_score_rows == before_count
        assert report.after_score_rows == before_count
        assert report.selected_ciks == ["0000123456"]
        assert report.results[0].previous is not None
        assert report.results[0].candidate["rating"] in {"High", "Medium", "Low", "Unknown"}
        assert report.rerun_fingerprints == {"0000123456": report.results[0].functional_fingerprint}
        assert not any(finding.code == "unexpected_score_write" for finding in report.findings)
        assert _score_count(schema) == before_count
    finally:
        schema.close()


def test_scoring_shadow_does_not_call_heavy_candidate_builder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    schema = _schema(tmp_path)
    try:
        _seed_issuer(schema)
        _seed_offering(schema, shares_offered=10.0)

        def fail_if_called(*args: object, **kwargs: object) -> dict[str, object]:
            raise AssertionError("scoring-shadow must not call build_candidate_dilution_rating")

        monkeypatch.setattr(DilutionScoringEngine, "build_candidate_dilution_rating", fail_if_called)

        report = run_scoring_shadow(schema=schema, ciks=["0000123456"], max_ciks=1)

        assert report.selected_ciks == ["0000123456"]
        assert report.results[0].candidate["rating"] in {"High", "Medium", "Low", "Unknown"}
    finally:
        schema.close()


def test_scoring_shadow_accession_selection_uses_cache_and_bound(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    try:
        accession = "0000000000-26-700002"
        cache.insert_filing_event(
            {
                "accession": accession,
                "cik": "0000123456",
                "ticker": "ACME",
                "form_type": "S-1",
                "filed_date": "2026-01-01",
                "updated_at": "2026-01-01T12:00:00Z",
                "index_url": "https://example.com/acme-s1",
                "company_name": "ACME CORP",
                "title": "S-1 Registration Statement",
            }
        )
        _seed_issuer(schema)
        _seed_offering(schema, accession=accession)

        report = run_scoring_shadow(schema=schema, cache=cache, accessions=[accession], max_ciks=1)

        assert report.selection["explicit_accessions"] is True
        assert report.selected_ciks == ["0000123456"]
        assert report.after_score_rows == report.before_score_rows
    finally:
        schema.close()
        cache.close()


def test_scoring_shadow_stops_on_unknown_to_low_candidate(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        _seed_issuer(schema)
        _seed_offering(schema, shares_offered=1.0)

        report = run_scoring_shadow(schema=schema, ciks=["0000123456"], max_ciks=1)

        assert report.results[0].rating_transition == "Unknown->Low"
        codes = {finding.code for finding in report.findings if finding.severity == "stop"}
        assert "unknown_to_low_transition" in codes
        assert report.stop_the_line is True
        assert _score_count(schema) == 0
    finally:
        schema.close()


def test_scoring_shadow_stops_on_required_missing_inputs(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        report = run_scoring_shadow(schema=schema, ciks=["0000123456"], max_ciks=1)

        codes = {finding.code for finding in report.findings if finding.severity == "stop"}
        assert "required_inputs_missing" in codes
        assert set(report.results[0].missing_inputs) >= {"issuer_state_missing", "no_financing_state"}
    finally:
        schema.close()


def test_scoring_shadow_keeps_stop_line_when_outstanding_present_but_terms_missing(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        schema.insert_issuer_state(
            "0000123456",
            "ACME",
            {
                "shares_outstanding": 250.0,
            },
        )
        schema.insert_offering(
            "0000123456",
            "ACME",
            "0000000000-26-700003",
            "S-1",
            "2026-01-01",
            "FILED",
            shares_offered=None,
            gross_proceeds=None,
            price_per_share=None,
        )

        report = run_scoring_shadow(schema=schema, ciks=["0000123456"], max_ciks=1)

        assert "shares_outstanding_missing" not in report.results[0].missing_inputs
        assert "cash_need_inputs_missing" in report.results[0].missing_inputs
        assert "offering_terms_missing" in report.results[0].missing_inputs
        required = [finding for finding in report.findings if finding.code == "required_inputs_missing"]
        assert required
        assert required[0].severity == "stop"
        assert report.stop_the_line is True
    finally:
        schema.close()


def test_scoring_shadow_accepts_principal_only_convertible_without_fabricated_price(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        _seed_issuer(schema)
        schema.insert_convertible(
            "0000123456",
            "ACME",
            "0000000000-26-700004",
            "2026-01-01",
            principal_amount=615_000.0,
            conversion_price=None,
            conversion_ratio=None,
            maturity_date=None,
            extracted_facts_json='{"convertible_principal":615000,"conversion_terms":"formula/floor terms not deterministically numeric"}',
        )

        report = run_scoring_shadow(schema=schema, ciks=["0000123456"], max_ciks=1)

        assert "convertible_conversion_price_missing" not in report.results[0].missing_inputs
        assert "convertible_terms_missing" not in report.results[0].missing_inputs
    finally:
        schema.close()


def test_scoring_shadow_stops_when_convertible_row_has_no_canonical_terms(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        _seed_issuer(schema)
        schema.insert_convertible(
            "0000123456",
            "ACME",
            "0000000000-26-700005",
            "2026-01-01",
        )

        report = run_scoring_shadow(schema=schema, ciks=["0000123456"], max_ciks=1)

        assert "convertible_terms_missing" in report.results[0].missing_inputs
        required = [finding for finding in report.findings if finding.code == "required_inputs_missing"]
        assert required
        assert report.stop_the_line is True
    finally:
        schema.close()


def test_scoring_shadow_validation_stops_on_non_idempotent_candidate_output() -> None:
    result = ScoringShadowResult(
        cik="0000123456",
        ticker="ACME",
        previous=None,
        candidate={"rating": "Medium"},
        missing_inputs=[],
        sub_score_deltas={},
        rating_transition="Unknown->Medium",
        changed=True,
        functional_fingerprint="first",
    )

    findings = validate_scoring_shadow(
        before_score_rows=0,
        after_score_rows=0,
        results=[result],
        rerun_fingerprints={"0000123456": "second"},
    )

    assert "non_idempotent_candidate_output" in {finding.code for finding in findings}


def test_scoring_shadow_stops_on_in_place_score_mutation_during_rerun(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema = _schema(tmp_path)
    try:
        _seed_issuer(schema)
        _seed_offering(schema, shares_offered=10.0)
        baseline = DilutionScoringEngine(schema).compute_dilution_rating("0000123456", "ACME", "v1.0")
        score_id = baseline["score_id"]
        before_count = _score_count(schema)
        original_score_offering_ability = DilutionScoringEngine.score_offering_ability
        call_count = 0

        def mutating_score_offering_ability(
            self: DilutionScoringEngine,
            cik: str,
        ) -> dict[str, object]:
            nonlocal call_count
            call_count += 1
            candidate = original_score_offering_ability(self, cik)
            if call_count == 2:
                schema._conn.execute(
                    "UPDATE dilution_scores SET composite_score = composite_score + 1 WHERE score_id = ?",
                    (score_id,),
                )
                schema._conn.commit()
            return candidate

        monkeypatch.setattr(DilutionScoringEngine, "score_offering_ability", mutating_score_offering_ability)

        report = run_scoring_shadow(schema=schema, ciks=["0000123456"], max_ciks=1)

        assert report.before_score_rows == before_count
        assert report.after_score_rows == before_count
        assert report.before_score_fingerprints != report.after_score_fingerprints
        codes = {finding.code for finding in report.findings if finding.severity == "stop"}
        assert "unexpected_score_mutation" in codes
        assert report.stop_the_line is True
        assert _score_count(schema) == before_count
    finally:
        schema.close()


def test_score_fingerprints_omit_raw_inputs_json_and_select_only_scalar_state(
    tmp_path: Path,
) -> None:
    schema = _schema(tmp_path)
    try:
        _seed_issuer(schema)
        _seed_dilution_score(schema, raw_inputs_json="x" * 100_000)
        statements: list[str] = []
        schema._conn.set_trace_callback(lambda sql: statements.append(sql))
        try:
            report = run_scoring_shadow(schema=schema, ciks=["0000123456"], max_ciks=1)
        finally:
            schema._conn.set_trace_callback(None)

        assert report.before_score_fingerprints == report.after_score_fingerprints
        assert report.before_score_rows == report.after_score_rows == 1
        fingerprint_sql = next(
            stmt for stmt in statements if "FROM dilution_scores" in stmt and "ORDER BY version ASC, score_id ASC" in stmt
        )
        assert "SELECT *" not in fingerprint_sql
        assert "raw_inputs_json" not in fingerprint_sql
        assert "weights_json" in fingerprint_sql
        assert "score_id" in fingerprint_sql
    finally:
        schema.close()


def test_score_fingerprints_detect_scalar_mutation_but_ignore_raw_inputs_only_change(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        _seed_issuer(schema)
        score_id = _seed_dilution_score(schema, raw_inputs_json='{"raw":"before"}')
        before = run_scoring_shadow(schema=schema, ciks=["0000123456"], max_ciks=1)

        schema._conn.execute("UPDATE dilution_scores SET raw_inputs_json = ? WHERE score_id = ?", ('{"raw":"after"}', score_id))
        schema._conn.commit()
        after_raw = run_scoring_shadow(schema=schema, ciks=["0000123456"], max_ciks=1)

        assert before.before_score_fingerprints == before.after_score_fingerprints
        assert before.before_score_fingerprints == after_raw.before_score_fingerprints
        assert after_raw.before_score_fingerprints == after_raw.after_score_fingerprints
    finally:
        schema.close()
