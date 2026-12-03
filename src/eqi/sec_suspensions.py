from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import html
from io import BytesIO
import re
import time
from typing import Any, Callable, Protocol
from xml.etree import ElementTree

from pypdf import PdfReader

from eqi.cache import CacheStore, ticker_map_fetcher_for_settings


SEC_TRADING_SUSPENSIONS_RSS_URL = "https://www.sec.gov/enforcement-litigation/trading-suspensions/rss"
SEC_TRADING_SUSPENSIONS_PAGE_URL = "https://www.sec.gov/enforcement-litigation/trading-suspensions?month=All&year=All"

_TICKER_RE = re.compile(r"\(([A-Z][A-Z0-9.\-]{0,9})\)")
_CIK_RE = re.compile(r"\bCIK(?:\s+No\.)?\s*(?:#|:)?\s*(\d{1,10})\b", re.IGNORECASE)
_SYMBOL_LABEL_RE = re.compile(
    r"(?i)\b(?:trading\s+symbol|ticker\s+symbol|stock\s+symbol)\s*(?:is|:)?\s*[\"'\u201c\u201d]?\s*([A-Z][A-Z0-9.\-]{0,9})"
)
_EXCHANGE_SYMBOL_RE = re.compile(
    r"(?is)\b(?:listed|quoted|traded)\b.{0,160}?\b(?:under|with)\s+(?:the\s+)?symbol\s+[\"'\u201c\u201d]?\s*([A-Z][A-Z0-9.\-]{0,9})"
)
_RELEASE_RE = re.compile(r"\b(?:Release\s+No\.\s*)?(34-\d{4,})\b", re.IGNORECASE)
_TAG_RE = re.compile(r"(?is)<[^>]+>")
_ROW_RE = re.compile(r"(?is)<tr[^>]*>(.*?)</tr>")
_CELL_RE = re.compile(r"(?is)<t[dh][^>]*>(.*?)</t[dh]>")
_SYMBOL_STOPWORDS = {
    "AMEX",
    "CIK",
    "COMMISSION",
    "EXCHANGE",
    "INC",
    "LLC",
    "LTD",
    "NASDAQ",
    "NYSE",
    "ORDER",
    "OTC",
    "SEC",
    "THE",
}


class SecTextClient(Protocol):
    def fetch_text(self, url: str, *, accept: str) -> str: ...
    def fetch_bytes(self, url: str, *, accept: str) -> bytes: ...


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
            order_text_fetcher=lambda url: _fetch_order_pdf_text(sec, url),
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
            cache = CacheStore(
                settings.cache_db_path,
                ticker_map_fetcher=ticker_map_fetcher_for_settings(settings),
            )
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
    order_text_by_url: dict[str, str] | None = None,
    order_text_fetcher: Callable[[str], str] | None = None,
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
        item_events = _events_from_text(
            text,
            source_id_base=guid or link or title,
            order_url=link,
            source_url=SEC_TRADING_SUSPENSIONS_RSS_URL,
            effective_at=effective_at,
            observed_at=observed_at,
            suspension_window_days=suspension_window_days,
            company_tickers=company_tickers,
        )
        if _needs_order_enrichment(item_events):
            order_text = _order_text_for_link(link, order_text_by_url, order_text_fetcher)
            if order_text:
                item_events = _events_from_text(
                    text,
                    mapping_text=" ".join(part for part in (text, order_text) if part),
                    source_id_base=guid or link or title,
                    order_url=link,
                    source_url=SEC_TRADING_SUSPENSIONS_RSS_URL,
                    effective_at=effective_at,
                    observed_at=observed_at,
                    suspension_window_days=suspension_window_days,
                    company_tickers=company_tickers,
                )
        events.extend(item_events)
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
    mapping_text: str | None = None,
    source_id_base: str,
    order_url: str,
    source_url: str,
    effective_at: int,
    observed_at: int,
    suspension_window_days: int,
    company_tickers: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    cleaned = " ".join(html.unescape(text).split())
    mapped_text = " ".join(html.unescape(mapping_text or text).split())
    release_no = _first_match(_RELEASE_RE, mapped_text) or _first_match(_RELEASE_RE, cleaned)
    explicit_cik = _first_match(_CIK_RE, mapped_text)
    company_name = _company_name(cleaned)
    mappings = _symbol_mappings(mapped_text, company_name, company_tickers)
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
                "cik": cik or explicit_cik,
                "company_name": company_name,
                "release_no": release_no,
                "order_url": order_url,
                "source_url": source_url,
                "effective_at": effective_at,
                "observed_at": observed_at,
                "expires_at": expires_at,
                "reason_code": "H10",
                "reason_text": mapped_text,
                "mapping_confidence": confidence,
                "raw_payload_sha256": hashlib.sha256(mapped_text.encode("utf-8")).hexdigest(),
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
    for symbol in _explicit_symbols(text):
        if symbol and symbol not in seen:
            seen.add(symbol)
            mappings.append((symbol, None, "explicit_symbol"))
    if len(mappings) > 1:
        return [(None, None, "ambiguous_symbol")]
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


