from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
import logging
import time

import httpx

from eqi.backfill_pipeline import BackfillPipeline, _from_daily_index_entry, _is_relevant_backfill_form
from eqi.cache import CacheStore
from eqi.daily_index import DailyIndexEntry, master_idx_url, parse_master_idx


LOGGER = logging.getLogger(__name__)

CANONICAL_DILUTION_FORM_SCOPE = (
    "S-1",
    "S-1/A",
    "S-3",
    "S-3/A",
    "S-3ASR",
    "F-1",
    "F-1/A",
    "F-3",
    "F-3/A",
    "424B*",
)


@dataclass(frozen=True)
class ReconciliationResult:
    mode: str
    start_date: str
    end_date: str
    daily_lag_days: int
    rolling_days: int
    scanned_days: int
    filings_seen: int
    filings_relevant: int
    filings_existing: int
    filings_inserted: int
    documents_fetched: int
    documents_failed: int
    missing_documents: int
    extraction_failures: int
    manifest_quality_status: str
    stop_the_line: bool


def previous_business_day(anchor: date, *, lag_days: int) -> date:
    remaining = max(1, int(lag_days))
    cur = anchor
    while remaining > 0:
        cur = cur - timedelta(days=1)
        if cur.weekday() < 5:
            remaining -= 1
    return cur


def rolling_window(anchor: date, *, days: int) -> tuple[date, date]:
    end = previous_business_day(anchor, lag_days=1)
    start = end - timedelta(days=max(1, int(days)) - 1)
    return start, end


def _count_extraction_failures(cache: CacheStore, *, start_date: str, end_date: str) -> int:
    manifest = cache.pit_dataset_manifest(source_start=start_date, source_end=end_date)
    missingness = manifest.get("missingness") if isinstance(manifest, dict) else None
    if not isinstance(missingness, dict):
        return 0
    value = missingness.get("rows_missing_extracted_facts")
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


