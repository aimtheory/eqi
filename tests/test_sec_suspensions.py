from pathlib import Path

from fastapi.testclient import TestClient

from eqi.cache import CacheStore
from eqi.main import create_app, get_cache
from eqi.sec_suspensions import (
    TradingSuspensionWatcher,
    parse_sec_trading_suspensions_html,
    parse_sec_trading_suspensions_rss,
)


RSS_SAMPLE = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <item>
      <title>Alpha Robotics Inc. (ALPH)</title>
      <link>https://www.sec.gov/litigation/suspensions/2026/34-100001.pdf</link>
      <guid>34-100001</guid>
      <pubDate>Mon, 01 Jun 2026 14:30:00 -0400</pubDate>
      <description>Order of Suspension of Trading for Alpha Robotics Inc. (ALPH), Release No. 34-100001.</description>
    </item>
  </channel>
</rss>
"""


HTML_SAMPLE = b"""
<table>
  <tr><th>Date</th><th>Respondents</th></tr>
  <tr>
    <td>June 1, 2026</td>
    <td>Quiet Shell Holdings Ltd. Release No. 34-100002 See Also: Trading Suspension Release</td>
  </tr>
</table>
"""


RSS_NO_TICKER_SAMPLE = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <item>
      <title>TechCreate Group Ltd.</title>
      <link>https://www.sec.gov/files/litigation/suspensions/2026/34-104763.pdf</link>
      <guid>a9809595-bc14-425e-899e-582b7ddc47cf</guid>
      <pubDate>Sun, 01 Feb 2026 12:00:00 -0500</pubDate>
      <description>TechCreate Group Ltd.</description>
    </item>
  </channel>
</rss>
"""


ORDER_TEXT_SAMPLE = """Release No. 104763 / February 1, 2026
It appears to the Securities and Exchange Commission that the public interest and the
protection of investors require a suspension in the trading of the securities of TechCreate Group
Ltd. ("TCGL") (CIK No. 0002047190). As of January 30, 2026, the common stock of TCGL is
listed on the NYSE American exchange under the symbol "TCGL."
"""


def test_parse_sec_rss_extracts_explicit_ticker_and_release() -> None:
    events = parse_sec_trading_suspensions_rss(RSS_SAMPLE, observed_at=1_780_000_000, suspension_window_days=14)

    assert len(events) == 1
    event = events[0]
    assert event["symbol"] == "ALPH"
    assert event["mapping_confidence"] == "explicit_symbol"
    assert event["release_no"] == "34-100001"
    assert event["effective_at"] == 1780338600
    assert event["expires_at"] == 1781548200
    assert event["order_url"].endswith("34-100001.pdf")


def test_parse_sec_rss_uses_linked_order_text_for_symbol_and_cik() -> None:
    order_url = "https://www.sec.gov/files/litigation/suspensions/2026/34-104763.pdf"

    events = parse_sec_trading_suspensions_rss(
        RSS_NO_TICKER_SAMPLE,
        observed_at=1_780_000_000,
        suspension_window_days=14,
        order_text_by_url={order_url: ORDER_TEXT_SAMPLE},
    )

    assert len(events) == 1
    event = events[0]
    assert event["symbol"] == "TCGL"
    assert event["cik"] == "0002047190"
    assert event["mapping_confidence"] == "explicit_symbol"
    assert event["company_name"] == "TechCreate Group Ltd."
    assert event["reason_text"].startswith("TechCreate Group Ltd.")
    assert "under the symbol" in event["reason_text"]


def test_parse_sec_rss_extracts_trading_symbol_label() -> None:
    rss = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <item>
      <title>Beta Markets Corp.</title>
      <link>https://www.sec.gov/files/litigation/suspensions/2026/34-100003.pdf</link>
      <guid>34-100003</guid>
      <pubDate>Mon, 01 Jun 2026 14:30:00 -0400</pubDate>
      <description>Order of Suspension of Trading. Trading Symbol: BETM. Release No. 34-100003.</description>
    </item>
  </channel>
</rss>
"""

    events = parse_sec_trading_suspensions_rss(rss, observed_at=1_780_000_000, suspension_window_days=14)

    assert len(events) == 1
    assert events[0]["symbol"] == "BETM"
    assert events[0]["mapping_confidence"] == "explicit_symbol"


def test_parse_sec_rss_preserves_ambiguous_multi_symbol_text() -> None:
    rss = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <item>
      <title>Alpha Capital Inc. (ALPH) and Beta Mining Corp. (BETA)</title>
      <link>https://www.sec.gov/files/litigation/suspensions/2026/34-100004.pdf</link>
      <guid>34-100004</guid>
      <pubDate>Mon, 01 Jun 2026 14:30:00 -0400</pubDate>
      <description>Order of Suspension of Trading for Alpha Capital Inc. (ALPH) and Beta Mining Corp. (BETA).</description>
    </item>
  </channel>
</rss>
"""

    events = parse_sec_trading_suspensions_rss(rss, observed_at=1_780_000_000, suspension_window_days=14)

    assert len(events) == 1
    assert events[0]["symbol"] is None
    assert events[0]["mapping_confidence"] == "ambiguous_symbol"


