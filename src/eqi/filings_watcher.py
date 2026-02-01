from __future__ import annotations

import logging
import threading
import time

import httpx

from eqi.cache import CacheStore
from eqi.config import Settings
from eqi.edgar_feed import parse_latest_filings_atom
from eqi.rate_limiter import TokenBucketRateLimiter
from eqi.sec_client import (
    AUTHORIZED_TAGS,
    OUTSTANDING_TAGS,
    SEC_FACTS_URL,
    SecClient,
    select_latest_fact,
)


LOGGER = logging.getLogger(__name__)


SEC_LATEST_FILINGS_ATOM_URL = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&output=atom&count={count}"

_DILUTION_FORM_PREFIXES = (
    "S-1",
    "S-3",
    "424B",
    "8-K",
    "10-Q",
    "10-K",
    "S-8",
)
_DILUTION_FORM_COMPACT = {
    "DEF14A",
    "DEFA14A",
    "PRE14A",
    "PREM14A",
}


def is_dilution_relevant_form(form_type: str) -> bool:
    ft = (form_type or "").strip().upper()
    if any(ft.startswith(prefix) for prefix in _DILUTION_FORM_PREFIXES):
        return True
    compact = ft.replace(" ", "")
    return compact in _DILUTION_FORM_COMPACT


class FilingsWatcher:
    def __init__(self, settings: Settings, rate_limiter: TokenBucketRateLimiter) -> None:
        self._settings = settings
        self._rate_limiter = rate_limiter

    def poll_once(self, *, sec: SecClient, cache: CacheStore) -> int:
        url = SEC_LATEST_FILINGS_ATOM_URL.format(count=self._settings.edgar_atom_count)
        now = int(time.time())
        xml = sec.fetch_text(url, accept="application/atom+xml")
        filings = parse_latest_filings_atom(xml)
        if not filings:
            cache.set_state("watcher.last_poll_at", now)
            cache.set_state("watcher.last_poll_seen", 0)
            cache.set_state("watcher.last_poll_relevant", 0)
            cache.set_state("watcher.last_poll_inserted", 0)
            LOGGER.info("EDGAR poll complete (seen=0 relevant=0 inserted=0)")
            return 0

        tickers = sec.get_company_tickers()
        ticker_by_cik = {row.get("cik"): row.get("ticker") for row in tickers if row.get("cik")}

        inserted_count = 0
        relevant_count = 0
        latest_updated_at = None
        for filing in filings:
            if filing.updated_at:
                latest_updated_at = max(latest_updated_at or filing.updated_at, filing.updated_at)
            if not is_dilution_relevant_form(filing.form_type):
                continue
            relevant_count += 1

            ticker = ticker_by_cik.get(filing.cik)
            inserted = cache.insert_filing_event(
                {
                    "accession": filing.accession,
                    "cik": filing.cik,
                    "ticker": ticker,
                    "form_type": filing.form_type,
                    "filed_date": filing.filed_date,
                    "updated_at": filing.updated_at,
                    "index_url": filing.index_url,
                    "company_name": filing.company_name,
                    "title": filing.title,
                }
            )
            if inserted is None:
                continue
            inserted_count += 1

            # Best-effort enrichment: fetch share facts for the issuer.
            if ticker:
                try:
                    facts = sec.fetch_json(SEC_FACTS_URL.format(cik=filing.cik))
                    outstanding = select_latest_fact(facts, OUTSTANDING_TAGS)
                    authorized = select_latest_fact(facts, AUTHORIZED_TAGS)
                    as_of_date = None
                    if outstanding and outstanding.as_of:
                        as_of_date = outstanding.as_of
                    elif authorized and authorized.as_of:
                        as_of_date = authorized.as_of
                    cache.update_filing_event_shares(
                        filing.accession,
                        shares_outstanding=outstanding.value if outstanding else None,
                        shares_authorized=authorized.value if authorized else None,
                        as_of_date=as_of_date,
                        tag_used_outstanding=(f"{outstanding.namespace}:{outstanding.tag}" if outstanding else None),
                        tag_used_authorized=(f"{authorized.namespace}:{authorized.tag}" if authorized else None),
                    )
                except httpx.HTTPError:
                    LOGGER.warning(
                        "Failed to enrich shares for %s (%s)",
                        ticker,
                        filing.accession,
                        exc_info=True,
                    )

        cache.set_state("watcher.last_poll_at", now)
        cache.set_state("watcher.last_poll_seen", int(len(filings)))
        cache.set_state("watcher.last_poll_relevant", int(relevant_count))
        cache.set_state("watcher.last_poll_inserted", int(inserted_count))
        if latest_updated_at:
            cache.set_state("watcher.last_poll_latest_updated_at", latest_updated_at)
        if inserted_count > 0:
            cache.set_state("watcher.last_inserted_at", now)

        LOGGER.info(
            "EDGAR poll complete (seen=%s relevant=%s inserted=%s)",
            len(filings),
            relevant_count,
            inserted_count,
        )
        return inserted_count

    def run(self, stop_event: threading.Event) -> None:
        """Poll EDGAR Latest Filings and persist new, dilution-relevant events."""
        cache = CacheStore(self._settings.cache_db_path)
        try:
            with httpx.Client() as http:
                sec = SecClient(
                    settings=self._settings,
                    cache=cache,
                    rate_limiter=self._rate_limiter,
                    fetcher=http.get,
                )
                while not stop_event.is_set():
                    try:
                        self.poll_once(sec=sec, cache=cache)
                    except Exception:
                        LOGGER.warning("Filings watcher iteration failed", exc_info=True)
                    stop_event.wait(self._settings.edgar_poll_interval_seconds)
        finally:
            cache.close()
