from datetime import datetime, timedelta, timezone
from pathlib import Path

from eqi.dilution_schema import DilutionSchema
from eqi.dilution_scoring import DilutionScoringEngine
from eqi.price_feed import MockPriceFeed


def _schema(tmp_path: Path) -> DilutionSchema:
    return DilutionSchema(str(tmp_path / "eqi.sqlite"))


def _seed_issuer(schema: DilutionSchema, *, cik: str = "0000123456", ticker: str = "ACME", shares_outstanding: float = 100.0, cash_on_hand: float = 100.0, burn_rate: float = 10.0) -> None:
    schema.insert_issuer_state(
        cik,
        ticker,
        {
            "shares_outstanding": shares_outstanding,
            "cash_on_hand": cash_on_hand,
            "burn_rate": burn_rate,
        },
    )


def _iso_date(days_ago: int) -> str:
    return (datetime.now(tz=timezone.utc) - timedelta(days=days_ago)).date().isoformat()


def _seed_offering(schema: DilutionSchema, *, cik: str = "0000123456", ticker: str = "ACME", accession: str, form_type: str = "S-1", status: str = "FILED", shares_offered: float = 10.0, filed_date: str | None = None, created_at: int | None = None) -> int:
    # An unset filing date means "filed today": scoring windows key on it.
    offering_id = schema.insert_offering(cik, ticker, accession, form_type, filed_date or _iso_date(0), status, shares_offered=shares_offered)
    assert offering_id is not None
    if created_at is not None:
        schema._conn.execute("UPDATE offerings SET created_at = ?, updated_at = ? WHERE offering_id = ?", (created_at, created_at, offering_id))
        schema._conn.commit()
    return offering_id


def _seed_registration(schema: DilutionSchema, *, cik: str = "0000123456", ticker: str = "ACME", accession: str, status: str = "ACTIVE", shares_remaining: float = 1000.0) -> int:
    reg_id = schema.insert_registration(
        cik,
        ticker,
        accession,
        "S-3",
        "2026-01-01",
        status,
        total_shares_registered=shares_remaining,
        shares_remaining=shares_remaining,
    )
    assert reg_id is not None
    return reg_id


def _seed_warrant(schema: DilutionSchema, *, cik: str = "0000123456", ticker: str = "ACME", accession: str, exercise_price: float = 1.0, expiration_date: str = "2026-12-31", shares_underlying: float = 100.0) -> int:
    warrant_id = schema.insert_warrant(
        cik,
        ticker,
        accession,
        "2026-01-01",
        "OUTSTANDING",
        shares_underlying=shares_underlying,
        exercise_price=exercise_price,
        expiration_date=expiration_date,
    )
    assert warrant_id is not None
    return warrant_id


