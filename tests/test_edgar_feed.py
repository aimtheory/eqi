from pathlib import Path

from eqi.edgar_feed import parse_latest_filings_atom


FIXTURES = Path(__file__).parent / "fixtures"


def test_parse_latest_filings_atom_parses_and_dedupes():
    xml = (FIXTURES / "latest_filings_atom_sample.xml").read_text()
    filings = parse_latest_filings_atom(xml)

    # Dedupe keeps one row per accession.
    assert len(filings) == 3

    s3 = next(f for f in filings if f.form_type == "S-3")
    assert s3.cik == "0000123456"
    assert s3.accession == "0000123456-26-000001"
    assert s3.company_name == "ACME CORP"
    assert s3.filed_date == "2026-01-28"