def _needs_order_enrichment(events: list[dict[str, Any]]) -> bool:
    return not any(event.get("symbol") and event.get("mapping_confidence") == "explicit_symbol" for event in events)


def _explicit_symbols(text: str) -> list[str]:
    symbols: list[str] = []
    for pattern in (_TICKER_RE, _SYMBOL_LABEL_RE, _EXCHANGE_SYMBOL_RE):
        for match in pattern.finditer(text):
            symbol = _clean_symbol(match.group(1))
            if symbol and symbol not in symbols:
                symbols.append(symbol)
    return symbols


def _clean_symbol(value: str) -> str | None:
    symbol = value.strip().upper().strip(" \t\r\n\"'\u201c\u201d,;:")
    symbol = symbol.rstrip(".")
    if not symbol or symbol in _SYMBOL_STOPWORDS:
        return None
    if not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", symbol):
        return None
    return symbol


def _company_name(text: str) -> str:
    value = re.sub(_RELEASE_RE, "", text)
    value = re.sub(r"(?i)\b(order of )?suspension of trading (for|of)?\b", "", value)
    value = re.sub(r"\([A-Z][A-Z0-9.\-]{0,9}\)", "", value)
    value = re.split(r"(?i)\bsee also\b|\brelease no\.\b|,", value)[0]
    return _dedupe_repeated_phrase(" ".join(value.strip(" :-").split()))


def _dedupe_repeated_phrase(value: str) -> str:
    tokens = value.split()
    midpoint = len(tokens) // 2
    if midpoint > 0 and len(tokens) % 2 == 0 and tokens[:midpoint] == tokens[midpoint:]:
        return " ".join(tokens[:midpoint])
    return value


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


def _order_text_for_link(
    link: str,
    order_text_by_url: dict[str, str] | None,
    order_text_fetcher: Callable[[str], str] | None,
) -> str:
    if not link:
        return ""
    if order_text_by_url and link in order_text_by_url:
        return order_text_by_url[link]
    if order_text_fetcher is None:
        return ""
    try:
        return order_text_fetcher(link)
    except Exception:  # noqa: BLE001 - RSS rows remain auditable if enrichment fails.
        return ""


def _fetch_order_pdf_text(sec: SecTextClient, url: str) -> str:
    if not url.lower().endswith(".pdf"):
        return ""
    data = sec.fetch_bytes(url, accept="application/pdf")
    return extract_pdf_text(data)


def extract_pdf_text(data: bytes) -> str:
    reader = PdfReader(BytesIO(data))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


def _clean_cell(value: str) -> str:
    return " ".join(html.unescape(_TAG_RE.sub(" ", value)).split())


def _key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _first_match(pattern: re.Pattern[str], value: str) -> str | None:
    match = pattern.search(value)
    return match.group(1).upper() if match else None
