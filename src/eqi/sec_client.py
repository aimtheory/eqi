from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import httpx
from typing import Any, Callable

from eqi.cache import CacheStore
from eqi.config import Settings
from eqi.rate_limiter import TokenBucketRateLimiter


SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
SEC_FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"

OUTSTANDING_TAGS = [
    "dei:EntityCommonStockSharesOutstanding",
    "us-gaap:CommonStockSharesOutstanding",
]

AUTHORIZED_TAGS = [
    "us-gaap:CommonStockSharesAuthorized",
    "us-gaap:CommonStockSharesAuthorizedUnlimited",
]


class DuplicateCompanyFactsMember(ValueError):
    def __init__(self, member: str) -> None:
        self.member = member
        super().__init__(f"Duplicate companyfacts object member: {member}")


def _unique_companyfacts_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise DuplicateCompanyFactsMember(key)
        result[key] = value
    return result


@dataclass(frozen=True)
class ShareFact:
    value: float
    as_of: str | None
    filed_at: str | None
    accn: str | None
    tag: str
    namespace: str


@dataclass(frozen=True)
class CompanySnapshot:
    cik: str
    name: str
    ticker: str
    hq_country: str | None
    shares_outstanding: float | None
    shares_authorized: float | None
    as_of_date: str | None
    tag_used_outstanding: str | None
    tag_used_authorized: str | None
    filed_at_outstanding: str | None
    filed_at_authorized: str | None


class SecClient:
    def __init__(
        self,
        settings: Settings,
        cache: CacheStore,
        rate_limiter: TokenBucketRateLimiter | None = None,
        fetcher: Callable[..., httpx.Response] | None = None,
    ) -> None:
        self._settings = settings
        self._cache = cache
        self._rate_limiter = rate_limiter
        self._fetcher = fetcher or httpx.get

    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": self._settings.sec_user_agent,
            "Accept": "application/json",
            "Accept-Encoding": "gzip, deflate",
        }

    def _fetch_response(self, url: str) -> httpx.Response:
        if self._rate_limiter is not None:
            self._rate_limiter.acquire()
        response = self._fetcher(
            url,
            headers=self._headers(),
            timeout=self._settings.sec_timeout_seconds,
        )
        response.raise_for_status()
        return response

    def fetch_json(self, url: str) -> Any:
        return self._fetch_response(url).json()

    def fetch_companyfacts(self, cik: str) -> Any:
        response = self._fetch_response(SEC_FACTS_URL.format(cik=cik))
        if response.status_code != 200 or "Content-Range" in response.headers:
            raise httpx.HTTPStatusError(
                "Companyfacts requires a complete, non-ranged HTTP 200 response",
                request=response.request,
                response=response,
            )
        return response.json(
            parse_float=Decimal,
            parse_int=Decimal,
            object_pairs_hook=_unique_companyfacts_object,
        )

    def fetch_text(self, url: str, *, accept: str) -> str:
        if self._rate_limiter is not None:
            self._rate_limiter.acquire()
        headers = self._headers()
        headers["Accept"] = accept
        response = self._fetcher(
            url,
            headers=headers,
            timeout=self._settings.sec_timeout_seconds,
        )
        response.raise_for_status()
        return response.text

    def fetch_bytes(self, url: str, *, accept: str) -> bytes:
        if self._rate_limiter is not None:
            self._rate_limiter.acquire()
        headers = self._headers()
        headers["Accept"] = accept
        response = self._fetcher(
            url,
            headers=headers,
            timeout=self._settings.sec_timeout_seconds,
        )
        response.raise_for_status()
        return bytes(response.content)

    def get_company_tickers(self) -> list[dict[str, Any]]:
        cache_key = "sec:company_tickers"
        cached = self._cache.get_json(cache_key)
        if cached:
            return cached
        data = self.fetch_json(SEC_TICKERS_URL)
        items: list[dict[str, Any]] = []
        for entry in data.values():
            items.append(
                {
                    "cik": str(entry.get("cik_str")).zfill(10),
                    "ticker": str(entry.get("ticker", "")).upper(),
                    "name": entry.get("title", ""),
                }
            )
        self._cache.set_json(cache_key, items, self._settings.tickers_cache_ttl_seconds)
        return items

    def lookup_cik(self, ticker: str) -> dict[str, Any] | None:
        ticker = ticker.upper().strip()
        for entry in self.get_company_tickers():
            if entry.get("ticker") == ticker:
                return entry
        return None

    def search_companies(self, query: str, limit: int, offset: int) -> list[dict[str, Any]]:
        query = query.strip().lower()
        if not query:
            return []
        matches = [
            entry
            for entry in self.get_company_tickers()
            if query in entry.get("ticker", "").lower()
            or query in entry.get("name", "").lower()
        ]
        return matches[offset : offset + limit]

    def cached_company_snapshots(self) -> list[dict[str, Any]]:
        return self._cache.cached_company_snapshots()

    def get_company_snapshot(self, ticker: str) -> CompanySnapshot | None:
        ticker_entry = self.lookup_cik(ticker)
        if not ticker_entry:
            return None
        cik = ticker_entry["cik"]
        cache_key = f"company:{cik}"
        cached = self._cache.get_json(cache_key)
        if cached:
            return CompanySnapshot(**cached)

        submissions = self.fetch_json(SEC_SUBMISSIONS_URL.format(cik=cik))
        facts = self.fetch_json(SEC_FACTS_URL.format(cik=cik))

        name = submissions.get("name") or ticker_entry.get("name") or ticker.upper()
        hq_country = pick_hq_country(submissions)

        outstanding_fact = select_latest_fact(facts, OUTSTANDING_TAGS)
        authorized_fact = select_latest_fact(facts, AUTHORIZED_TAGS)

        as_of_date = None
        if outstanding_fact and outstanding_fact.as_of:
            as_of_date = outstanding_fact.as_of
        elif authorized_fact and authorized_fact.as_of:
            as_of_date = authorized_fact.as_of

        snapshot = CompanySnapshot(
            cik=cik,
            name=name,
            ticker=ticker.upper(),
            hq_country=hq_country,
            shares_outstanding=outstanding_fact.value if outstanding_fact else None,
            shares_authorized=authorized_fact.value if authorized_fact else None,
            as_of_date=as_of_date,
            tag_used_outstanding=f"{outstanding_fact.namespace}:{outstanding_fact.tag}" if outstanding_fact else None,
            tag_used_authorized=f"{authorized_fact.namespace}:{authorized_fact.tag}" if authorized_fact else None,
            filed_at_outstanding=outstanding_fact.filed_at if outstanding_fact else None,
            filed_at_authorized=authorized_fact.filed_at if authorized_fact else None,
        )
        self._cache.set_json(cache_key, snapshot.__dict__, self._settings.cache_ttl_seconds)
        return snapshot


