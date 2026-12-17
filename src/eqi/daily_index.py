from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from io import BytesIO
from pathlib import PurePosixPath
from typing import Final


SEC_DAILY_INDEX_MASTER_URL = (
    "https://www.sec.gov/Archives/edgar/daily-index/{year}/QTR{quarter}/master.{yyyymmdd}.idx"
)


@dataclass(frozen=True)
class DailyIndexEntry:
    cik: str
    company_name: str
    form_type: str
    filed_date: str
    file_name: str
    accession: str
    index_url: str


def quarter_for_month(month: int) -> int:
    return ((month - 1) // 3) + 1


def master_idx_url(d: date) -> str:
    quarter = quarter_for_month(d.month)
    yyyymmdd = d.strftime("%Y%m%d")
    return SEC_DAILY_INDEX_MASTER_URL.format(year=d.year, quarter=quarter, yyyymmdd=yyyymmdd)


def _iso_date_from_yyyymmdd(raw: str) -> str:
    s = (raw or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[0:4]}-{s[4:6]}-{s[6:8]}"
    return s


def _accession_from_file_name(file_name: str) -> str:
    name = PurePosixPath(file_name).name
    if name.lower().endswith(".txt"):
        name = name[: -len(".txt")]
    return name


def _index_url_for_entry(file_name: str, accession: str) -> str:
    # Daily index file names point to the full submission text:
    #   edgar/data/<cik>/<accession>.txt
    # The corresponding index page is:
    #   https://www.sec.gov/Archives/edgar/data/<cik>/<accession_no_dashes>/<accession>-index.html
    base_dir = str(PurePosixPath(file_name).parent)
    accession_no_dashes = accession.replace("-", "")
    return f"https://www.sec.gov/Archives/{base_dir}/{accession_no_dashes}/{accession}-index.html"


def parse_master_idx(text: str) -> list[DailyIndexEntry]:
    lines = (text or "").splitlines()
    start = None
    for i, line in enumerate(lines):
        if line.strip().startswith("CIK|Company Name|Form Type|Date Filed|File Name"):
            start = i + 2  # Skip header and dashed separator.
            break
    if start is None:
        return []

    out: list[DailyIndexEntry] = []
    for line in lines[start:]:
        if not line or "|" not in line:
            continue
        parts = line.split("|")
        if len(parts) < 5:
            continue
        cik_raw, company_name, form_type, date_filed, file_name = parts[:5]
        cik = str(cik_raw).strip().zfill(10)
        company_name = (company_name or "").strip()
        form_type = (form_type or "").strip().upper()
        filed_date = _iso_date_from_yyyymmdd(date_filed)
        file_name = (file_name or "").strip()
        if not cik or not file_name or not form_type:
            continue
        accession = _accession_from_file_name(file_name)
        index_url = _index_url_for_entry(file_name, accession)
        out.append(
            DailyIndexEntry(
                cik=cik,
                company_name=company_name,
                form_type=form_type,
                filed_date=filed_date,
                file_name=file_name,
                accession=accession,
                index_url=index_url,
            )
        )
    return out


MASTER_INDEX_MAX_BYTES: Final = 64 * 1024 * 1024
MASTER_INDEX_MAX_ROWS: Final = 100_000
STRICT_MASTER_INDEX_VERSION: Final = "edgar-daily-master-v1"
_MASTER_HEADER = "CIK|Company Name|Form Type|Date Filed|File Name"
_MASTER_DESCRIPTION = re.compile(r"Description: +Daily Index of EDGAR Dissemination Feed")
_MASTER_DATE = re.compile(r"Last Data Received: +([A-Z][a-z]{2}) +([0-9]{1,2}), ([0-9]{4})")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_CIK = re.compile(r"[0-9]{1,10}")
_FORM = re.compile(r"[A-Za-z0-9]+(?:[-/ ][A-Za-z0-9]+)*")
_FILED_DATE = re.compile(r"([0-9]{4})-?([0-9]{2})-?([0-9]{2})")
_ARCHIVE_PATH = re.compile(r"edgar/data/([0-9]{1,10})/([0-9]{10}-[0-9]{2}-[0-9]{6})\.txt")


@dataclass(frozen=True, slots=True)
class MasterIndexMember:
    cik: str
    accession: str
    company_name: str
    form_type: str
    filed_date: str
    archive_path: str


class InvalidMasterIndex(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _master_lines(raw: bytes) -> Iterator[str]:
    with BytesIO(raw) as stream:
        for line in stream:
            try:
                yield line.removesuffix(b"\n").removesuffix(b"\r").decode("utf-8")
            except UnicodeDecodeError as exc:
                raise InvalidMasterIndex("encoding") from exc


def _read_master_envelope(lines: Iterator[str]) -> None:
    if not _MASTER_DESCRIPTION.fullmatch(next(lines, "")):
        raise InvalidMasterIndex("envelope")
    match = _MASTER_DATE.fullmatch(next(lines, ""))
    if match is None:
        raise InvalidMasterIndex("envelope")
    month, day, year = match.groups()
    try:
        date(int(year), _MONTHS.index(month) + 1, int(day))
    except ValueError as exc:
        raise InvalidMasterIndex("envelope") from exc
    header = next(lines, "")
    if header.startswith("Comments:") and header.isprintable():
        header = next(lines, "")
    while not header:
        header = next(lines, None)
        if header is None:
            raise InvalidMasterIndex("envelope")
    if header != _MASTER_HEADER or not re.fullmatch(r"-{5,}", next(lines, "")):
        raise InvalidMasterIndex("envelope")


def _strict_master_member(line: str) -> MasterIndexMember:
    fields = line.split("|", 5)
    if len(fields) != 5:
        raise InvalidMasterIndex("row_shape")
    cik, company, form, filed, path = fields
    if not _CIK.fullmatch(cik) or int(cik) == 0:
        raise InvalidMasterIndex("row_cik")
    if not company.strip() or not company.isprintable():
        raise InvalidMasterIndex("row_company")
    if not _FORM.fullmatch(form):
        raise InvalidMasterIndex("row_form")
    match = _FILED_DATE.fullmatch(filed)
    if match is None or len(filed) not in (8, 10):
        raise InvalidMasterIndex("row_date")
    year, month, day = match.groups()
    try:
        filing_date = date(int(year), int(month), int(day)).isoformat()
    except ValueError as exc:
        raise InvalidMasterIndex("row_date") from exc
    archive = _ARCHIVE_PATH.fullmatch(path)
    if archive is None or int(archive[1]) == 0:
        raise InvalidMasterIndex("row_archive")
    return MasterIndexMember(cik.zfill(10), archive[2], company, form, filing_date, path)


def iter_strict_master_idx(raw: bytes) -> Iterator[MasterIndexMember]:
    """Exhaust the iterator before treating an index as valid, even if it yields no rows."""
    if len(raw) > MASTER_INDEX_MAX_BYTES:
        raise InvalidMasterIndex("byte_limit")
    if not raw.endswith(b"\n"):
        raise InvalidMasterIndex("envelope")
    lines = _master_lines(raw)
    _read_master_envelope(lines)
    trailer = False
    for ordinal, line in enumerate(lines, start=1):
        if not line:
            trailer = True
            continue
        if trailer:
            raise InvalidMasterIndex("row_shape")
        if ordinal > MASTER_INDEX_MAX_ROWS:
            raise InvalidMasterIndex("row_limit")
        yield _strict_master_member(line)

