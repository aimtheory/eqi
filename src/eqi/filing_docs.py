from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import html
import logging
from pathlib import Path
import re
import threading
import time
from typing import Protocol

import httpx

from eqi.cache import CacheStore, ticker_map_fetcher_for_settings
from eqi.config import Settings
from eqi.extraction import ExtractionPipeline, serialize_extraction_result
from eqi.filings_watcher import is_dilution_relevant_form
from eqi.rate_limiter import TokenBucketRateLimiter
from eqi.sec_client import SecClient


class _TextFetcher(Protocol):
    def fetch_text(self, url: str, *, accept: str) -> str: ...


def _fact_map_from_result(result: object) -> dict[str, object]:
    if hasattr(result, "facts"):
        facts = getattr(result, "facts", [])
        mapped: dict[str, object] = {}
        for fact in facts:
            field = getattr(fact, "field", None)
            value = getattr(fact, "value", None)
            if field:
                mapped[str(field)] = value
        mapped["overall_confidence"] = getattr(result, "overall_confidence", None)
        mapped["extraction_method"] = getattr(result, "extraction_method", None)
        return mapped
    return {}


def _filing_date_from_cache(cache: CacheStore, accession: str) -> str | None:
    event = cache.get_filing_event_by_accession(accession)
    filed_date = event.get("filed_date") if event else None
    filed_text = str(filed_date).strip() if filed_date is not None else ""
    return filed_text or None


LOGGER = logging.getLogger(__name__)