def pick_hq_country(submissions: dict[str, Any]) -> str | None:
    addresses = submissions.get("addresses", {})
    for key in ("business", "mailing"):
        address = addresses.get(key) or {}
        country = address.get("stateOrCountryDescription") or address.get("stateOrCountry")
        if country:
            return country
    return None


def parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def candidate_sort_key(entry: dict[str, Any]) -> tuple[int, int]:
    end_date = parse_date(entry.get("end"))
    filed_date = parse_date(entry.get("filed"))
    end_ord = end_date.toordinal() if end_date else 0
    filed_ord = filed_date.toordinal() if filed_date else 0
    return (end_ord, filed_ord)


def select_latest_fact(facts: dict[str, Any], tags: list[str]) -> ShareFact | None:
    candidates: list[dict[str, Any]] = []
    for namespaced_tag in tags:
        if ":" not in namespaced_tag:
            continue
        namespace, tag = namespaced_tag.split(":", 1)
        tag_node = (
            facts.get("facts", {})
            .get(namespace, {})
            .get(tag, {})
            .get("units", {})
            .get("shares", [])
        )
        for entry in tag_node:
            value = entry.get("val")
            if not isinstance(value, (int, float, Decimal)):
                continue
            candidates.append(
                {
                    "value": float(value),
                    "end": entry.get("end"),
                    "filed": entry.get("filed"),
                    "accn": entry.get("accn"),
                    "tag": tag,
                    "namespace": namespace,
                }
            )
    if not candidates:
        return None

    best = max(candidates, key=candidate_sort_key)
    return ShareFact(
        value=best["value"],
        as_of=best.get("end") or best.get("filed"),
        filed_at=best.get("filed"),
        accn=best.get("accn"),
        tag=best["tag"],
        namespace=best["namespace"],
    )
