from pathlib import Path

from eqi.cache import CacheStore
from eqi.config import Settings
from eqi.dilution_schema import DilutionSchema
from eqi.filing_docs import fetch_and_cache_filing_document, filing_doc_paths, submission_txt_url
from eqi.sec_client import SecClient
from eqi.state_machine import ConvertibleStateMachine, OfferingStateMachine, RegistrationStateMachine, WarrantStateMachine


class FakeSecClient:
    def __init__(self, submission_text: str):
        self._submission_text = submission_text

    def fetch_text(self, url: str, *, accept: str) -> str:  # noqa: ARG002
        return self._submission_text


class FakeSecAdapter(SecClient):
    def __init__(self, client: FakeSecClient) -> None:
        self._client = client

    def fetch_text(self, url: str, *, accept: str) -> str:
        return self._client.fetch_text(url, accept=accept)


def _schema(tmp_path: Path) -> DilutionSchema:
    return DilutionSchema(str(tmp_path / "eqi.sqlite"))


def test_offering_lifecycle_transitions(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        sm = OfferingStateMachine(schema)
        offering_id = sm.process_filing(
            cik="0000123456",
            accession="0001",
            form_type="S-1",
            filed_date="2026-01-01",
            extracted_facts={"offering_shares": 1000, "offering_price": 5.0},
        )
        assert offering_id is not None
        offering = sm.get_offering_state(offering_id)
        assert offering is not None
        assert offering["status"] == "FILED"

        amended_id = sm.amend_offering(offering_id, "0002", {"offering_price": 6.0})
        assert amended_id is not None
        amended = sm.get_offering_state(amended_id)
        assert amended is not None
        assert amended["status"] == "AMENDED"
        assert amended["prior_offering_id"] == offering_id

        effective_id = sm.process_filing(
            cik="0000123456",
            accession="0003",
            form_type="EFFECT",
            filed_date="2026-01-02",
            extracted_facts={"effective": True},
        )
        assert effective_id is not None
        effective = sm.get_offering_state(effective_id)
        assert effective is not None
        assert effective["status"] == "EFFECTIVE"

        completed_id = sm.complete_offering(effective_id, {"completed": True})
        assert completed_id == effective_id
        completed = sm.get_offering_state(effective_id)
        assert completed is not None
        assert completed["status"] == "COMPLETED"

        withdrawn_id = sm.process_filing(
            cik="0000123456",
            accession="0004",
            form_type="RW",
            filed_date="2026-01-03",
            extracted_facts={"withdrawn": True},
        )
        assert withdrawn_id is not None
        withdrawn = sm.get_offering_state(withdrawn_id)
        assert withdrawn is not None
        assert withdrawn["status"] == "WITHDRAWN"
    finally:
        schema.close()


def test_amendment_supersession_chain(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        sm = OfferingStateMachine(schema)
        first = sm.process_filing("0000123456", "0001", "S-1", "2026-01-01", {"offering_shares": 100})
        second = sm.amend_offering(first or 0, "0002", {"offering_price": 9.0})
        third = sm.amend_offering(second or 0, "0003", {"offering_price": 10.0})

        assert first and second and third
        second_row = sm.get_offering_state(second)
        third_row = sm.get_offering_state(third)
        assert second_row is not None and third_row is not None
        assert second_row["prior_offering_id"] == first
        assert third_row["prior_offering_id"] == second
    finally:
        schema.close()


def test_registration_takedown_reduces_capacity(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        sm = RegistrationStateMachine(schema)
        registration_id = sm.process_filing(
            cik="0000123456",
            accession="1001",
            form_type="S-3",
            filed_date="2026-01-01",
            extracted_facts={"total_shares_registered": 1000, "shares_remaining": 1000, "effective": True},
        )
        assert registration_id is not None
        registration = sm.get_registration_state(registration_id)
        assert registration is not None
        assert registration["status"] == "EFFECTIVE"

        takedown_id = sm.record_takedown(registration_id, 250)
        assert takedown_id == registration_id
        reg = sm.get_registration_state(registration_id)
        assert reg is not None
        assert reg["shares_remaining"] == 750.0
        assert reg["status"] == "ACTIVE"
    finally:
        schema.close()


def test_warrant_issuance_exercise_and_expiration(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        sm = WarrantStateMachine(schema)
        warrant_id = sm.process_issuance(
            "0000123456",
            "2001",
            {"shares_underlying": 100, "exercise_price": 1.5, "expiration_date": "2020-01-01"},
        )
        assert warrant_id is not None

        exercised_id = sm.process_exercise("0000123456", "2001", 40)
        assert exercised_id == warrant_id
        inventory = sm.get_warrant_inventory("0000123456")
        assert inventory["warrants_remaining"] == 60.0

        expired = sm.process_expiration("0000123456", "2020-01-01")
        assert expired == 1
        assert sm.get_warrant_inventory("0000123456")["warrants_remaining"] == 0.0
    finally:
        schema.close()


def test_convertible_issuance_is_queryable(tmp_path: Path) -> None:
    schema = _schema(tmp_path)
    try:
        sm = ConvertibleStateMachine(schema)
        convertible_id = sm.process_issuance(
            "0000123456",
            "3001",
            {
                "convertible_principal": 2_500_000,
                "convertible_conversion_price": 4.25,
                "overall_confidence": 0.9,
            },
            issued_date="2026-02-01",
        )

        assert convertible_id is not None
        row = schema.get_convertible_by_id(convertible_id)
        assert row is not None
        assert row["principal_amount"] == 2_500_000.0
        assert row["conversion_price"] == 4.25
        assert row["issued_date"] == "2026-02-01"
        assert schema.list_convertibles("0000123456")
    finally:
        schema.close()


def test_pipeline_calls_state_machine_after_extraction(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    filings_dir = str(tmp_path / "filings")
    cache = CacheStore(db_path)
    schema = DilutionSchema(db_path)
    try:
        accession = "0000000000-26-000001"
        cik = "0000123456"
        cache.insert_filing_event(
            {
                "accession": accession,
                "cik": cik,
                "ticker": "ACME",
                "form_type": "S-3",
                "filed_date": "2026-02-01",
                "updated_at": "2026-02-01T12:00:00Z",
                "index_url": "https://example.com/acme-s3",
                "company_name": "ACME CORP",
                "title": "S-3 Registration Statement",
            }
        )

        settings = Settings(
            sec_user_agent="test",
            cache_ttl_seconds=60,
            tickers_cache_ttl_seconds=60,
            cache_db_path=db_path,
            sec_timeout_seconds=5.0,
            sec_rate_limit_rps=10.0,
            enable_filing_watcher=False,
            edgar_poll_interval_seconds=1.0,
            edgar_atom_count=10,
            backfill_on_start=False,
            backfill_days=1,
            backfill_max_events=100,
            enable_extraction=True,
            extraction_confidence_threshold=0.0,
            filing_doc_cache_dir=filings_dir,
        )

        raw = """
<DOCUMENT>
<TYPE>S-3
<FILENAME>primary.htm
<TEXT>
<html><body><p>We expect gross proceeds of $500000 and 1000 shares registered.</p>
<p>The notes have a principal amount of $2.5 million and a conversion price of $4.25 per share.</p></body></html>
</TEXT>
</DOCUMENT>
"""
        sec = FakeSecAdapter(FakeSecClient(submission_text=raw))

        paths = filing_doc_paths(settings, accession=accession)
        cache.upsert_filing_document_job(
            accession=accession,
            cik=cik,
            submission_url=submission_txt_url(cik=cik, accession=accession),
            storage_dir=str(paths.storage_dir),
        )

        fetch_and_cache_filing_document(settings=settings, sec=sec, cache=cache, accession=accession, cik=cik)

        assert schema.list_registrations(cik)
        convertibles = schema.list_convertibles(cik)
        assert convertibles
        assert convertibles[0]["principal_amount"] == 2_500_000.0
    finally:
        schema.close()
        cache.close()
