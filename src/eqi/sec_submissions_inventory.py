"""Decode supplied submissions roots and declaring-descriptor-bound history pages."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Final, NoReturn, TypeAlias

from eqi.sec_recon_inputs import (
    Decoded, Delivery, Member, Rejected, Role, accession_number, add_member, admit, cik10,
    form_code, iso_day,
)

VERSION: Final = "edgar-submissions-v1"
ORIGIN: Final = "https://data.sec.gov/submissions/"
MAX_BYTES: Final = 16 * 1024**2
MAX_ROWS: Final = 100_000
MAX_DESCRIPTORS: Final = 256
MAX_SWEEP_ROWS: Final = 1_000_000
Json: TypeAlias = "str | int | float | bool | None | list[Json] | dict[str, Json]"


@dataclass(frozen=True, slots=True)
class Descriptor:
    name: str
    count: int
    first: str
    last: str


@dataclass(frozen=True, slots=True)
class Root:
    recent: Decoded
    descriptors: tuple[Descriptor, ...]


def _pairs(pairs: list[tuple[str, Json]]) -> dict[str, Json]:
    result: dict[str, Json] = {}
    for key, value in pairs:
        if key in result:
            raise Rejected("duplicate_json_key")
        result[key] = value
    return result


def _nonfinite(_value: str) -> NoReturn:
    raise Rejected("nonfinite_json")


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        _nonfinite(value)
    return number


def _decode(raw: bytes) -> Json:
    try:
        value: Json = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs,
                                 parse_constant=_nonfinite, parse_float=_finite_float)
    except Rejected:
        raise
    except UnicodeDecodeError as exc:
        raise Rejected("encoding") from exc
    except (ValueError, RecursionError) as exc:
        raise Rejected("json_shape") from exc
    return value


def _text(value: Json, reason: str) -> str:
    if not isinstance(value, str):
        raise Rejected(reason)
    return value


def _columns(cik: str, payload: Json) -> tuple[int, tuple[Member, ...]]:
    if not isinstance(payload, dict) or not {"accessionNumber", "filingDate", "form"} <= payload.keys():
        raise Rejected("column_shape")
    columns: dict[str, list[Json]] = {}
    for key, column in payload.items():
        if not isinstance(column, list):
            raise Rejected("column_shape")
        columns[key] = column
    accession = columns["accessionNumber"]
    count = len(accession)
    if count > MAX_ROWS:
        raise Rejected("row_limit")
    if any(len(values) != count for values in columns.values()):
        raise Rejected("column_length")
    document = columns.get("primaryDocument")
    unique: dict[tuple[str, str, Role], Member] = {}
    for i, (number, filed, form) in enumerate(zip(accession, columns["filingDate"], columns["form"])):
        basename = _text(document[i], "primary_document") if document is not None else ""
        if basename and (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", basename)):
            raise Rejected("primary_document")
        add_member(unique, Member(
            cik, accession_number(_text(number, "row_accession"), "row_accession"),
            "submissions_subject", form_code(_text(form, "row_form"), "row_form"),
            iso_day(_text(filed, "row_date"), "row_date"), document=basename or None,
        ))
    return count, tuple(unique.values())


def _name(cik: str, value: Json) -> str:
    name = _text(value, "descriptor_name")
    if not re.fullmatch(rf"CIK{cik}-submissions-[0-9]{{3}}\.json", name):
        raise Rejected("descriptor_name")
    return name


def _descriptors(cik: str, payload: list[Json], recent_count: int) -> tuple[Descriptor, ...]:
    if len(payload) > MAX_DESCRIPTORS:
        raise Rejected("descriptor_limit")
    total = recent_count
    result: dict[str, Descriptor] = {}
    for entry in payload:
        if not isinstance(entry, dict) or not {"name", "filingCount", "filingFrom", "filingTo"} <= entry.keys():
            raise Rejected("descriptor_shape")
        name = _name(cik, entry["name"])
        if name in result:
            raise Rejected("duplicate_descriptor")
        count = entry["filingCount"]
        if type(count) is not int or not 1 <= count <= MAX_ROWS:
            raise Rejected("descriptor_count")
        first = iso_day(_text(entry["filingFrom"], "descriptor_window"), "descriptor_window")
        last = iso_day(_text(entry["filingTo"], "descriptor_window"), "descriptor_window")
        if first > last:
            raise Rejected("descriptor_window")
        total += count
        if total > MAX_SWEEP_ROWS:
            raise Rejected("sweep_row_limit")
        result[name] = Descriptor(name, count, first, last)
    return tuple(result[name] for name in sorted(result))


def decode_root(cik: str, delivery: Delivery) -> Root:
    cik = cik10(cik, "root_cik")
    pin = admit(delivery, f"{ORIGIN}CIK{cik}.json", MAX_BYTES)
    body = _decode(pin.raw)
    if not isinstance(body, dict):
        raise Rejected("root_shape")
    subject = body.get("cik")
    if type(subject) is int:
        subject = str(subject)
    if cik10(_text(subject, "root_cik"), "root_cik") != cik:
        raise Rejected("root_cik")
    filings = body.get("filings")
    if not isinstance(filings, dict) or "recent" not in filings:
        raise Rejected("root_shape")
    files = filings.get("files")
    if not isinstance(files, list):
        raise Rejected("root_shape")
    parsed, members = _columns(cik, filings["recent"])
    return Root(Decoded(pin, VERSION, parsed, members), _descriptors(cik, files, parsed))


def decode_page(cik: str, descriptor: Descriptor, delivery: Delivery) -> Decoded:
    cik = cik10(cik, "root_cik")
    pin = admit(delivery, ORIGIN + _name(cik, descriptor.name), MAX_BYTES)
    parsed, members = _columns(cik, _decode(pin.raw))
    if not members or parsed != descriptor.count:
        raise Rejected("page_count")
    if min(m.filed for m in members) != descriptor.first or max(m.filed for m in members) != descriptor.last:
        raise Rejected("page_window")
    return Decoded(pin, VERSION, parsed, members)
