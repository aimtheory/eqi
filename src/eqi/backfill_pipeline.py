from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import logging
from pathlib import Path
from typing import Any, Iterable
from typing import Protocol

import httpx

from eqi.cache import CacheStore
from eqi.config import Settings
from eqi.daily_index import DailyIndexEntry, master_idx_url, parse_master_idx
from eqi.dilution_schema import DilutionSchema
from eqi.filing_docs import compute_backoff_seconds, fetch_and_cache_filing_document, filing_doc_paths, submission_txt_url
from eqi.price_feed import create_price_feed
from eqi.rate_limiter import TokenBucketRateLimiter
from eqi.sec_client import SecClient


LOGGER = logging.getLogger(__name__)

CHECKPOINT_YEAR_KEY = "backfill_pipeline.last_year"
CHECKPOINT_MONTH_KEY = "backfill_pipeline.last_month"
CHECKPOINT_RANGE_START_KEY = "backfill_pipeline.range_start"
CHECKPOINT_RANGE_END_KEY = "backfill_pipeline.range_end"
CHECKPOINT_UPDATED_AT_KEY = "backfill_pipeline.updated_at"


class HistoricalRepairAlreadyRunning(RuntimeError):
    """Raised when a bounded historical repair run is already active."""


@dataclass(frozen=True)
class BackfillIndexEntry:
    cik: str
    company_name: str
    form_type: str
    filed_date: str
    accession: str


@dataclass(frozen=True)
class BackfillResult:
    start_date: str
    end_date: str
    months_processed: int
    filings_seen: int
    filings_relevant: int
    filings_inserted: int
    documents_fetched: int
    documents_failed: int
    scores_updated: int
    resumed_from_year: int | None = None
    resumed_from_month: int | None = None
    max_months_per_run: int | None = None
    stopped_after_max_months: bool = False
    remaining_months_estimate: int = 0


class _TextClient(Protocol):
    def fetch_text(self, url: str, *, accept: str) -> str: ...


class _AcquireLimiter(Protocol):
    def acquire(self, tokens: float = 1.0) -> None: ...


class _RateLimitedTextClient:
    def __init__(self, client: _TextClient, limiter: _AcquireLimiter) -> None:
        self._client = client
        self._limiter = limiter

    def fetch_text(self, url: str, *, accept: str) -> str:
        self._limiter.acquire()
        return self._client.fetch_text(url, accept=accept)


def monthly_master_idx_url(year: int, month: int) -> str:
    """Return the first daily master index URL for a month.

    Kept for compatibility with tests/importers; SEC does not expose the
    previously assumed /Archives/edgar/monthly/YYYY-MM-master.idx endpoint.
    Historical backfill scans daily-index master files instead.
    """

    return master_idx_url(date(int(year), int(month), 1))


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"invalid ISO date: {value!r}") from exc


def _month_start(value: date) -> date:
    return value.replace(day=1)


def _next_month(value: date) -> date:
    if value.month == 12:
        return date(value.year + 1, 1, 1)
    return date(value.year, value.month + 1, 1)


def _iter_months(start_date: date, end_date: date) -> Iterable[date]:
    cur = _month_start(start_date)
    end = _month_start(end_date)
    while cur <= end:
        yield cur
        cur = _next_month(cur)


def _iter_days(start_date: date, end_date: date) -> Iterable[date]:
    cur = start_date
    while cur <= end_date:
        yield cur
        cur = cur + timedelta(days=1)


def _normalize_form_type(form_type: str) -> str:
    return (form_type or "").strip().upper().replace(" ", "")


def _is_relevant_backfill_form(form_type: str) -> bool:
    form = _normalize_form_type(form_type)
    if not form:
        return False
    if form in {"S-1", "S-1/A", "S-3", "S-3/A", "S-3ASR", "F-1", "F-1/A", "F-3", "F-3/A"}:
        return True
    if form.startswith("424B"):
        return True
    return False


def _accession_from_raw(value: str) -> str:
    raw = (value or "").strip()
    if not raw:
        return ""
    if "/" in raw:
        raw = raw.rsplit("/", 1)[-1]
    if raw.lower().endswith(".txt"):
        raw = raw[:-4]
    return raw


