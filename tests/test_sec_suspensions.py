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
    def fetch_text(self, url: str, *, accept: str) -> str:
        assert "trading-suspensions" in url
        assert "xml" in accept
        return RSS_SAMPLE.decode("utf-8")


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
