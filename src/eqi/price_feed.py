from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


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

    def __init__(self, api_key: str) -> None:
        self._api_key = api_key

    def get_price(self, ticker: str, date: str | None = None) -> float | None:
        # TODO: Implement Polygon API call
        return None

    def get_historical_prices(self, ticker: str, start_date: str, end_date: str) -> dict[str, float]:
        # TODO: Implement Polygon API call
        return {}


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
