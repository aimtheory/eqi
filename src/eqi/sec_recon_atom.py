"""Strict offline SEC Atom window grammar and source-role evidence."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Final

from eqi.sec_recon_inputs import (
    Decoded, Delivery, Member, Rejected, Role, accession_number, add_member, admit, cik10,
    form_code, iso_day, utc,
)

VERSION: Final = "edgar-atom-window-v1"
MAX_BYTES: Final = 2 * 1024**2
NS: Final = "{http://www.w3.org/2005/Atom}"
_ROLES: Final[dict[str | None, Role]] = {
    None: "atom_unspecified",
    "Issuer": "atom_issuer",
    "Filed by": "atom_filed_by",
    "Reporting": "atom_reporting",
}
_ENTRY_FIELDS: Final = frozenset(NS + x for x in (
    "title", "link", "summary", "updated", "category", "id",
))
_FEED_FIELDS: Final = frozenset(NS + x for x in (
    "title", "link", "updated", "id", "author", "subtitle", "logo", "icon", "rights", "generator",
    "entry",
))


def _fields(entry: ET.Element) -> dict[str, ET.Element]:
    fields: dict[str, ET.Element] = {}
    for node in entry:
        if node.tag not in _ENTRY_FIELDS or node.tag in fields or len(node):
            raise Rejected("atom_shape")
        fields[node.tag] = node
    if not {NS + "title", NS + "category", NS + "summary"} <= fields.keys():
        raise Rejected("atom_shape")
    return fields


def _updated(node: ET.Element | None) -> str | None:
    if node is None:
        return None
    text = node.text or ""
    if not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
        r"(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})", text,
    ):
        raise Rejected("atom_updated")
    try:
        parsed = datetime.fromisoformat(text.removesuffix("Z") + ("+00:00" if text.endswith("Z") else ""))
    except ValueError as exc:
        raise Rejected("atom_updated") from exc
    return utc(parsed, "atom_updated")


def _archive(node: ET.Element | None, accession: str) -> str | None:
    if node is None:
        return None
    url = node.attrib.get("href", "")
    packed = accession.replace("-", "")
    match = re.fullmatch(
        r"https://www\.sec\.gov/Archives/edgar/data/([0-9]{1,10})/"
        + rf"(?:{packed}/{accession}-index\.html?|{accession}\.txt)", url,
    )
    if match is None or int(match[1]) == 0:
        raise Rejected("atom_link")
    return url


def _member(entry: ET.Element) -> Member:
    fields = _fields(entry)
    form = form_code(fields[NS + "category"].attrib.get("term", ""), "atom_form")
    title = (fields[NS + "title"].text or "").strip()
    match = re.fullmatch(rf"{re.escape(form)} - (.+) \(([0-9]{{1,10}})\)(?: \(([^()]*)\))?", title)
    if match is None or match[3] not in _ROLES or not match[1].strip() or not match[1].isprintable():
        raise Rejected("atom_title")
    name, raw_cik, role = match.groups()
    summary = fields[NS + "summary"].text or ""
    filed = re.findall(r"<b>Filed:</b>\s*(\S+)", summary)
    numbers = re.findall(r"<b>AccNo:</b>\s*(\S+)", summary)
    if len(filed) != 1 or len(numbers) > 1:
        raise Rejected("atom_shape")
    node = fields.get(NS + "id")
    id_prefix = "urn:tag:sec.gov,2008:accession-number="
    accession = accession_number(numbers[0], "atom_accession") if numbers else None
    if node is not None:
        identifier = node.text or ""
        if not identifier.startswith(id_prefix):
            raise Rejected("atom_accession")
        from_id = accession_number(identifier.removeprefix(id_prefix), "atom_accession")
        if accession is not None and accession != from_id:
            raise Rejected("atom_accession")
        accession = from_id
    if accession is None:
        raise Rejected("atom_accession")
    return Member(cik10(raw_cik, "atom_cik"), accession, _ROLES[role], form,
                  iso_day(filed[0], "atom_filed"), name=name,
                  path=_archive(fields.get(NS + "link"), accession),
                  updated=_updated(fields.get(NS + "updated")))


def decode_atom(requested: int, delivery: Delivery) -> Decoded:
    if type(requested) is not int or not 1 <= requested <= 100:
        raise Rejected("atom_count")
    locator = f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&output=atom&count={requested}"
    pin = admit(delivery, locator, MAX_BYTES)
    if re.search(rb"<!\s*(?:DOCTYPE|ENTITY)\b", pin.raw, flags=re.IGNORECASE):
        raise Rejected("atom_markup")
    try:
        text = pin.raw.decode("utf-8")
        declaration = re.match(r"\ufeff?<\?xml\b[^?]*encoding\s*=\s*['\"]([^'\"]+)['\"]", text)
        if declaration is not None and declaration[1].lower() != "utf-8":
            raise Rejected("encoding")
        root = ET.fromstring(text)
    except UnicodeDecodeError as exc:
        raise Rejected("encoding") from exc
    except ET.ParseError as exc:
        raise Rejected("atom_shape") from exc
    if root.tag != NS + "feed" or any(node.tag not in _FEED_FIELDS for node in root):
        raise Rejected("atom_shape")
    entries = root.findall(NS + "entry")
    if len(entries) > requested:
        raise Rejected("row_limit")
    unique: dict[tuple[str, str, Role], Member] = {}
    for entry in entries:
        add_member(unique, _member(entry))
    return Decoded(pin, VERSION, len(entries), tuple(unique.values()), requested)
