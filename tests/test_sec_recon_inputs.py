from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from eqi.sec_recon_atom import decode_atom
from eqi.sec_recon_inputs import Delivery, Failure, Rejected, admit
from eqi.sec_recon_quarter_index import decode_quarter

FIXTURES = Path(__file__).with_name("fixtures")
RECEIVED = datetime(2026, 4, 2, tzinfo=timezone.utc)
QUARTER = "https://www.sec.gov/Archives/edgar/full-index/2026/QTR1/master.idx"
ATOM = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&output=atom&count=4"
HEADER = (
    b"Description:     Master Index of EDGAR Dissemination Feed\n"
    b"Last Data Received:    Mar 31, 2026\n\n"
    b"CIK|Company Name|Form Type|Date Filed|File Name\n"
    b"---------------------------------------------\n"
)
ROW = b"1234567|Example|N-PX|20260331|edgar/data/1234567/0000000000-26-000002.txt\n"


def test_whole_quarter_profiles() -> None:
    data = HEADER + 2 * ROW
    delivery = Delivery("q", QUARTER, RECEIVED, data, len(data))
    result = decode_quarter("quarterly:2026:Q1", date(2026, 4, 1), delivery)
    assert result.parsed == 2
    assert [(m.cik, m.accession, m.role, m.form) for m in result.members] == [
        ("0001234567", "0000000000-26-000002", "index_filer", "N-PX"),
    ]
    crlf = data.replace(b"\n", b"\r\n")
    assert decode_quarter("quarterly:2026:Q1", date(2026, 4, 1),
                          replace(delivery, raw=crlf, declared_size=len(crlf))).members == result.members
    with pytest.raises(Rejected, match="quarter_open"):
        decode_quarter("quarterly:2026:Q1", date(2026, 3, 31), delivery)
    assert not decode_quarter("quarterly:2026:Q1", date(2026, 4, 1),
                              replace(delivery, raw=HEADER, declared_size=len(HEADER))).members


@pytest.mark.parametrize(("body", "reason"), [
    (HEADER + ROW + b"bad late row\n", "row_shape"),
    (HEADER + ROW.rstrip(), "envelope"),
    (HEADER.replace(b"Mar 31", b"Feb 31") + ROW, "envelope"),
    (HEADER + ROW + ROW.replace(b"N-PX", b"N-PX/A"), "conflicting_member"),
    (HEADER + ROW.replace(b"/1234567/", b"/../"), "row_archive"),
])
def test_quarter_late_or_unsafe_records_reject_whole_object(body: bytes, reason: str) -> None:
    with pytest.raises(Rejected, match=reason):
        decode_quarter("quarterly:2026:Q1", date(2026, 4, 1),
                       Delivery("q", QUARTER, RECEIVED, body, len(body)))


def test_quarter_raw_row_cap_counts_duplicate_records() -> None:
    body = HEADER + ROW * 1_000_000
    assert decode_quarter("quarterly:2026:Q1", date(2026, 4, 1),
                          Delivery("q", QUARTER, RECEIVED, body, len(body))).parsed == 1_000_000
    over = body + ROW
    with pytest.raises(Rejected, match="row_limit"):
        decode_quarter("quarterly:2026:Q1", date(2026, 4, 1),
                       Delivery("q", QUARTER, RECEIVED, over, len(over)))


@pytest.mark.parametrize(("status", "complete", "ranged", "redirected", "ambiguous", "size", "reason"), [
    (404, False, False, False, False, None, "http_404"),
    (403, False, False, False, False, None, "http_403"),
    (429, False, False, False, False, None, "http_429"),
    (206, True, False, False, False, 2, "http_206"),
    (304, True, False, False, False, None, "http_304"),
    (200, True, True, False, False, 2, "transport_unverified"),
    (200, True, False, True, False, 2, "transport_unverified"),
    (200, True, False, False, True, 2, "transport_unverified"),
    (200, False, False, False, False, 2, "transport_unverified"),
    (200, True, False, False, False, 3, "size_mismatch"),
])
def test_transport_rejects_incomplete_assertions(
    status: int, complete: bool, ranged: bool, redirected: bool, ambiguous: bool,
    size: int | None, reason: str,
) -> None:
    outcome = Delivery("delivery", ATOM, RECEIVED, b"xx", size, status,
                       complete, ranged, redirected, ambiguous)
    with pytest.raises(Rejected, match=reason):
        admit(outcome, ATOM, 2)


@pytest.mark.parametrize("failure", ["missing", "timeout"])
def test_no_body_is_not_verified_empty(failure: Failure) -> None:
    with pytest.raises(Rejected, match=failure):
        admit(Delivery(None, ATOM, RECEIVED, None, None, failure=failure), ATOM, 2)


@pytest.mark.parametrize("cap", [2 * 1024**2, 16 * 1024**2, 128 * 1024**2])
def test_byte_caps_admit_exact_length_without_accepting_one_over(cap: int) -> None:
    data = bytes(cap)
    assert admit(Delivery("at", ATOM, RECEIVED, data, cap), ATOM, cap).size == cap
    over = data + b"x"
    with pytest.raises(Rejected, match="byte_limit"):
        admit(Delivery("over", ATOM, RECEIVED, over, cap + 1), ATOM, cap)


def test_atom_fixture_keeps_role_edges_and_reports_saturation() -> None:
    data = (FIXTURES / "latest_filings_atom_sample.xml").read_bytes()
    result = decode_atom(4, Delivery("atom", ATOM, RECEIVED, data, len(data)))
    assert result.parsed == 4
    assert result.saturated
    assert {m.role for m in result.members if m.accession == "0000123456-26-000002"} == {
        "atom_issuer", "atom_filed_by",
    }
    empty = b'<feed xmlns="http://www.w3.org/2005/Atom"/>'
    assert not decode_atom(4, Delivery("empty", ATOM, RECEIVED, empty, len(empty))).members


@pytest.mark.parametrize(("old", "new", "reason"), [
    (b"<feed ", b"<!DOCTYPE feed><feed ", "atom_markup"),
    (b"https://www.sec.gov/Archives/", b"https://other.invalid/Archives/", "atom_link"),
    (b"(Reporting)", b"(Unknown Role)", "atom_title"),
    (b"<entry>", b"<entry><title>duplicate</title>", "atom_shape"),
    (b"2026-01-28T20:58:00-05:00", b"2026-01-28T20:58:00", "atom_updated"),
    (b"accession-number=0000000001-26-000003", b"accession-number=0000000001-26-000004", "atom_accession"),
])
def test_atom_rejects_the_whole_window_on_corrupt_entries(old: bytes, new: bytes, reason: str) -> None:
    data = (FIXTURES / "latest_filings_atom_sample.xml").read_bytes().replace(old, new)
    with pytest.raises(Rejected, match=reason):
        decode_atom(4, Delivery("bad", ATOM, RECEIVED, data, len(data)))