def parse_monthly_master_idx(text: str) -> list[BackfillIndexEntry]:
    lines = (text or "").splitlines()
    start = None
    for i, line in enumerate(lines):
        if line.strip().startswith("CIK|Company Name|Form Type|Date Filed|Accession"):
            start = i + 2
            break
        if line.strip().startswith("CIK|Company Name|Form Type|Date Filed|File Name"):
            start = i + 2
            break
    if start is None:
        start = 0

    out: list[BackfillIndexEntry] = []
    for line in lines[start:]:
        if not line or "|" not in line:
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) < 5:
            continue
        cik_raw, company_name, form_type, filed_date, accession_raw = parts[:5]
        cik = str(cik_raw).strip().zfill(10)
        company_name = company_name.strip()
        form_type = _normalize_form_type(form_type)
        filed_date = filed_date.strip()
        accession = _accession_from_raw(accession_raw)
        if not cik or not company_name or not form_type or not filed_date or not accession:
            continue
        out.append(
            BackfillIndexEntry(
                cik=cik,
                company_name=company_name,
                form_type=form_type,
                filed_date=filed_date,
                accession=accession,
            )
        )
    return out


def _from_daily_index_entry(entry: DailyIndexEntry) -> BackfillIndexEntry:
    return BackfillIndexEntry(
        cik=entry.cik,
        company_name=entry.company_name,
        form_type=_normalize_form_type(entry.form_type),
        filed_date=entry.filed_date,
        accession=entry.accession,
    )


