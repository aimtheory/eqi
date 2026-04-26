from pathlib import Path

import httpx

from eqi.config import load_settings
from eqi.price_feed import PolygonPriceFeed, create_price_feed


def test_polygon_price_feed_fetches_latest_close() -> None:
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        assert request.url.path == "/v2/aggs/ticker/ACME/prev"
        assert request.url.params["adjusted"] == "true"
        assert request.url.params["apiKey"] == "secret-key"
        return httpx.Response(200, json={"results": [{"c": 12.34, "t": 1_767_139_200_000}]})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    feed = PolygonPriceFeed("secret-key", base_url="https://polygon.test", client=client)

    assert feed.get_price(" acme ") == 12.34
    assert seen_urls == ["https://polygon.test/v2/aggs/ticker/ACME/prev?adjusted=true&apiKey=secret-key"]


def test_polygon_price_feed_fetches_historical_closes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path in {
            "/v2/aggs/ticker/ACME/range/1/day/2026-01-01/2026-01-02",
            "/v2/aggs/ticker/ACME/range/1/day/2026-01-01/2026-01-01",
        }
        assert request.url.params["sort"] == "asc"
        assert request.url.params["limit"] == "50000"
        return httpx.Response(
            200,
            json={
                "results": [
                    {"c": 10.0, "t": 1_767_225_600_000},
                    {"c": 11.0, "t": 1_767_312_000_000},
                    {"c": None, "t": 1_767_398_400_000},
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    feed = PolygonPriceFeed("secret-key", base_url="https://polygon.test", client=client)

    assert feed.get_historical_prices("ACME", "2026-01-01", "2026-01-02") == {
        "2026-01-01": 10.0,
        "2026-01-02": 11.0,
    }
    assert feed.get_price("ACME", "2026-01-01") == 10.0


def test_polygon_price_feed_returns_none_on_http_failure() -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda _request: httpx.Response(503)))
    feed = PolygonPriceFeed("secret-key", base_url="https://polygon.test", client=client)

    assert feed.get_price("ACME") is None
    assert feed.get_historical_prices("ACME", "2026-01-01", "2026-01-02") == {}


def test_price_feed_factory_and_settings(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("EQI_PRICE_FEED_PROVIDER", "polygon")
    monkeypatch.setenv("EQI_POLYGON_API_KEY", "secret-key")
    monkeypatch.setenv("EQI_POLYGON_BASE_URL", "https://polygon.test")
    monkeypatch.setenv("EQI_PRICE_FEED_TIMEOUT_SECONDS", "7.5")

    settings = load_settings()

    assert settings.price_feed_provider == "polygon"
    assert settings.polygon_api_key == "secret-key"
    assert settings.polygon_base_url == "https://polygon.test"
    assert settings.price_feed_timeout_seconds == 7.5
    assert create_price_feed(
        provider=settings.price_feed_provider,
        polygon_api_key=settings.polygon_api_key,
        polygon_base_url=settings.polygon_base_url,
        timeout_seconds=settings.price_feed_timeout_seconds,
    ) is not None


def test_polygon_settings_require_api_key(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("EQI_PRICE_FEED_PROVIDER", "polygon")
    monkeypatch.delenv("EQI_POLYGON_API_KEY", raising=False)

    try:
        load_settings()
    except ValueError as exc:
        assert "EQI_POLYGON_API_KEY" in str(exc)
    else:
        raise AssertionError("expected missing Polygon API key to fail")
