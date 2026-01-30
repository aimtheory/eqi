from __future__ import annotations

from dataclasses import dataclass
import re
import xml.etree.ElementTree as ET


ATOM_NS = "{http://www.w3.org/2005/Atom}"


@dataclass(frozen=True)
class LatestFiling:
    accession: str
    cik: str
    form_type: str
    company_name: str | None
    filed_date: str | None
    updated_at: str | None
    index_url: str | None
    title: str | None


_CIK_RE = re.compile(r"\((\d{10})\)")
_FILED_RE = re.compile(r"<b>Filed:</b>\s*(\d{4}-\d{2}-\d{2})", re.IGNORECASE)
_ACCN_RE = re.compile(r"<b>AccNo:</b>\s*([0-9-]{10,})", re.IGNORECASE)
_STATE_SUFFIX_RE = re.compile(r"\s*[\\/]{1}([A-Z]{2})[\\/]{1}\s*$")


def _normalize_company_name(value: str | None) -> str | None:
    """Normalize noisy issuer suffixes from the SEC Atom feed title parsing.

    Example observed: "US BANCORP \\DE\\" -> "US BANCORP (DE)".
    """
    if not value:
        return None
    s = value.strip()
    m = _STATE_SUFFIX_RE.search(s)
    if m:
        s = _STATE_SUFFIX_RE.sub(f" ({m.group(1)})", s)
    # Remove any leftover backslashes which are not meaningful for display.
    s = s.replace("\\", "")
    s = " ".join(s.split())
    return s or None


def parse_latest_filings_atom(xml_text: str) -> list[LatestFiling]:
    root = ET.fromstring(xml_text)
    filings: list[LatestFiling] = []

    for entry in root.findall(f"{ATOM_NS}entry"):
        title = (entry.findtext(f"{ATOM_NS}title") or "").strip() or None
        updated_at = (entry.findtext(f"{ATOM_NS}updated") or "").strip() or None

        link = entry.find(f"{ATOM_NS}link")
        index_url = link.get("href") if link is not None else None

        category = entry.find(f"{ATOM_NS}category")
        form_type = (category.get("term") if category is not None else None) or ""
        form_type = form_type.strip()

        summary = (entry.findtext(f"{ATOM_NS}summary") or "").strip()
        filed_date = None
        accession = None
        if summary:
            filed_match = _FILED_RE.search(summary)
            if filed_match:
                filed_date = filed_match.group(1)
            accn_match = _ACCN_RE.search(summary)
            if accn_match:
                accession = accn_match.group(1)

        if not accession:
            # Fallback: SEC entry id embeds accession-number=...
            entry_id = (entry.findtext(f"{ATOM_NS}id") or "").strip()
            if "accession-number=" in entry_id:
                accession = entry_id.split("accession-number=", 1)[1]

        cik = ""
        company_name = None
        if title:
            # Best-effort: company name comes after the form prefix and before the (CIK...).
            # Example: "S-3 - ACME CORP (0000123456) (Issuer)"
            rest = title.split(" - ", 1)[1] if " - " in title else title
            cik_match = _CIK_RE.search(rest)
            if cik_match:
                cik = cik_match.group(1)
                company_name = _normalize_company_name(rest[: cik_match.start()].strip() or None)

        if not accession or not form_type or not cik:
            continue

        filings.append(
            LatestFiling(
                accession=accession,
                cik=cik,
                form_type=form_type,
                company_name=company_name,
                filed_date=filed_date,
                updated_at=updated_at,
                index_url=index_url,
                title=title,
            )
        )

    # Deduplicate: the feed may include multiple entries for the same accession (e.g., issuer + filer).
    seen: set[str] = set()
    deduped: list[LatestFiling] = []
    for filing in filings:
        if filing.accession in seen:
            continue
        seen.add(filing.accession)
        deduped.append(filing)
    return deduped