def test_parse_sec_html_preserves_unmapped_suspension() -> None:
    events = parse_sec_trading_suspensions_html(HTML_SAMPLE, observed_at=1_780_000_000, suspension_window_days=14)

    assert len(events) == 1
    event = events[0]
    assert event["symbol"] is None
    assert event["mapping_confidence"] == "unmapped"
    assert event["release_no"] == "34-100002"
    assert event["company_name"] == "Quiet Shell Holdings Ltd."


def test_cache_lists_current_suspensions_only(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    current = parse_sec_trading_suspensions_rss(
        RSS_SAMPLE,
        observed_at=1_780_000_000,
        suspension_window_days=14,
    )[0]
    expired = dict(current)
    expired["event_key"] = "expired"
    expired["source_id"] = "expired"
    expired["symbol"] = "OLD"
    expired["effective_at"] = 1_000
    expired["expires_at"] = 2_000
    cache.upsert_sec_trading_suspension(current)
    cache.upsert_sec_trading_suspension(expired)

    rows = cache.list_sec_trading_suspensions(current_only=True, now_epoch=1_780_000_001, limit=10)
    assert [row["symbol"] for row in rows] == ["ALPH"]

    cache.close()


def test_trading_suspensions_endpoint_filters_current_rows(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    event = parse_sec_trading_suspensions_rss(RSS_SAMPLE, observed_at=1_780_000_000, suspension_window_days=14)[0]
    cache.upsert_sec_trading_suspension(event)

    app = create_app()
    app.dependency_overrides[get_cache] = lambda: cache
    client = TestClient(app)

    response = client.get("/api/v1/trading-suspensions?current=true&now=1780000001&limit=10")
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    assert payload["events"][0]["symbol"] == "ALPH"
    assert payload["events"][0]["reason_code"] == "H10"

    cache.close()


class _StubSecClient:
    def __init__(self, rss: bytes = RSS_SAMPLE) -> None:
        self._rss = rss
        self.pdf_urls: list[str] = []

    def fetch_text(self, url: str, *, accept: str) -> str:
        assert "trading-suspensions" in url
        assert "xml" in accept
        return self._rss.decode("utf-8")

    def fetch_bytes(self, url: str, *, accept: str) -> bytes:
        assert url.endswith(".pdf")
        assert accept == "application/pdf"
        self.pdf_urls.append(url)
        return b"%PDF synthetic test bytes"


def test_trading_suspension_watcher_writes_cache(tmp_path: Path) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    watcher = TradingSuspensionWatcher(
        rss_url="https://www.sec.gov/enforcement-litigation/trading-suspensions/rss",
        poll_interval_seconds=60,
        suspension_window_days=14,
    )

    inserted = watcher.poll_once(sec=_StubSecClient(), cache=cache, observed_at=1_780_000_000)
    assert inserted == 1

    rows = cache.list_sec_trading_suspensions(symbols=["ALPH"], limit=10)
    assert len(rows) == 1
    assert rows[0]["source"] == "sec"
    assert rows[0]["reason_code"] == "H10"

    cache.close()


def test_trading_suspension_watcher_enriches_from_order_pdf(tmp_path: Path, monkeypatch) -> None:
    cache = CacheStore(str(tmp_path / "eqi.sqlite"))
    watcher = TradingSuspensionWatcher(
        rss_url="https://www.sec.gov/enforcement-litigation/trading-suspensions/rss",
        poll_interval_seconds=60,
        suspension_window_days=14,
    )
    sec = _StubSecClient(RSS_NO_TICKER_SAMPLE)
    monkeypatch.setattr("eqi.sec_suspensions.extract_pdf_text", lambda data: ORDER_TEXT_SAMPLE)

    inserted = watcher.poll_once(sec=sec, cache=cache, observed_at=1_780_000_000)

    assert inserted == 1
    assert sec.pdf_urls == ["https://www.sec.gov/files/litigation/suspensions/2026/34-104763.pdf"]
    rows = cache.list_sec_trading_suspensions(symbols=["TCGL"], limit=10)
    assert len(rows) == 1
    assert rows[0]["symbol"] == "TCGL"
    assert rows[0]["cik"] == "0002047190"
    assert rows[0]["mapping_confidence"] == "explicit_symbol"

    cache.close()