_DOCUMENT_BLOCK_RE = re.compile(r"<DOCUMENT>(.*?)</DOCUMENT>", re.IGNORECASE | re.DOTALL)
_TAG_LINE_RE = re.compile(r"^<([A-Z0-9_]+)>(.*)$", re.IGNORECASE)
_TEXT_BLOCK_RE = re.compile(r"<TEXT>(.*?)</TEXT>", re.IGNORECASE | re.DOTALL)
_SCRIPT_RE = re.compile(r"<script\b.*?>.*?</script>", re.IGNORECASE | re.DOTALL)
_STYLE_RE = re.compile(r"<style\b.*?>.*?</style>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


@dataclass(frozen=True)
class FilingDocPaths:
    storage_dir: Path
    raw_path: Path
    text_path: Path


def cik_to_edgar_path(cik: str) -> str:
    """Convert a 10-digit CIK into the EDGAR Archives path segment.

    EDGAR uses the integer form (no leading zeros) for the /data/{cik}/ segment.
    """
    s = (cik or "").strip()
    if not s:
        raise ValueError("cik required")
    try:
        return str(int(s))
    except ValueError as exc:
        raise ValueError(f"invalid cik: {cik!r}") from exc


def accession_no_dashes(accession: str) -> str:
    s = (accession or "").strip()
    if not s:
        raise ValueError("accession required")
    return s.replace("-", "")


def submission_txt_url(*, cik: str, accession: str) -> str:
    """Build the SEC "complete submission text file" URL for a filing accession."""
    cik_path = cik_to_edgar_path(cik)
    accn_dir = accession_no_dashes(accession)
    accn = (accession or "").strip()
    return f"https://www.sec.gov/Archives/edgar/data/{cik_path}/{accn_dir}/{accn}.txt"


def filing_doc_paths(settings: Settings, *, accession: str) -> FilingDocPaths:
    base = Path(settings.filing_doc_cache_dir)
    accn_dir = accession_no_dashes(accession)
    storage_dir = base / accn_dir
    return FilingDocPaths(
        storage_dir=storage_dir,
        raw_path=storage_dir / "submission.txt",
        text_path=storage_dir / "primary.txt",
    )


def _safe_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8", errors="replace")
    tmp.replace(path)


def _parse_document_block(block: str) -> dict[str, str]:
    meta: dict[str, str] = {}
    # The SEC submission text uses tag-per-line headers.
    for line in (block or "").splitlines():
        line = line.strip()
        if not line.startswith("<") or ">" not in line:
            continue
        m = _TAG_LINE_RE.match(line)
        if not m:
            continue
        tag = (m.group(1) or "").strip().lower()
        val = (m.group(2) or "").strip()
        if tag and val and tag not in meta:
            meta[tag] = val
    return meta


def _strip_html_to_text(value: str) -> str:
    s = value or ""
    s = _SCRIPT_RE.sub(" ", s)
    s = _STYLE_RE.sub(" ", s)
    s = _HTML_TAG_RE.sub(" ", s)
    s = html.unescape(s)
    s = " ".join(s.split())
    return s.strip()


def extract_primary_text(raw_submission: str, *, form_type: str | None) -> tuple[str | None, str | None, str | None]:
    """Extract best-effort plaintext for the filing's primary document.

    Returns: (plaintext, doc_type, filename)
    """
    blocks = _DOCUMENT_BLOCK_RE.findall(raw_submission or "")
    if not blocks:
        return None, None, None

    candidates: list[tuple[str | None, str | None, str]] = []
    for block in blocks:
        meta = _parse_document_block(block)
        doc_type = (meta.get("type") or "").strip()
        filename = (meta.get("filename") or "").strip()
        text_match = _TEXT_BLOCK_RE.search(block)
        text = text_match.group(1) if text_match else ""
        candidates.append((doc_type or None, filename or None, text))

    # Prefer a document whose TYPE matches the filing form (ignoring spaces/case).
    wanted = (form_type or "").strip().upper().replace(" ", "")
    best = None
    if wanted:
        for doc_type, filename, text in candidates:
            dt = (doc_type or "").strip().upper().replace(" ", "")
            if dt == wanted:
                best = (doc_type, filename, text)
                break

    if best is None:
        # Otherwise take the first document; in practice this is commonly the primary filing.
        best = candidates[0]

    doc_type, filename, text = best
    if not text:
        return None, doc_type, filename

    # If it's HTML, strip tags; otherwise still normalize whitespace.
    if "<html" in text.lower() or "<body" in text.lower() or "<table" in text.lower():
        plaintext = _strip_html_to_text(text)
    else:
        plaintext = " ".join(text.split())
    return plaintext or None, doc_type, filename


def compute_backoff_seconds(attempt: int) -> int:
    # Exponential backoff capped at 1 hour.
    attempt = max(1, int(attempt))
    return min(60 * (2 ** (attempt - 1)), 3600)


def fetch_and_cache_filing_document(
    *,
    settings: Settings,
    sec: _TextFetcher,
    cache: CacheStore,
    accession: str,
    cik: str,
) -> None:
    """Fetch the SEC complete submission text file and persist it locally.

    This is shared by the background worker and the on-demand API.
    """
    accession = (accession or "").strip()
    cik = (cik or "").strip()
    if not accession or not cik:
        raise ValueError("accession and cik are required")

    url = submission_txt_url(cik=cik, accession=accession)
    raw = sec.fetch_text(url, accept="text/plain")
    raw_bytes = raw.encode("utf-8", errors="replace")
    digest = sha256(raw_bytes).hexdigest()
    size_bytes = len(raw_bytes)

    event = cache.get_filing_event_by_accession(accession)
    form_type = str(event.get("form_type")) if event else None
    event_ticker = str(event.get("ticker")) if event and event.get("ticker") else None

    paths = filing_doc_paths(settings, accession=accession)
    _safe_write_text(paths.raw_path, raw)

    plaintext, doc_type, filename = extract_primary_text(raw, form_type=form_type)
    text_path: str | None = None
    if plaintext:
        _safe_write_text(paths.text_path, plaintext)
        text_path = str(paths.text_path)

    cache.mark_filing_document_ready(
        accession,
        raw_path=str(paths.raw_path),
        text_path=text_path,
        primary_doc_type=doc_type,
        primary_doc_filename=filename,
        fetched_at=int(time.time()),
        size_bytes=size_bytes,
        sha256=digest,
    )

    if settings.enable_extraction and plaintext:
        try:
            pipeline = ExtractionPipeline(confidence_threshold=float(settings.extraction_confidence_threshold))
            result = pipeline.extract(accession=accession, form_type=form_type or "", text=plaintext)
            serialized = serialize_extraction_result(result)
            cache.update_filing_event_extracted_facts(accession, serialized)

            try:
                from eqi.dilution_schema import DilutionSchema
                from eqi.state_machine import ConvertibleStateMachine, OfferingStateMachine, RegistrationStateMachine, WarrantStateMachine

                schema = DilutionSchema(settings.cache_db_path)
                try:
                    fact_map = _fact_map_from_result(result)
                    offering_sm = OfferingStateMachine(schema)
                    registration_sm = RegistrationStateMachine(schema)
                    warrant_sm = WarrantStateMachine(schema)
                    convertible_sm = ConvertibleStateMachine(schema)
                    form_upper = (form_type or "").strip().upper()

                    filed_date = _filing_date_from_cache(cache, accession)
                    fact_map["form_type"] = form_type or ""
                    fact_map["filed_date"] = filed_date

                    if form_upper in {"S-1", "S-1/A", "RW", "424B1", "424B3", "424B4", "424B5", "8-K"}:
                        offering_sm.process_filing(cik=cik, accession=accession, form_type=form_type or "", filed_date=filed_date, extracted_facts=fact_map)

                    if form_upper in {"S-3", "S-3/A", "8-K", "424B1", "424B3", "424B4", "424B5"}:
                        registration_sm.process_filing(cik=cik, accession=accession, form_type=form_type or "", filed_date=filed_date, extracted_facts=fact_map)

                    if any(key in fact_map for key in ("warrant_exercise_price", "warrant_expiration", "shares_underlying", "warrants_amount", "exercise_price")):
                        warrant_sm.process_issuance(cik=cik, accession=accession, warrant_data=fact_map)

                    if any(key in fact_map for key in ("convertible_principal", "convertible_conversion_price", "conversion_ratio", "maturity_date")):
                        convertible_sm.process_issuance(cik=cik, accession=accession, convertible_data=fact_map, issued_date=filed_date)

                    from eqi.filings_watcher import FilingsWatcher

                    FilingsWatcher.recompute_dilution_score(schema=schema, cik=cik, ticker=event_ticker)
                finally:
                    schema.close()
            except Exception:  # noqa: BLE001
                LOGGER.warning("Filing state machine update failed (accession=%s)", accession, exc_info=True)
        except Exception:  # noqa: BLE001
            LOGGER.warning("Filing document extraction failed (accession=%s)", accession, exc_info=True)


class FilingDocumentWorker:
    """Background worker that caches SEC filing documents into local storage."""

    def __init__(
        self,
        settings: Settings,
        *,
        global_rate_limiter: TokenBucketRateLimiter,
        doc_rate_limiter: TokenBucketRateLimiter,
    ) -> None:
        self._settings = settings
        self._global_rate_limiter = global_rate_limiter
        self._doc_rate_limiter = doc_rate_limiter

    def _init_prefetch_cursor(self, cache: CacheStore) -> None:
        # Only prefetch for events discovered *after* this worker starts.
        if cache.get_state("docs.prefetch.last_event_id") is None:
            cache.set_state("docs.prefetch.last_event_id", cache.max_filing_event_id())

    def _seed_initial_backfill(self, cache: CacheStore) -> int:
        """Optionally enqueue a small recent window on first boot.

        This is intentionally bounded so we don't accidentally download thousands of filings
        and burn the SEC fair-access budget.
        """
        limit = int(getattr(self._settings, "filing_doc_initial_backfill_events", 0) or 0)
        if limit <= 0:
            return 0
        if cache.get_state("docs.initial_backfill.done_at") is not None:
            return 0

        enqueued = 0
        rows = cache.list_filing_events(since_epoch=0, limit=limit)
        for row in rows:
            form_type = str(row.get("form_type") or "")
            if not is_dilution_relevant_form(form_type):
                continue
            # Only enqueue missing docs; do not override existing states.
            if row.get("doc_status") is not None:
                continue
            accession = str(row.get("accession") or "").strip()
            cik = str(row.get("cik") or "").strip()
            if not accession or not cik:
                continue
            paths = filing_doc_paths(self._settings, accession=accession)
            cache.upsert_filing_document_job(
                accession=accession,
                cik=cik,
                submission_url=submission_txt_url(cik=cik, accession=accession),
                storage_dir=str(paths.storage_dir),
            )
            enqueued += 1

        cache.set_state("docs.initial_backfill.done_at", int(time.time()))
        cache.set_state("docs.initial_backfill.enqueued", int(enqueued))
        return enqueued

    def _enqueue_new_events(self, cache: CacheStore) -> int:
        last_id = cache.get_state("docs.prefetch.last_event_id") or 0
        try:
            last_id_int = int(last_id)
        except (TypeError, ValueError):
            last_id_int = 0

        rows = cache.list_filing_events_after_id(after_id=last_id_int, limit=250)
        if not rows:
            return 0

        enqueued = 0
        max_id = last_id_int
        for row in rows:
            event_id = int(row.get("id") or 0)
            max_id = max(max_id, event_id)
            form_type = str(row.get("form_type") or "")
            if not is_dilution_relevant_form(form_type):
                continue
            accession = str(row.get("accession") or "").strip()
            cik = str(row.get("cik") or "").strip()
            if not accession or not cik:
                continue
            paths = filing_doc_paths(self._settings, accession=accession)
            cache.upsert_filing_document_job(
                accession=accession,
                cik=cik,
                submission_url=submission_txt_url(cik=cik, accession=accession),
                storage_dir=str(paths.storage_dir),
            )
            enqueued += 1

        cache.set_state("docs.prefetch.last_event_id", max_id)
        return enqueued

    def _fetch_one(self, *, sec: _TextFetcher, cache: CacheStore) -> bool:
        job = cache.claim_next_filing_document_job(max_attempts=self._settings.filing_doc_max_attempts)
        if not job:
            return False

        accession = str(job.get("accession") or "")
        cik = str(job.get("cik") or "")
        submission_url = str(job.get("submission_url") or "")
        attempts = int(job.get("attempts") or 0)
        if not accession or not cik or not submission_url:
            LOGGER.warning("Skipping malformed doc job: %s", job)
            return False

        # Limit doc downloads independently of the global SEC limiter.
        self._doc_rate_limiter.acquire()

        try:
            fetch_and_cache_filing_document(
                settings=self._settings,
                sec=sec,
                cache=cache,
                accession=accession,
                cik=cik,
            )
            doc = cache.get_filing_document(accession) or {}
            LOGGER.info("Cached filing document (accession=%s bytes=%s)", accession, doc.get("size_bytes") or 0)
            return True
        except httpx.HTTPError as exc:
            msg = str(exc)
            if attempts >= int(self._settings.filing_doc_max_attempts):
                cache.mark_filing_document_failed(accession, error=msg)
                LOGGER.warning("Filing doc fetch failed permanently (accession=%s)", accession, exc_info=True)
            else:
                backoff = compute_backoff_seconds(attempts or 1)
                cache.mark_filing_document_error(accession, error=msg, backoff_seconds=backoff)
                LOGGER.warning(
                    "Filing doc fetch failed (accession=%s backoff=%ss)",
                    accession,
                    backoff,
                    exc_info=True,
                )
            return True
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            if attempts >= int(self._settings.filing_doc_max_attempts):
                cache.mark_filing_document_failed(accession, error=msg)
                LOGGER.warning("Filing doc processing failed permanently (accession=%s)", accession, exc_info=True)
            else:
                backoff = compute_backoff_seconds(attempts or 1)
                cache.mark_filing_document_error(accession, error=msg, backoff_seconds=backoff)
                LOGGER.warning(
                    "Filing doc processing failed (accession=%s backoff=%ss)",
                    accession,
                    backoff,
                    exc_info=True,
                )
            return True

    def run(self, stop_event: threading.Event) -> None:
        cache = CacheStore(
            self._settings.cache_db_path,
            ticker_map_fetcher=ticker_map_fetcher_for_settings(self._settings),
        )
        try:
            self._init_prefetch_cursor(cache)
            try:
                self._seed_initial_backfill(cache)
            except Exception:  # noqa: BLE001
                LOGGER.warning("Doc initial backfill enqueue failed", exc_info=True)
            with httpx.Client() as http:
                sec = SecClient(
                    settings=self._settings,
                    cache=cache,
                    rate_limiter=self._global_rate_limiter,
                    fetcher=http.get,
                )
                LOGGER.info(
                    "Starting filing-doc cache worker (enabled=%s dir=%s doc_rps=%s interval=%ss)",
                    self._settings.enable_filing_doc_cache,
                    self._settings.filing_doc_cache_dir,
                    self._settings.filing_doc_rate_limit_rps,
                    self._settings.filing_doc_worker_interval_seconds,
                )
                while not stop_event.is_set():
                    try:
                        requeued = cache.requeue_stale_filing_document_jobs(
                            stale_after_seconds=self._settings.filing_doc_fetching_stale_seconds
                        )
                        if requeued:
                            LOGGER.info("Requeued stale filing-doc jobs (count=%s)", requeued)
                    except Exception:  # noqa: BLE001
                        LOGGER.warning("Doc stale-job recovery failed", exc_info=True)

                    try:
                        self._enqueue_new_events(cache)
                    except Exception:  # noqa: BLE001
                        LOGGER.warning("Doc prefetch enqueue failed", exc_info=True)

                    did_work = False
                    try:
                        did_work = self._fetch_one(sec=sec, cache=cache)
                    except Exception:  # noqa: BLE001
                        LOGGER.warning("Doc fetch iteration failed", exc_info=True)

                    # When there's active work, iterate quickly. Otherwise back off to reduce CPU.
                    sleep_for = 0.0 if did_work else float(self._settings.filing_doc_worker_interval_seconds)
                    stop_event.wait(max(0.0, sleep_for))
        finally:
            cache.close()