def test_offering_ability_score(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        _seed_registration(schema, accession="0001", shares_remaining=12_000_000.0)
        _seed_offering(schema, accession="0002", form_type="424B5")
        _seed_offering(schema, accession="0003", form_type="S-1")
        engine = DilutionScoringEngine(schema)
        score = engine.score_offering_ability("0000123456")
        assert score["score"] == 100.0
        assert score["rating"] == "High"
    finally:
        schema.close()


def test_dilution_pct_score_and_boundaries(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        _seed_issuer(schema, shares_outstanding=100.0)
        _seed_offering(schema, accession="0001", shares_offered=55.0)
        engine = DilutionScoringEngine(schema)
        score = engine.score_dilution_pct("0000123456")
        assert score["rating"] == "High"
        assert round(float(score["score"]), 6) == 55.0
    finally:
        schema.close()


def test_dilution_pct_windows_on_filed_date_not_row_created_at(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        _seed_issuer(schema, shares_outstanding=100.0)
        now = int(datetime.now(tz=timezone.utc).timestamp())
        # Historical repair inserts old filings now; only the filing date places them in time.
        _seed_offering(schema, accession="OLD", filed_date=_iso_date(800), shares_offered=60.0, created_at=now)
        _seed_offering(schema, accession="NEW", filed_date=_iso_date(30), shares_offered=25.0, created_at=now)
        engine = DilutionScoringEngine(schema)
        score = engine.score_dilution_pct("0000123456")
        assert score["details"]["shares_issued"] == 25.0
        assert score["score"] == 25.0
    finally:
        schema.close()


def test_dilution_pct_skips_offering_without_a_usable_filing_date(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        _seed_issuer(schema, shares_outstanding=100.0)
        undated_id = _seed_offering(schema, accession="NONE", shares_offered=60.0)
        schema._conn.execute("UPDATE offerings SET filed_date = NULL WHERE offering_id = ?", (undated_id,))
        schema._conn.commit()
        _seed_offering(schema, accession="BAD", filed_date="not-a-date", shares_offered=25.0)
        engine = DilutionScoringEngine(schema)
        score = engine.score_dilution_pct("0000123456")
        assert score["details"]["shares_issued"] == 0.0
    finally:
        schema.close()


def test_offering_frequency_score(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        _seed_offering(schema, accession="0001", filed_date=_iso_date(5))
        _seed_offering(schema, accession="0002", filed_date=_iso_date(10))
        _seed_offering(schema, accession="0003", filed_date=_iso_date(15))
        engine = DilutionScoringEngine(schema)
        score = engine.score_offering_frequency("0000123456")
        assert score["score"] == 100.0
        assert score["rating"] == "High"
    finally:
        schema.close()


def test_offering_frequency_windows_on_filed_date_not_row_created_at(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        now = int(datetime.now(tz=timezone.utc).timestamp())
        # Historical repair inserts old filings now; only the filing date places them in time.
        for accession in ("OLD-1", "OLD-2", "OLD-3"):
            _seed_offering(schema, accession=accession, filed_date=_iso_date(800), created_at=now)
        _seed_offering(schema, accession="MID", filed_date=_iso_date(540), created_at=now)
        _seed_offering(schema, accession="NEW", filed_date=_iso_date(30), created_at=now)
        engine = DilutionScoringEngine(schema)
        score = engine.score_offering_frequency("0000123456")
        assert score["details"] == {"count_12m": 1, "count_24m": 2}
        assert score["score"] == 40.0
    finally:
        schema.close()


def test_offering_frequency_skips_offering_without_a_usable_filing_date(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        now = int(datetime.now(tz=timezone.utc).timestamp())
        undated_id = _seed_offering(schema, accession="NONE", created_at=now)
        schema._conn.execute("UPDATE offerings SET filed_date = NULL WHERE offering_id = ?", (undated_id,))
        schema._conn.commit()
        _seed_offering(schema, accession="BAD", filed_date="not-a-date", created_at=now)
        engine = DilutionScoringEngine(schema)
        score = engine.score_offering_frequency("0000123456")
        assert score["details"] == {"count_12m": 0, "count_24m": 0}
    finally:
        schema.close()


def test_cash_need_score_missing_and_high(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        engine = DilutionScoringEngine(schema)
        missing = engine.score_cash_need("0000123456")
        assert missing["rating"] == "Unknown"

        _seed_issuer(schema, cash_on_hand=10.0, burn_rate=5.0)
        score = engine.score_cash_need("0000123456")
        assert score["score"] == 100.0
        assert score["rating"] == "High"

        _seed_issuer(schema, cik="0000123000", ticker="ZERO", cash_on_hand=100.0, burn_rate=0.0)
        no_burn = engine.score_cash_need("0000123000")
        assert no_burn["score"] == 0.0
        assert no_burn["rating"] == "Low"
        assert no_burn["details"]["reason"] == "no_burn"
    finally:
        schema.close()


def test_warrant_exercise_risk_without_price_and_with_price(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        _seed_warrant(schema, accession="0001", expiration_date="2026-05-01")
        engine = DilutionScoringEngine(schema)
        no_price = engine.score_warrant_exercise_risk("0000123456")
        assert no_price["rating"] == "Medium"

        with_price = engine.score_warrant_exercise_risk("0000123456", price=5.0)
        assert with_price["rating"] == "High"
    finally:
        schema.close()


def test_warrant_exercise_risk_uses_price_feed_when_price_not_provided(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        _seed_warrant(schema, accession="0001", ticker="ACME", exercise_price=1.0, shares_underlying=100.0)
        engine = DilutionScoringEngine(schema, price_feed=MockPriceFeed({"ACME": 5.0}))

        score = engine.score_warrant_exercise_risk("0000123456", ticker="acme")

        assert score["rating"] == "High"
        assert score["details"]["price_source"] == "feed"
        assert score["details"]["market_price"] == 5.0
        assert score["details"]["avg_moneyness"] == 4.0
    finally:
        schema.close()


def test_compute_dilution_rating_uses_price_feed_for_warrant_subscore(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        _seed_issuer(schema, shares_outstanding=100.0, cash_on_hand=10.0, burn_rate=5.0)
        _seed_warrant(schema, accession="0001", ticker="ACME", exercise_price=1.0, shares_underlying=100.0)
        engine = DilutionScoringEngine(schema, price_feed=MockPriceFeed({"ACME": 5.0}))

        result = engine.compute_dilution_rating("0000123456", "acme", "v1.0")

        warrant_score = result["sub_scores"]["warrant_exercise"]
        assert warrant_score["score"] == 100.0
        assert warrant_score["details"]["price_source"] == "feed"
        assert schema.get_latest_dilution_score("0000123456") is not None
    finally:
        schema.close()


def test_composite_rating_and_versioning(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        _seed_issuer(schema, shares_outstanding=100.0, cash_on_hand=10.0, burn_rate=5.0)
        _seed_offering(schema, accession="0001", form_type="S-1", shares_offered=60.0)
        _seed_offering(schema, accession="0002", form_type="424B5", shares_offered=10.0)
        _seed_registration(schema, accession="0003", shares_remaining=11_000_000.0)
        _seed_warrant(schema, accession="0004", expiration_date=(datetime.now(tz=timezone.utc) + timedelta(days=30)).date().isoformat())

        engine = DilutionScoringEngine(schema)
        v1 = engine.compute_dilution_rating("0000123456", "ACME", "v1.0")
        v2 = engine.compute_dilution_rating("0000123456", "ACME", "v2.0")

        assert v1["score_version_id"] == "v1.0"
        assert v2["score_version_id"] == "v2.0"
        assert v1["rating"] in {"High", "Medium", "Low", "Unknown"}
        assert v2["rating"] in {"High", "Medium", "Low", "Unknown"}
        assert v1["composite_score"] != v2["composite_score"]
        assert schema.get_latest_dilution_score("0000123456") is not None
    finally:
        schema.close()


def test_missing_data_is_graceful_and_deterministic(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        engine = DilutionScoringEngine(schema)
        first = engine.compute_dilution_rating("0000123456", "ACME", "v1.0")
        second = engine.compute_dilution_rating("0000123456", "ACME", "v1.0")
        first_cmp = dict(first)
        second_cmp = dict(second)
        first_cmp.pop("score_id", None)
        second_cmp.pop("score_id", None)
        assert first_cmp == second_cmp
        assert first["rating"] == "Unknown"
    finally:
        schema.close()


def test_inserted_score_versions_are_versioned(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        _seed_issuer(schema)
        _seed_offering(schema, accession="0001", shares_offered=10.0)
        engine = DilutionScoringEngine(schema)
        first = engine.compute_dilution_rating("0000123456", "ACME", "v1.0")
        second = engine.compute_dilution_rating("0000123456", "ACME", "v1.0")
        assert first["score_id"] is not None
        assert second["score_id"] is not None
        latest = schema.get_latest_dilution_score("0000123456")
        assert latest is not None
        assert latest["score_version_id"] == "v1.0"
        assert latest["effective_until"] is None
    finally:
        schema.close()