class ReconciliationService:
    def __init__(self, *, cache: CacheStore, pipeline: BackfillPipeline) -> None:
        self._cache = cache
        self._pipeline = pipeline

    def reconcile_range(self, *, start_date: str, end_date: str, mode: str) -> ReconciliationResult:
        start = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
        if end < start:
            raise ValueError("end_date must be >= start_date")

        self._cache.set_state("reconciliation.in_progress", True)
        self._cache.set_state("reconciliation.started_at", int(time.time()))
        self._cache.set_state("reconciliation.mode", mode)
        self._cache.set_state("reconciliation.start_date", start.isoformat())
        self._cache.set_state("reconciliation.end_date", end.isoformat())

        try:
            scanned_days = 0
            filings_seen = 0
            filings_relevant = 0
            filings_existing = 0
            filings_inserted = 0
            documents_fetched = 0
            documents_failed = 0

            cur = start
            while cur <= end:
                idx_url = master_idx_url(cur)
                try:
                    day_text = self._pipeline._fetch_text_with_retry(idx_url, accept="text/plain")
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code in {403, 404}:
                        LOGGER.info("Daily reconciliation index unavailable; skipping day=%s url=%s", cur.isoformat(), idx_url)
                        cur = cur + timedelta(days=1)
                        continue
                    raise
                scanned_days += 1
                entries: list[DailyIndexEntry] = parse_master_idx(day_text)
                for daily_entry in entries:
                    filings_seen += 1
                    entry = _from_daily_index_entry(daily_entry)
                    if not _is_relevant_backfill_form(entry.form_type):
                        continue
                    filings_relevant += 1
                    if self._cache.get_filing_event_by_accession(entry.accession):
                        filings_existing += 1
                    try:
                        inserted, fetched = self._pipeline._process_filing(entry)
                    except httpx.HTTPError:
                        documents_failed += 1
                        LOGGER.warning("Reconciliation repair failed for accession=%s", entry.accession, exc_info=True)
                        continue
                    if inserted:
                        filings_inserted += 1
                    if fetched:
                        documents_fetched += 1
                cur = cur + timedelta(days=1)
        except Exception as exc:
            self._record_failure(mode=mode, error=str(exc), start_date=start.isoformat(), end_date=end.isoformat())
            raise

        docs_backlog = self._cache.filing_document_backlog_summary(
            stale_fetching_after_seconds=int(self._pipeline._settings.filing_doc_fetching_stale_seconds)
        )
        missing_documents = int(docs_backlog.get("backlog") or 0)
        extraction_failures = _count_extraction_failures(self._cache, start_date=start.isoformat(), end_date=end.isoformat())
        manifest = self._cache.pit_dataset_manifest(source_start=start.isoformat(), source_end=end.isoformat())
        quality_status = str(manifest.get("quality_status") or "STOP")
        repair_gaps_remaining = documents_failed > 0 or missing_documents > 0 or extraction_failures > 0
        stop_the_line = bool(manifest.get("stop_the_line")) or repair_gaps_remaining

        result = ReconciliationResult(
            mode=mode,
            start_date=start.isoformat(),
            end_date=end.isoformat(),
            daily_lag_days=int(self._pipeline._settings.reconciliation_daily_lag_days),
            rolling_days=int(self._pipeline._settings.reconciliation_rolling_days),
            scanned_days=scanned_days,
            filings_seen=filings_seen,
            filings_relevant=filings_relevant,
            filings_existing=filings_existing,
            filings_inserted=filings_inserted,
            documents_fetched=documents_fetched,
            documents_failed=documents_failed,
            missing_documents=missing_documents,
            extraction_failures=extraction_failures,
            manifest_quality_status=quality_status,
            stop_the_line=stop_the_line,
        )
        self._record_result(result)
        return result

    def reconcile_daily(self, *, anchor: date | None = None) -> ReconciliationResult:
        effective_anchor = anchor or date.today()
        target = previous_business_day(effective_anchor, lag_days=int(self._pipeline._settings.reconciliation_daily_lag_days))
        return self.reconcile_range(start_date=target.isoformat(), end_date=target.isoformat(), mode="daily_t_plus_one")

    def reconcile_rolling(self, *, anchor: date | None = None) -> ReconciliationResult:
        effective_anchor = anchor or date.today()
        start, end = rolling_window(effective_anchor, days=int(self._pipeline._settings.reconciliation_rolling_days))
        return self.reconcile_range(start_date=start.isoformat(), end_date=end.isoformat(), mode="rolling_repair")

    def reconcile_daily_and_rolling(self, *, anchor: date | None = None) -> dict[str, ReconciliationResult]:
        return {
            "daily": self.reconcile_daily(anchor=anchor),
            "rolling": self.reconcile_rolling(anchor=anchor),
        }

    def _record_result(self, result: ReconciliationResult) -> None:
        now = int(time.time())
        self._cache.set_state("reconciliation.in_progress", False)
        self._cache.set_state("reconciliation.finished_at", now)
        if result.documents_failed == 0 and result.missing_documents == 0 and result.extraction_failures == 0:
            self._cache.set_state("reconciliation.last_successful_repair_at", now)
        self._cache.set_state("reconciliation.last_result", result.__dict__)
        prefix = f"reconciliation.{result.mode}"
        self._cache.set_state(f"{prefix}.finished_at", now)
        self._cache.set_state(f"{prefix}.start_date", result.start_date)
        self._cache.set_state(f"{prefix}.end_date", result.end_date)
        self._cache.set_state(f"{prefix}.filings_seen", result.filings_seen)
        self._cache.set_state(f"{prefix}.filings_relevant", result.filings_relevant)
        self._cache.set_state(f"{prefix}.filings_existing", result.filings_existing)
        self._cache.set_state(f"{prefix}.filings_inserted", result.filings_inserted)
        self._cache.set_state(f"{prefix}.documents_failed", result.documents_failed)
        self._cache.set_state(f"{prefix}.missing_documents", result.missing_documents)
        self._cache.set_state(f"{prefix}.extraction_failures", result.extraction_failures)
        self._cache.set_state(f"{prefix}.manifest_quality_status", result.manifest_quality_status)
        self._cache.set_state(f"{prefix}.stop_the_line", result.stop_the_line)

    def _record_failure(self, *, mode: str, error: str, start_date: str, end_date: str) -> None:
        now = int(time.time())
        self._cache.set_state("reconciliation.in_progress", False)
        self._cache.set_state("reconciliation.finished_at", now)
        self._cache.set_state("reconciliation.last_error", error)
        self._cache.set_state(
            "reconciliation.last_result",
            {
                "mode": mode,
                "start_date": start_date,
                "end_date": end_date,
                "documents_failed": 1,
                "missing_documents": None,
                "extraction_failures": None,
                "manifest_quality_status": "STOP",
                "stop_the_line": True,
            },
        )
