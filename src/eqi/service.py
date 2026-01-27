from __future__ import annotations

from dataclasses import asdict
from typing import Any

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
