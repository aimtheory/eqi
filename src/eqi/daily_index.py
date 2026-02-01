from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import PurePosixPath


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

