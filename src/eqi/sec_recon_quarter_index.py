"""Strict offline quarter-master grammar; no head or comparison policy."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import date
from typing import Final

from eqi.daily_index import (
    _MASTER_DATE,
    _MASTER_HEADER,
    _MONTHS,
    _master_lines,
    _strict_master_member,
    InvalidMasterIndex,
)
from eqi.sec_recon_inputs import Decoded, Delivery, Member, Rejected, Role, add_member, admit

VERSION: Final = "edgar-quarterly-master-v1"
MAX_BYTES: Final = 128 * 1024**2
MAX_ROWS: Final = 1_000_000


def _envelope(lines: Iterator[str]) -> None:
    if not re.fullmatch(r"Description: +Master Index of EDGAR Dissemination Feed", next(lines, "")):
        raise Rejected("envelope")
    stamp = _MASTER_DATE.fullmatch(next(lines, ""))
    if stamp is None:
        raise Rejected("envelope")
    month, day, year = stamp.groups()
    try:
        date(int(year), _MONTHS.index(month) + 1, int(day))
    except ValueError as exc:
        raise Rejected("envelope") from exc
    header = next(lines, None)
    if header is not None and header.startswith("Comments:") and header.isprintable():
        header = next(lines, None)
    while header == "":
        header = next(lines, None)
    if header != _MASTER_HEADER or not re.fullmatch(r"-{5,}", next(lines, "")):
        raise Rejected("envelope")


def decode_quarter(scope: str, as_of: date, delivery: Delivery) -> Decoded:
    """Decode a named quarter closed on the caller's New York calendar date."""
    match = re.fullmatch(r"quarterly:([0-9]{4}):Q([1-4])", scope)
    if match is None or match[1] == "0000" or type(as_of) is not date:
        raise Rejected("quarter_scope")
    year, quarter = int(match[1]), int(match[2])
    if (as_of.year, (as_of.month - 1) // 3 + 1) <= (year, quarter):
        raise Rejected("quarter_open")
    locator = f"https://www.sec.gov/Archives/edgar/full-index/{match[1]}/QTR{quarter}/master.idx"
    pin = admit(delivery, locator, MAX_BYTES)
    if not pin.raw.endswith(b"\n"):
        raise Rejected("envelope")
    unique: dict[tuple[str, str, Role], Member] = {}
    count = 0
    trailer = False
    try:
        lines = _master_lines(pin.raw)
        _envelope(lines)
        for line in lines:
            if not line:
                trailer = True
                continue
            if trailer:
                raise Rejected("row_shape")
            count += 1
            if count > MAX_ROWS:
                raise Rejected("row_limit")
            row = _strict_master_member(line)
            add_member(unique, Member(row.cik, row.accession, "index_filer", row.form_type,
                                      row.filed_date, name=row.company_name, path=row.archive_path))
    except InvalidMasterIndex as exc:
        raise Rejected(exc.reason) from exc
    return Decoded(pin, VERSION, count, tuple(unique.values()))
