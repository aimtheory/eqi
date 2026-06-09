from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import html
import re
import time
from typing import Any, Protocol
from xml.etree import ElementTree

from eqi.cache import CacheStore


SEC_TRADING_SUSPENSIONS_RSS_URL = "https://www.sec.gov/enforcement-litigation/trading-suspensions/rss"
SEC_TRADING_SUSPENSIONS_PAGE_URL = "https://www.sec.gov/enforcement-litigation/trading-suspensions?month=All&year=All"

_TICKER_RE = re.compile(r"\(([A-Z][A-Z0-9.\-]{0,9})\)")
_RELEASE_RE = re.compile(r"\b(?:Release\s+No\.\s*)?(34-\d{4,})\b", re.IGNORECASE)
_TAG_RE = re.compile(r"(?is)<[^>]+>")
_ROW_RE = re.compile(r"(?is)<tr[^>]*>(.*?)</tr>")
_CELL_RE = re.compile(r"(?is)<t[dh][^>]*>(.*?)</t[dh]>")


class SecTextClient(Protocol):
    def fetch_text(self, url: str, *, accept: str) -> str: ...


@dataclass(frozen=True)
class TradingSuspensionWatcher:
    rss_url: str = SEC_TRADING_SUSPENSIONS_RSS_URL
    poll_interval_seconds: float = 300.0
    suspension_window_days: int = 14

    def poll_once(self, *, sec: SecTextClient, cache: CacheStore, observed_at: int | None = None) -> int:
        now = int(time.time()) if observed_at is None else int(observed_at)
        text = sec.fetch_text(self.rss_url, accept="application/rss+xml, application/xml, text/xml")
        events = parse_sec_trading_suspensions_rss(
            text.encode("utf-8"),
            observed_at=now,
            suspension_window_days=self.suspension_window_days,
        )
        inserted = 0
        for event in events:
            if cache.upsert_sec_trading_suspension(event):
                inserted += 1
        cache.set_state("sec_suspensions.last_poll_at", now)
        cache.set_state("sec_suspensions.last_poll_seen", len(events))
        cache.set_state("sec_suspensions.last_poll_inserted", inserted)
        return inserted

    def run(self, stop_event: Any, *, settings: Any) -> None:
        from eqi.rate_limiter import TokenBucketRateLimiter
        from eqi.sec_client import SecClient

        while not stop_event.is_set():
            cache = CacheStore(settings.cache_db_path)
            try:
                limiter = TokenBucketRateLimiter(settings.sec_rate_limit_rps)
                sec = SecClient(settings=settings, cache=cache, rate_limiter=limiter)
                self.poll_once(sec=sec, cache=cache)
            except Exception as exc:  # noqa: BLE001 - background worker records error and retries.
                cache.set_state("sec_suspensions.last_error", str(exc))
            finally:
                cache.close()
            stop_event.wait(max(1.0, float(self.poll_interval_seconds)))


