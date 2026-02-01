from datetime import date
from pathlib import Path

from eqi.daily_index import master_idx_url, parse_master_idx


FIXTURES = Path(__file__).parent / "fixtures"


def test_master_idx_url_matches_sec_convention() -> None:
    # Jan 30, 2026 is QTR1.
    assert (
        master_idx_url(date(2026, 1, 30))
        == "https://www.sec.gov/Archives/edgar/daily-index/2026/QTR1/master.20260130.idx"
    )


def test_parse_master_idx_extracts_entries() -> None:
    text = (FIXTURES / "master_idx_sample.txt").read_text()
    entries = parse_master_idx(text)
    assert len(entries) == 3

    first = entries[0]
    assert first.cik == "0001000275"
    assert first.form_type == "424B2"
    assert first.filed_date == "2026-01-30"
    assert first.accession == "0000950103-26-001266"
    assert first.index_url.endswith("/000095010326001266/0000950103-26-001266-index.html")

