from pathlib import Path

from eqi.cache import CacheStore
from eqi.config import Settings
from eqi.filing_docs import (
    extract_primary_text,
    fetch_and_cache_filing_document,
    filing_doc_paths,
    submission_txt_url,
)


class FakeSecClient:
    def __init__(self, submission_text: str):
        self._submission_text = submission_text

    def fetch_text(self, url: str, *, accept: str) -> str:  # noqa: ARG002
        return self._submission_text


def test_submission_txt_url_builds_expected_archives_path():
    url = submission_txt_url(cik="0000320193", accession="0000320193-23-000066")
    assert url == "https://www.sec.gov/Archives/edgar/data/320193/000032019323000066/0000320193-23-000066.txt"


def test_extract_primary_text_prefers_matching_document_type():
    raw = """
<SEC-DOCUMENT>0000000000-26-000001.txt</SEC-DOCUMENT>
<DOCUMENT>
<TYPE>EX-99.1
<FILENAME>ex99.htm
<TEXT>
<html><body><p>Exhibit</p></body></html>
</TEXT>
</DOCUMENT>
<DOCUMENT>
<TYPE>S-3
<FILENAME>primary.htm
<TEXT>
<html><body><h1>Shelf Registration</h1><p>Prospectus content here.</p></body></html>
</TEXT>
</DOCUMENT>
"""
    text, doc_type, filename = extract_primary_text(raw, form_type="S-3")
    assert doc_type == "S-3"
    assert filename == "primary.htm"
    assert text is not None
    assert "Shelf Registration" in text
    assert "<html" not in text.lower()


def test_fetch_and_cache_filing_document_writes_files_and_updates_row(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    filings_dir = str(tmp_path / "filings")
    cache = CacheStore(db_path)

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
        filing_doc_cache_dir=filings_dir,
    )

    raw = """
<DOCUMENT>
<TYPE>S-3
<FILENAME>primary.htm
<TEXT>
<html><body><p>Hello Shelf</p></body></html>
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
    assert doc["status"] == "ready"
    assert doc["raw_path"]
    assert doc["text_path"]
    assert Path(doc["raw_path"]).is_file()
    assert Path(doc["text_path"]).is_file()
    assert "Hello Shelf" in Path(doc["text_path"]).read_text(encoding="utf-8", errors="replace")

    cache.close()

