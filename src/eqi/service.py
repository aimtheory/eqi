from __future__ import annotations

from dataclasses import asdict
from typing import Any

from eqi.countries import COUNTRY_NAME_BY_CODE, normalize_sec_hq_country
from eqi.sec_client import CompanySnapshot, SecClient


class CompanyService:
    def __init__(self, sec_client: SecClient) -> None:
        self._sec_client = sec_client

    def get_company(self, ticker: str) -> dict[str, Any] | None:
        snapshot = self._sec_client.get_company_snapshot(ticker)
        if snapshot is None:
            return None
        payload = asdict(snapshot)
        payload["source"] = {
            "submissions": "https://data.sec.gov/submissions/CIK{}.json".format(snapshot.cik),
            "companyfacts": "https://data.sec.gov/api/xbrl/companyfacts/CIK{}.json".format(snapshot.cik),
        }
        return payload

    def search(self, query: str, limit: int, offset: int) -> list[dict[str, Any]]:
        return self._sec_client.search_companies(query=query, limit=limit, offset=offset)

    def search_hq_countries(self, query: str, limit: int) -> list[dict[str, Any]]:
        q = query.strip().casefold()
        if not q:
            return []

        counts: dict[str, dict[str, Any]] = {
            code: {"code": code, "name": name, "count": 0}
            for code, name in COUNTRY_NAME_BY_CODE.items()
        }
        for snapshot in self._sec_client.cached_company_snapshots():
            country = normalize_sec_hq_country(snapshot.get("hq_country"))
            if country is None:
                continue
            key = country.code
            entry = counts.setdefault(
                key,
                {"code": country.code, "name": country.name, "count": 0},
            )
            entry["count"] = int(entry["count"]) + 1

        matches = [
            entry
            for entry in counts.values()
            if entry["name"].casefold().startswith(q) or q in entry["name"].casefold()
        ]
        matches.sort(key=lambda item: (not item["name"].casefold().startswith(q), -int(item["count"]), item["name"]))
        return matches[:limit]