def parse_sec_trading_suspensions_rss(
    data: bytes,
    *,
    observed_at: int,
    suspension_window_days: int,
    company_tickers: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    root = ElementTree.fromstring(data.lstrip(b"\xef\xbb\xbf"))
    events: list[dict[str, Any]] = []
    for item in root.findall(".//item"):
        title = _xml_text(item, "title")
        description = _xml_text(item, "description")
        link = _xml_text(item, "link")
        guid = _xml_text(item, "guid")
        pub_date = _xml_text(item, "pubDate")
        text = " ".join(part for part in (title, description) if part)
        effective_at = _parse_rss_date(pub_date) or observed_at
        events.extend(
            _events_from_text(
                text,
                source_id_base=guid or link or title,
                order_url=link,
                source_url=SEC_TRADING_SUSPENSIONS_RSS_URL,
                effective_at=effective_at,
                observed_at=observed_at,
                suspension_window_days=suspension_window_days,
                company_tickers=company_tickers,
            )
        )
    return events


def parse_sec_trading_suspensions_html(
    data: bytes,
    *,
    observed_at: int,
    suspension_window_days: int,
    company_tickers: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    rows = _html_rows(data)
    events: list[dict[str, Any]] = []
    for row in rows:
        respondent = row.get("respondents") or row.get("respondent") or row.get("name") or ""
        if not respondent:
            continue
        effective_at = _parse_page_date(row.get("date") or "") or observed_at
        events.extend(
            _events_from_text(
                respondent,
                source_id_base=respondent,
                order_url="",
                source_url=SEC_TRADING_SUSPENSIONS_PAGE_URL,
                effective_at=effective_at,
                observed_at=observed_at,
                suspension_window_days=suspension_window_days,
                company_tickers=company_tickers,
            )
        )
    return events


def _events_from_text(
    text: str,
    *,
    source_id_base: str,
    order_url: str,
    source_url: str,
    effective_at: int,
    observed_at: int,
    suspension_window_days: int,
    company_tickers: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    cleaned = " ".join(html.unescape(text).split())
    release_no = _first_match(_RELEASE_RE, cleaned)
    company_name = _company_name(cleaned)
    mappings = _symbol_mappings(cleaned, company_name, company_tickers)
    if not mappings:
        mappings = [(None, None, "unmapped")]
    expires_at = effective_at + max(1, suspension_window_days) * 24 * 60 * 60
    events = []
    for symbol, cik, confidence in mappings:
        source_id = source_id_base or release_no or cleaned
        event_key = _event_key(source_id, symbol, company_name, effective_at)
        events.append(
            {
                "event_key": event_key,
                "source": "sec",
                "source_id": str(source_id),
                "symbol": symbol,
                "cik": cik,
                "company_name": company_name,
                "release_no": release_no,
                "order_url": order_url,
                "source_url": source_url,
                "effective_at": effective_at,
                "observed_at": observed_at,
                "expires_at": expires_at,
                "reason_code": "H10",
                "reason_text": cleaned,
                "mapping_confidence": confidence,
                "raw_payload_sha256": hashlib.sha256(cleaned.encode("utf-8")).hexdigest(),
            }
        )
    return events


def _symbol_mappings(
    text: str,
    company_name: str,
    company_tickers: list[dict[str, Any]] | None,
) -> list[tuple[str | None, str | None, str]]:
    seen: set[str] = set()
    mappings: list[tuple[str | None, str | None, str]] = []
    for match in _TICKER_RE.finditer(text):
        symbol = match.group(1).strip().upper()
        if symbol and symbol not in seen:
            seen.add(symbol)
            mappings.append((symbol, None, "explicit_symbol"))
    if mappings or not company_tickers:
        return mappings
    wanted = _normalize_name(company_name)
    if not wanted:
        return mappings
    for row in company_tickers:
        title = _normalize_name(str(row.get("name") or row.get("title") or ""))
        if title == wanted:
            symbol = str(row.get("ticker") or "").strip().upper() or None
            cik = str(row.get("cik") or row.get("cik_str") or "").strip() or None
            if symbol:
                mappings.append((symbol, cik, "company_name_exact"))
            break
    return mappings


def _company_name(text: str) -> str:
    value = re.sub(_RELEASE_RE, "", text)
    value = re.sub(r"(?i)\b(order of )?suspension of trading (for|of)?\b", "", value)
    value = re.sub(r"\([A-Z][A-Z0-9.\-]{0,9}\)", "", value)
    value = re.split(r"(?i)\bsee also\b|\brelease no\.\b|,", value)[0]
    return " ".join(value.strip(" :-").split())


def _normalize_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


def _event_key(source_id: str, symbol: str | None, company_name: str, effective_at: int) -> str:
    payload = "|".join([source_id, symbol or "", company_name, str(effective_at)])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _xml_text(item: ElementTree.Element, tag: str) -> str:
    value = item.findtext(tag) or ""
    return " ".join(html.unescape(value).split())


def _parse_rss_date(value: str) -> int | None:
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.astimezone(timezone.utc).timestamp())


def _parse_page_date(value: str) -> int | None:
    raw = " ".join(value.replace(".", "").split())
    for layout in ("%B %d, %Y", "%b %d, %Y", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(raw, layout).replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            continue
    return None


def _html_rows(data: bytes) -> list[dict[str, str]]:
    matches = _ROW_RE.findall(data.decode("utf-8", errors="ignore"))
    headers: list[str] | None = None
    rows: list[dict[str, str]] = []
    for row_html in matches:
        cells = [_clean_cell(cell) for cell in _CELL_RE.findall(row_html)]
        if not cells:
            continue
        if headers is None:
            headers = [_key(cell) for cell in cells]
            continue
        rows.append({headers[i]: cell for i, cell in enumerate(cells) if i < len(headers)})
    return rows


def _clean_cell(value: str) -> str:
    return " ".join(html.unescape(_TAG_RE.sub(" ", value)).split())


def _key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _first_match(pattern: re.Pattern[str], value: str) -> str | None:
    match = pattern.search(value)
    return match.group(1).upper() if match else None
