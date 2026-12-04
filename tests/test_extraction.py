import json
from pathlib import Path

from eqi.cache import CacheStore
from eqi.config import Settings
from eqi.extraction import DeterministicExtractor, ExtractionPipeline, LLMExtractor
from eqi.filing_docs import fetch_and_cache_filing_document, filing_doc_paths, submission_txt_url


FIXTURES = Path(__file__).parent / "fixtures"


class FakeSecClient:
    def __init__(self, submission_text: str):
        self._submission_text = submission_text

    def fetch_text(self, url: str, *, accept: str) -> str:  # noqa: ARG002
        return self._submission_text


class SpyLLMExtractor(LLMExtractor):
    def __init__(self) -> None:
        self.called = False
        self.text: str | None = None

    def extract(self, deterministic_result, *, confidence_threshold: float, text: str = ""):  # noqa: ANN001, ARG002
        self.called = True
        self.text = text
        from dataclasses import replace

        return replace(deterministic_result, extraction_method="llm_fallback")


def load_fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_deterministic_extraction_finds_shares_and_price() -> None:
    extractor = DeterministicExtractor()
    result = extractor.extract(accession="0000000000-26-000001", form_type="S-1", text=load_fixture("sample_s1.txt"))

    assert result.extraction_method == "deterministic"
    assert result.overall_confidence >= 0.7
    facts = {fact.field: fact for fact in result.facts}
    assert facts["offering_shares"].value == 1_000_000
    assert facts["offering_price"].value == 5.0
    assert facts["gross_proceeds"].value == 5_000_000.0
    assert facts["warrant_exercise_price"].value == 7.5
    assert facts["warrant_expiration"].value == "January 1, 2027"


def test_deterministic_extraction_finds_convertible_terms() -> None:
    extractor = DeterministicExtractor()
    text = "The notes have an aggregate principal amount of $2.5 million and a conversion price of $4.25 per share."

    result = extractor.extract(accession="0000000000-26-000010", form_type="8-K", text=text)

    facts = {fact.field: fact for fact in result.facts}
    assert facts["convertible_principal"].value == 2_500_000.0
    assert facts["convertible_conversion_price"].value == 4.25


def test_validation_flags_inconsistent_proceeds() -> None:
    text = "The company is offering up to 1,000,000 shares at an offering price of $5.00 per share. The aggregate offering price is $8,000,000."
    extractor = DeterministicExtractor()
    result = extractor.extract(accession="0000000000-26-000002", form_type="S-1", text=text)

    facts = {fact.field: fact for fact in result.facts}
    assert result.overall_confidence < 0.7
    assert facts["offering_shares"].validation_passed is False
    assert facts["offering_price"].validation_passed is False
    assert facts["gross_proceeds"].validation_passed is False


def test_pipeline_skips_llm_when_confidence_high() -> None:
    spy = SpyLLMExtractor()
    pipeline = ExtractionPipeline(confidence_threshold=0.7, llm_extractor=spy)

    result = pipeline.extract(accession="0000000000-26-000003", form_type="S-1", text=load_fixture("sample_s1.txt"))

    assert spy.called is False
    assert result.extraction_method == "deterministic"


def test_pipeline_uses_llm_fallback_when_confidence_low() -> None:
    spy = SpyLLMExtractor()
    pipeline = ExtractionPipeline(confidence_threshold=0.7, llm_extractor=spy)

    result = pipeline.extract(accession="0000000000-26-000004", form_type="S-3", text=load_fixture("sample_s3.txt"))

    assert spy.called is True
    assert result.extraction_method == "llm_fallback"


def test_pipeline_hands_the_filing_text_to_the_llm_extractor() -> None:
    spy = SpyLLMExtractor()
    pipeline = ExtractionPipeline(confidence_threshold=0.7, llm_extractor=spy)
    filing_text = load_fixture("sample_s3.txt")

    pipeline.extract(accession="0000000000-26-000007", form_type="S-3", text=filing_text)

    assert spy.text == filing_text


def test_confidence_scores_are_monotonic() -> None:
    extractor = DeterministicExtractor()
    none = extractor.extract(accession="0000000000-26-000005", form_type="S-1", text="Nothing to see here.")
    one = extractor.extract(accession="0000000000-26-000006", form_type="S-3", text=load_fixture("sample_s3.txt"))
    four = extractor.extract(accession="0000000000-26-000008", form_type="S-1", text=load_fixture("sample_s1.txt"))

    assert none.overall_confidence < one.overall_confidence <= four.overall_confidence


def test_fetch_and_cache_filing_document_persists_extracted_facts(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    filings_dir = str(tmp_path / "filings")
    cache = CacheStore(db_path)

    accession = "0000000000-26-000009"
    cik = "0000123456"
    cache.insert_filing_event(
        {
            "accession": accession,
            "cik": cik,
            "ticker": "ACME",
            "form_type": "S-1",
            "filed_date": "2026-02-01",
            "updated_at": "2026-02-01T12:00:00Z",
            "index_url": "https://example.com/acme-s1",
            "company_name": "ACME CORP",
            "title": "S-1 Registration Statement",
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
        filing_doc_cache_dir=filings_dir,
        enable_filing_doc_cache=True,
        enable_extraction=True,
        extraction_confidence_threshold=0.7,
    )

    raw = """
    <DOCUMENT>
    <TYPE>S-1
    <FILENAME>primary.htm
    <TEXT>
    This prospectus relates to the offering of up to 1,000,000 shares of common stock.
    The offering price is $5.00 per share.
    The aggregate offering price is $5,000,000.
    </TEXT>
    </DOCUMENT>
    """
    sec = FakeSecClient(submission_text=raw)

    paths = filing_doc_paths(settings, accession=accession)
    cache.upsert_filing_document_job(
        accession=accession,
        cik=cik,
        submission_url=submission_txt_url(cik=cik, accession=accession),
        storage_dir=str(paths.storage_dir),
    )

    fetch_and_cache_filing_document(settings=settings, sec=sec, cache=cache, accession=accession, cik=cik)

    doc = cache.get_filing_document(accession)
    assert doc is not None
    event = cache.get_latest_filing_event_by_accession(accession)
    assert event is not None
    assert event["extracted_facts_json"]
    payload = json.loads(event["extracted_facts_json"])
    assert payload["extraction_method"] == "deterministic"
    assert len(payload["facts"]) >= 3

    cache.close()
