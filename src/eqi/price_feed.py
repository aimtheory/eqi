from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any

import httpx


class PriceFeed(ABC):
    """Abstract price feed for warrant moneyness calculation."""

    @abstractmethod
    def get_price(self, ticker: str, date: str | None = None) -> float | None:
        """Get price for ticker on date (or latest if date is None)."""
        ...

    @abstractmethod
    def get_historical_prices(self, ticker: str, start_date: str, end_date: str) -> dict[str, float]:
        """Get daily prices for a date range."""
        ...


class MockPriceFeed(PriceFeed):
    """Mock price feed for testing."""

    def __init__(self, prices: dict[str, float] | None = None) -> None:
        self._prices = prices or {}

    def get_price(self, ticker: str, date: str | None = None) -> float | None:
        return self._prices.get(ticker)

    def get_historical_prices(self, ticker: str, start_date: str, end_date: str) -> dict[str, float]:
        price = self._prices.get(ticker)
        if price is None:
            return {}
        return {start_date: price}


class PolygonPriceFeed(PriceFeed):
    """Polygon.io price feed integration."""

    def __init__(self, api_key: str, *, base_url: str = "https://api.polygon.io", timeout_seconds: float = 10.0, client: httpx.Client | None = None) -> None:
        self._api_key = api_key.strip()
        self._base_url = base_url.rstrip("/")
        self._client = client or httpx.Client(timeout=timeout_seconds)

    @staticmethod
    def _normalize_ticker(ticker: str) -> str:
        return ticker.strip().upper()

    @staticmethod
    def _price_from_result(result: dict[str, Any]) -> float | None:
        value = result.get("c")
        if value is None or isinstance(value, bool):
            return None
        try:
            price = float(value)
        except (TypeError, ValueError):
            return None
        return price if price > 0 else None

    @staticmethod
    def _date_from_result(result: dict[str, Any]) -> str | None:
        value = result.get("t")
        if value is None or isinstance(value, bool):
            return None
        try:
            timestamp_seconds = float(value) / 1000.0
        except (TypeError, ValueError):
            return None
        return datetime.fromtimestamp(timestamp_seconds, tz=timezone.utc).date().isoformat()

    def _get_json(self, path: str, params: dict[str, str]) -> dict[str, Any] | None:
        if not self._api_key:
            return None
        try:
            response = self._client.get(f"{self._base_url}{path}", params={**params, "apiKey": self._api_key})
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    def get_price(self, ticker: str, date: str | None = None) -> float | None:
        symbol = self._normalize_ticker(ticker)
        if not symbol:
            return None
        if date:
            prices = self.get_historical_prices(symbol, date, date)
            return prices.get(date)

        payload = self._get_json(f"/v2/aggs/ticker/{symbol}/prev", {"adjusted": "true"})
        results = payload.get("results") if payload else None
        if not isinstance(results, list) or not results:
            return None
        first = results[0]
        return self._price_from_result(first) if isinstance(first, dict) else None

    def get_historical_prices(self, ticker: str, start_date: str, end_date: str) -> dict[str, float]:
        symbol = self._normalize_ticker(ticker)
        if not symbol or not start_date or not end_date:
            return {}

        payload = self._get_json(
            f"/v2/aggs/ticker/{symbol}/range/1/day/{start_date}/{end_date}",
            {"adjusted": "true", "sort": "asc", "limit": "50000"},
        )
        results = payload.get("results") if payload else None
        if not isinstance(results, list):
            return {}

        prices: dict[str, float] = {}
        for item in results:
            if not isinstance(item, dict):
                continue
            result_date = self._date_from_result(item)
            price = self._price_from_result(item)
            if result_date and price is not None:
                prices[result_date] = price
        return prices


def create_price_feed(*, provider: str, polygon_api_key: str = "", polygon_base_url: str = "https://api.polygon.io", timeout_seconds: float = 10.0) -> PriceFeed | None:
    provider_norm = (provider or "none").strip().lower()
    if provider_norm in {"", "none", "disabled", "off"}:
        return None
    if provider_norm == "polygon":
        return PolygonPriceFeed(api_key=polygon_api_key, base_url=polygon_base_url, timeout_seconds=timeout_seconds)
    raise ValueError(f"unsupported EQI price feed provider: {provider!r}")


def calculate_warrant_moneyness(
    market_price: float,
    exercise_price: float,
) -> float:
    """Calculate warrant moneyness as (market - exercise) / exercise."""
    if exercise_price <= 0:
        return 0.0
    return (market_price - exercise_price) / exercise_price


def warrant_risk_from_moneyness(moneyness: float) -> str:
    """Map moneyness to risk rating."""
    if moneyness > 0.25:
        return "High"
    if moneyness > 0.0:
        return "Medium"
    return "Low"
