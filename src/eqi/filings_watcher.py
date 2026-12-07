from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from decimal import InvalidOperation
import logging
import threading
import time
from typing import Any, Protocol

import httpx

from eqi.cache import CacheStore, ticker_map_fetcher_for_settings
from eqi.config import Settings
from eqi.daily_index import master_idx_url, parse_master_idx
from eqi.edgar_feed import parse_latest_filings_atom
from eqi.dilution_schema import DilutionSchema
from eqi.price_feed import PriceFeed, create_price_feed
from eqi.rate_limiter import TokenBucketRateLimiter
from eqi.sec_fact_ingestion import COMPANYFACTS_GENERATION, InvalidCompanyFacts, ingest_companyfacts
from eqi.sec_facts import InvalidFact
from eqi.sec_client import (
    AUTHORIZED_TAGS,
    OUTSTANDING_TAGS,
    DuplicateCompanyFactsMember,
    SecClient,
    select_latest_fact,
)


LOGGER = logging.getLogger(__name__)


class _JsonFetcher(Protocol):
    def fetch_companyfacts(self, cik: str) -> Any: ...


def _fetch_companyfacts(*, sec: _JsonFetcher, cache: CacheStore, cik: str) -> Any:
    try:
        facts = sec.fetch_companyfacts(cik)
        ingest_companyfacts(
            history=cache.fact_history(generation=COMPANYFACTS_GENERATION),
            cik=cik,
            payload=facts,
            observed_at=datetime.now(timezone.utc),
        )
        return facts
    except (
        json.JSONDecodeError,
        UnicodeDecodeError,
        InvalidFact,
        DuplicateCompanyFactsMember,
        InvalidOperation,
    ) as error:
        raise InvalidCompanyFacts("source response") from error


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
        self._price_feed = create_price_feed(
            provider=settings.price_feed_provider,
            polygon_api_key=settings.polygon_api_key,
            polygon_base_url=settings.polygon_base_url,
            timeout_seconds=settings.price_feed_timeout_seconds,
        )

    @staticmethod
    def recompute_dilution_score(*, schema: DilutionSchema, cik: str, ticker: str | None, price_feed: PriceFeed | None = None) -> dict[str, object] | None:
        from eqi.dilution_scoring import DilutionScoringEngine

        engine = DilutionScoringEngine(schema, price_feed=price_feed)
        return engine.compute_dilution_rating(cik=cik, ticker=ticker, score_version_id="v1.0")

    def enrich_missing_shares(self, *, sec: _JsonFetcher, cache: CacheStore) -> int:
        """Best-effort enrichment for historical events missing share facts.

        This is primarily used after daily-index backfill, which seeds filing_events
        without companyfacts enrichment. The routine is bounded and rate-limited.
        """
        if not self._settings.enable_shares_enrichment:
            return 0

        now = int(time.time())
        interval = max(1.0, float(self._settings.shares_enrichment_interval_seconds))
        last_run_at = cache.get_state("enrich.shares.last_run_at")
        if last_run_at is not None:
            try:
                if now - int(last_run_at) < interval:
                    return 0
            except (TypeError, ValueError):
                pass

        cache.set_state("enrich.shares.last_run_at", now)
        cache.set_state("enrich.shares.in_progress", True)
        if cache.get_state("enrich.shares.started_at") is None:
            cache.set_state("enrich.shares.started_at", now)

        batch = max(1, int(self._settings.shares_enrichment_batch_ciks))
        ciks = cache.list_ciks_needing_shares_enrichment(limit=batch)
        if not ciks:
            cache.set_state("enrich.shares.in_progress", False)
            cache.set_state("enrich.shares.finished_at", now)
            cache.set_state("enrich.shares.remaining_ciks", 0)
            return 0

        updated_rows_total = 0
        processed_ciks = 0
        for cik in ciks:
            try:
                facts = _fetch_companyfacts(sec=sec, cache=cache, cik=cik)
                outstanding = select_latest_fact(facts, OUTSTANDING_TAGS)
                authorized = select_latest_fact(facts, AUTHORIZED_TAGS)
                if outstanding is None and authorized is None:
                    LOGGER.info("Shares enrichment found no share facts for CIK %s", cik)
                    processed_ciks += 1
                    continue
                as_of_date = None
                if outstanding and outstanding.as_of:
                    as_of_date = outstanding.as_of
                elif authorized and authorized.as_of:
                    as_of_date = authorized.as_of
                updated_rows_total += cache.update_missing_shares_for_cik(
                    cik,
                    shares_outstanding=outstanding.value if outstanding else None,
                    shares_authorized=authorized.value if authorized else None,
                    as_of_date=as_of_date,
                    tag_used_outstanding=(f"{outstanding.namespace}:{outstanding.tag}" if outstanding else None),
                    tag_used_authorized=(f"{authorized.namespace}:{authorized.tag}" if authorized else None),
                )
                processed_ciks += 1
            except (httpx.HTTPError, InvalidCompanyFacts):
                LOGGER.warning("Shares enrichment failed for CIK %s", cik, exc_info=True)

        cache.set_state("enrich.shares.in_progress", False)
        cache.set_state("enrich.shares.last_processed_ciks", processed_ciks)
        cache.set_state("enrich.shares.last_updated_rows", updated_rows_total)
        cache.set_state("enrich.shares.finished_at", int(time.time()))
        cache.set_state("enrich.shares.last_finished_at", int(time.time()))

        prev_ciks = cache.get_state("enrich.shares.total_ciks_processed") or 0
        prev_rows = cache.get_state("enrich.shares.total_rows_updated") or 0
        try:
            cache.set_state("enrich.shares.total_ciks_processed", int(prev_ciks) + processed_ciks)
        except (TypeError, ValueError):
            cache.set_state("enrich.shares.total_ciks_processed", processed_ciks)
        try:
            cache.set_state("enrich.shares.total_rows_updated", int(prev_rows) + updated_rows_total)
        except (TypeError, ValueError):
            cache.set_state("enrich.shares.total_rows_updated", updated_rows_total)

        cache.set_state("enrich.shares.remaining_ciks", cache.count_ciks_needing_shares_enrichment())

        if processed_ciks > 0:
            LOGGER.info(
                "Shares enrichment batch complete (ciks=%s updated_rows=%s remaining_ciks=%s)",
                processed_ciks,
                updated_rows_total,
                cache.get_state("enrich.shares.remaining_ciks"),
            )

        return updated_rows_total

    def backfill_if_empty(self, *, sec: SecClient, cache: CacheStore) -> int:
        """Backfill dilution-relevant filings from EDGAR Daily Index when the store is empty.

        This seeds new environments so the UI/API isn't empty when EDGAR's current feed
        happens to have 0 dilution-relevant forms.
        """
        if not self._settings.backfill_on_start:
            return 0
        if cache.count_filing_events() > 0:
            return 0

        now = int(time.time())
        cache.set_state("backfill.in_progress", True)
        cache.set_state("backfill.started_at", now)

        days = max(1, int(self._settings.backfill_days))
        max_events = max(1, int(self._settings.backfill_max_events))

        tickers = sec.get_company_tickers()
        ticker_by_cik = {row.get("cik"): row.get("ticker") for row in tickers if row.get("cik")}

        inserted_total = 0
        seen_total = 0
        relevant_total = 0
        scanned_days = 0
        latest_filed_date = None

        today = date.today()
        for offset in range(days):
            if inserted_total >= max_events:
                break
            d = today - timedelta(days=offset)
            url = master_idx_url(d)
            try:
                text = sec.fetch_text(url, accept="text/plain")
            except httpx.HTTPError:
                continue
            scanned_days += 1
            entries = parse_master_idx(text)
            seen_total += len(entries)
            for entry in entries:
                if inserted_total >= max_events:
                    break
                if not is_dilution_relevant_form(entry.form_type):
                    continue
                relevant_total += 1
                ticker = ticker_by_cik.get(entry.cik)
                inserted = cache.insert_filing_event(
                    {
                        "accession": entry.accession,
                        "cik": entry.cik,
                        "ticker": ticker,
                        "form_type": entry.form_type,
                        "filed_date": entry.filed_date,
                        # Daily index doesn't expose an updated timestamp; keep it aligned to filed date.
                        "updated_at": entry.filed_date,
                        "index_url": entry.index_url,
                        "company_name": entry.company_name,
                        "title": None,
                    }
                )
                if inserted is None:
                    continue
                inserted_total += 1
                latest_filed_date = max(latest_filed_date or entry.filed_date, entry.filed_date)

        cache.set_state("backfill.in_progress", False)
        cache.set_state("backfill.finished_at", int(time.time()))
        cache.set_state("backfill.days", days)
        cache.set_state("backfill.scanned_days", scanned_days)
        cache.set_state("backfill.seen", seen_total)
        cache.set_state("backfill.relevant", relevant_total)
        cache.set_state("backfill.inserted", inserted_total)
        if latest_filed_date:
            cache.set_state("backfill.latest_filed_date", latest_filed_date)

        LOGGER.info(
            "Backfill complete (days=%s scanned=%s seen=%s relevant=%s inserted=%s max_events=%s)",
            days,
            scanned_days,
            seen_total,
            relevant_total,
            inserted_total,
            max_events,
        )
        return inserted_total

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
        facts_by_cik: dict[str, dict] = {}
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
                    facts = facts_by_cik.get(filing.cik)
                    if facts is None:
                        facts = _fetch_companyfacts(sec=sec, cache=cache, cik=filing.cik)
                        facts_by_cik[filing.cik] = facts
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
                except (httpx.HTTPError, InvalidCompanyFacts):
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
        cache = CacheStore(
            self._settings.cache_db_path,
            ticker_map_fetcher=ticker_map_fetcher_for_settings(self._settings),
        )
        try:
            with httpx.Client() as http:
                sec = SecClient(
                    settings=self._settings,
                    cache=cache,
                    rate_limiter=self._rate_limiter,
                    fetcher=http.get,
                )
                try:
                    self.backfill_if_empty(sec=sec, cache=cache)
                except Exception:
                    LOGGER.warning("Backfill failed", exc_info=True)
                while not stop_event.is_set():
                    try:
                        self.poll_once(sec=sec, cache=cache)
                    except Exception:
                        LOGGER.warning("Filings watcher iteration failed", exc_info=True)
                    try:
                        self.enrich_missing_shares(sec=sec, cache=cache)
                    except Exception:
                        LOGGER.warning("Shares enrichment iteration failed", exc_info=True)
                    stop_event.wait(self._settings.edgar_poll_interval_seconds)
        finally:
            cache.close()