class BackfillPipeline:
    def __init__(self, cache: CacheStore, schema: DilutionSchema, settings: Settings) -> None:
        self._cache = cache
        self._schema = schema
        self._settings = settings
        self._price_feed = create_price_feed(
            provider=settings.price_feed_provider,
            polygon_api_key=settings.polygon_api_key,
            polygon_base_url=settings.polygon_base_url,
            timeout_seconds=settings.price_feed_timeout_seconds,
        )
        rate = min(5.0, max(0.1, float(settings.backfill_rate_limit_rps)))
        self._rate_limiter: _AcquireLimiter = TokenBucketRateLimiter(rate_per_sec=rate, capacity=rate)
        self._sec: Any = SecClient(settings=settings, cache=cache, rate_limiter=None)

    def _month_payload(self, month_start: date) -> tuple[int, int]:
        return month_start.year, month_start.month

    def _checkpoint(self, month_start: date, *, start_date: str, end_date: str) -> None:
        self._cache.set_state(CHECKPOINT_YEAR_KEY, int(month_start.year))
        self._cache.set_state(CHECKPOINT_MONTH_KEY, int(month_start.month))
        self._cache.set_state(CHECKPOINT_RANGE_START_KEY, start_date)
        self._cache.set_state(CHECKPOINT_RANGE_END_KEY, end_date)
        self._cache.set_state(CHECKPOINT_UPDATED_AT_KEY, int(datetime.now(tz=timezone.utc).timestamp()))

    def _load_checkpoint(self) -> tuple[int | None, int | None, str | None, str | None]:
        year = self._cache.get_state(CHECKPOINT_YEAR_KEY)
        month = self._cache.get_state(CHECKPOINT_MONTH_KEY)
        start_date = self._cache.get_state(CHECKPOINT_RANGE_START_KEY)
        end_date = self._cache.get_state(CHECKPOINT_RANGE_END_KEY)
        try:
            year_i = int(year) if year is not None else None
            month_i = int(month) if month is not None else None
        except (TypeError, ValueError):
            year_i = None
            month_i = None
        return year_i, month_i, str(start_date) if start_date else None, str(end_date) if end_date else None

    def _fetch_text_with_retry(self, url: str, *, accept: str, max_attempts: int = 3) -> str:
        last_error: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                return _RateLimitedTextClient(self._sec, self._rate_limiter).fetch_text(url, accept=accept)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in {403, 404}:
                    raise
                last_error = exc
                if attempt >= max_attempts:
                    break
                backoff_seconds = compute_backoff_seconds(attempt)
                LOGGER.warning("SEC fetch failed (attempt=%s url=%s backoff=%ss)", attempt, url, backoff_seconds, exc_info=True)
                import time

                time.sleep(backoff_seconds)
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt >= max_attempts:
                    break
                backoff_seconds = compute_backoff_seconds(attempt)
                LOGGER.warning("SEC fetch failed (attempt=%s url=%s backoff=%ss)", attempt, url, backoff_seconds, exc_info=True)
                import time

                time.sleep(backoff_seconds)
        assert last_error is not None
        raise last_error

    def _process_filing(self, entry: BackfillIndexEntry) -> tuple[bool, bool]:
        current_event = self._cache.get_filing_event_by_accession(entry.accession)
        inserted = False
        if current_event is None:
            indexed = self._cache.insert_filing_event(
                {
                    "accession": entry.accession,
                    "cik": entry.cik,
                    "ticker": None,
                    "form_type": entry.form_type,
                    "filed_date": entry.filed_date,
                    "updated_at": entry.filed_date,
                    "index_url": submission_txt_url(cik=entry.cik, accession=entry.accession),
                    "company_name": entry.company_name,
                    "title": None,
                }
            )
            if indexed is None:
                return False, False
            inserted = True
            current_event = self._cache.get_filing_event_by_accession(entry.accession)

        self._cache.upsert_filing_document_job(
            accession=entry.accession,
            cik=entry.cik,
            submission_url=submission_txt_url(cik=entry.cik, accession=entry.accession),
            storage_dir=str(filing_doc_paths(self._settings, accession=entry.accession).storage_dir),
        )

        fetched = False
        doc = self._cache.get_filing_document(entry.accession)
        if not doc or doc.get("status") != "ready" or not doc.get("text_path"):
            fetch_and_cache_filing_document(
                settings=self._settings,
                sec=_RateLimitedTextClient(self._sec, self._rate_limiter),
                cache=self._cache,
                accession=entry.accession,
                cik=entry.cik,
            )
            fetched = True

        doc = self._cache.get_filing_document(entry.accession)
        text_path = str(doc.get("text_path") or "") if doc else ""
        raw_path = str(doc.get("raw_path") or "") if doc else ""
        payload_text = ""
        for path_value in (text_path, raw_path):
            if path_value and Path(path_value).is_file():
                payload_text = Path(path_value).read_text(encoding="utf-8", errors="replace")
                break

        current_event = self._cache.get_filing_event_by_accession(entry.accession)
        needs_extraction = current_event is None or not current_event.get("extracted_facts_json")
        if payload_text and needs_extraction:
            try:
                from eqi.dilution_scoring import DilutionScoringEngine
                from eqi.extraction import ExtractionPipeline, serialize_extraction_result
                from eqi.state_machine import ConvertibleStateMachine, OfferingStateMachine, RegistrationStateMachine, WarrantStateMachine

                extracted = ExtractionPipeline(confidence_threshold=float(self._settings.extraction_confidence_threshold)).extract(
                    accession=entry.accession,
                    form_type=entry.form_type,
                    text=payload_text,
                )
                self._cache.update_filing_event_extracted_facts(entry.accession, serialize_extraction_result(extracted))
                facts = {fact.field: fact.value for fact in extracted.facts}
                facts["form_type"] = entry.form_type
                facts["filed_date"] = entry.filed_date
                facts["overall_confidence"] = extracted.overall_confidence
                facts["extraction_method"] = extracted.extraction_method
                OfferingStateMachine(self._schema).process_filing(
                    cik=entry.cik,
                    accession=entry.accession,
                    form_type=entry.form_type,
                    filed_date=entry.filed_date,
                    extracted_facts=facts,
                )
                RegistrationStateMachine(self._schema).process_filing(
                    cik=entry.cik,
                    accession=entry.accession,
                    form_type=entry.form_type,
                    filed_date=entry.filed_date,
                    extracted_facts=facts,
                )
                if any(key in facts for key in ("warrant_exercise_price", "warrant_expiration", "shares_underlying", "warrants_amount", "exercise_price")):
                    WarrantStateMachine(self._schema).process_issuance(entry.cik, entry.accession, facts)
                if any(key in facts for key in ("convertible_principal", "convertible_conversion_price", "conversion_ratio", "maturity_date")):
                    ConvertibleStateMachine(self._schema).process_issuance(entry.cik, entry.accession, facts, issued_date=entry.filed_date)
                DilutionScoringEngine(self._schema, price_feed=self._price_feed).compute_dilution_rating(entry.cik, None, "v1.0")
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Backfill extraction repair failed for accession=%s", entry.accession, exc_info=True)
                self._cache.mark_filing_document_error(
                    entry.accession,
                    error=str(exc),
                    backoff_seconds=compute_backoff_seconds(1),
                )

        return inserted, fetched

    def _record_run_start(self, *, start_date: str, end_date: str, max_months: int | None) -> None:
        if not self._cache.try_start_historical_repair_run(
            start_date=start_date,
            end_date=end_date,
            max_months=max_months or 1,
            lease_ttl_seconds=int(self._settings.backfill_repair_lease_ttl_seconds),
        ):
            raise HistoricalRepairAlreadyRunning("historical repair is already running")

    def _record_run_finish(self, result: BackfillResult) -> None:
        now = int(datetime.now(tz=timezone.utc).timestamp())
        self._cache.set_state("historical_repair.in_progress", False)
        self._cache.set_state("historical_repair.finished_at", now)
        self._cache.set_state("historical_repair.heartbeat_at", now)
        self._cache.set_state("historical_repair.last_error", None)
        self._cache.set_state("historical_repair.last_result", result.__dict__)

    def _record_run_failure(self, *, start_date: str, end_date: str, error: str, max_months: int | None) -> None:
        now = int(datetime.now(tz=timezone.utc).timestamp())
        self._cache.set_state("historical_repair.in_progress", False)
        self._cache.set_state("historical_repair.finished_at", now)
        self._cache.set_state("historical_repair.heartbeat_at", now)
        self._cache.set_state("historical_repair.last_error", error)
        self._cache.set_state(
            "historical_repair.last_result",
            {
                "start_date": start_date,
                "end_date": end_date,
                "max_months_per_run": max_months,
                "documents_failed": 1,
                "stopped_after_max_months": False,
            },
        )

    def _process_month(self, month_start: date, *, start_date: str, end_date: str) -> BackfillResult:
        year, month = self._month_payload(month_start)
        requested_start = _parse_date(start_date)
        requested_end = _parse_date(end_date)
        month_end = _next_month(month_start) - timedelta(days=1)
        scan_start = max(month_start, requested_start)
        scan_end = min(month_end, requested_end)
        self._cache.set_state("historical_repair.current_month", month_start.isoformat())
        self._cache.heartbeat_historical_repair_run()

        filings_seen = 0
        filings_relevant = 0
        filings_inserted = 0
        documents_fetched = 0
        documents_failed = 0

        for day in _iter_days(scan_start, scan_end):
            self._cache.heartbeat_historical_repair_run()
            idx_url = master_idx_url(day)
            try:
                day_text = self._fetch_text_with_retry(idx_url, accept="text/plain")
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in {403, 404}:
                    LOGGER.info("Daily master index unavailable; skipping day=%s url=%s", day.isoformat(), idx_url)
                    continue
                raise
            entries = [_from_daily_index_entry(entry) for entry in parse_master_idx(day_text)]
            for entry in entries:
                filings_seen += 1
                if not _is_relevant_backfill_form(entry.form_type):
                    continue
                filings_relevant += 1
                try:
                    inserted, fetched = self._process_filing(entry)
                    if inserted:
                        filings_inserted += 1
                    if fetched:
                        documents_fetched += 1
                except httpx.HTTPError:
                    documents_failed += 1
                    LOGGER.warning("Backfill failed for accession=%s", entry.accession, exc_info=True)
                    self._cache.mark_filing_document_error(
                        entry.accession,
                        error="SEC fetch failed",
                        backoff_seconds=compute_backoff_seconds(1),
                    )
                    continue

                if filings_relevant % 100 == 0:
                    LOGGER.info(
                        "Backfill progress month=%s filings_seen=%s relevant=%s inserted=%s docs_fetched=%s failures=%s",
                        month_start.isoformat(),
                        filings_seen,
                        filings_relevant,
                        filings_inserted,
                        documents_fetched,
                        documents_failed,
                    )

        self._checkpoint(month_start, start_date=start_date, end_date=end_date)
        LOGGER.info(
            "Backfill month complete month=%s seen=%s relevant=%s inserted=%s fetched=%s failures=%s",
            month_start.isoformat(),
            filings_seen,
            filings_relevant,
            filings_inserted,
            documents_fetched,
            documents_failed,
        )
        return BackfillResult(
            start_date=start_date,
            end_date=end_date,
            months_processed=1,
            filings_seen=filings_seen,
            filings_relevant=filings_relevant,
            filings_inserted=filings_inserted,
            documents_fetched=documents_fetched,
            documents_failed=documents_failed,
            scores_updated=documents_fetched,
        )

    def backfill_month(self, year: int, month: int) -> BackfillResult:
        month_start = date(int(year), int(month), 1)
        month_end = _next_month(month_start) - timedelta(days=1)
        return self.backfill_range(month_start.isoformat(), month_end.isoformat())

    def backfill_range(self, start_date: str, end_date: str, *, max_months: int | None = None, resume: bool = False) -> BackfillResult:
        start = _parse_date(start_date)
        end = _parse_date(end_date)
        if end < start:
            raise ValueError("end_date must be >= start_date")
        max_months_i = int(max_months) if max_months is not None else int(self._settings.backfill_max_months_per_run)
        if max_months_i <= 0:
            max_months_i = 1

        resumed_year, resumed_month, _, _ = self._load_checkpoint() if resume else (None, None, None, None)
        total = BackfillResult(
            start_date=start.isoformat(),
            end_date=end.isoformat(),
            months_processed=0,
            filings_seen=0,
            filings_relevant=0,
            filings_inserted=0,
            documents_fetched=0,
            documents_failed=0,
            scores_updated=0,
            resumed_from_year=resumed_year,
            resumed_from_month=resumed_month,
            max_months_per_run=max_months_i,
        )

        month_starts = list(_iter_months(start, end))
        if resumed_year is not None and resumed_month is not None:
            resume_anchor = date(resumed_year, resumed_month, 1)
            month_starts = [m for m in month_starts if m > resume_anchor]

        self._record_run_start(start_date=start.isoformat(), end_date=end.isoformat(), max_months=max_months_i)
        try:
            for month_start in month_starts[:max_months_i]:
                month_result = self._process_month(month_start, start_date=start.isoformat(), end_date=end.isoformat())
                total = BackfillResult(
                    start_date=total.start_date,
                    end_date=total.end_date,
                    months_processed=total.months_processed + month_result.months_processed,
                    filings_seen=total.filings_seen + month_result.filings_seen,
                    filings_relevant=total.filings_relevant + month_result.filings_relevant,
                    filings_inserted=total.filings_inserted + month_result.filings_inserted,
                    documents_fetched=total.documents_fetched + month_result.documents_fetched,
                    documents_failed=total.documents_failed + month_result.documents_failed,
                    scores_updated=total.scores_updated + month_result.scores_updated,
                    resumed_from_year=total.resumed_from_year,
                    resumed_from_month=total.resumed_from_month,
                    max_months_per_run=max_months_i,
                    stopped_after_max_months=len(month_starts) > max_months_i,
                    remaining_months_estimate=max(0, len(month_starts) - (total.months_processed + month_result.months_processed)),
                )
        except Exception as exc:
            self._record_run_failure(start_date=start.isoformat(), end_date=end.isoformat(), error=str(exc), max_months=max_months_i)
            raise

        self._record_run_finish(total)
        return total

    def resume_backfill(self, *, max_months: int | None = None) -> BackfillResult:
        _, _, stored_start, stored_end = self._load_checkpoint()
        start_date = stored_start or getattr(self._settings, "backfill_start_date", "2021-01-01")
        end_date = stored_end or getattr(self._settings, "backfill_end_date", None) or date.today().isoformat()
        return self.backfill_range(start_date, end_date, max_months=max_months, resume=True)
