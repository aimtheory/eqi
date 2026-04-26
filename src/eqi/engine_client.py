from __future__ import annotations

import json
import logging
from typing import Any

import httpx

LOGGER = logging.getLogger(__name__)


class EQIEngineClient:
    """Client for engine to consume EQI dilution intelligence endpoints."""

    def __init__(self, base_url: str, api_key: str | None = None) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._client = httpx.Client(timeout=30.0)

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def get_dilution_rating(self, ticker: str) -> dict[str, Any] | None:
        """Get current dilution rating for ticker."""
        try:
            resp = self._client.get(
                f"{self._base_url}/api/v1/dilution/{ticker}/current",
                headers=self._headers(),
            )
            if resp.status_code == 200:
                return resp.json()
            return None
        except httpx.HTTPError:
            return None

    def get_dilution_history(self, ticker: str, as_of: str) -> dict[str, Any] | None:
        """Get dilution rating for ticker as of specific date."""
        try:
            resp = self._client.get(
                f"{self._base_url}/api/v1/dilution/{ticker}/history",
                params={"as_of": as_of},
                headers=self._headers(),
            )
            if resp.status_code == 200:
                return resp.json()
            return None
        except httpx.HTTPError:
            return None

    def get_issuer_state(self, ticker: str, as_of: str | None = None) -> dict[str, Any] | None:
        """Get issuer state snapshot."""
        params = {}
        if as_of:
            params["as_of"] = as_of
        try:
            resp = self._client.get(
                f"{self._base_url}/api/v1/issuer/{ticker}/state",
                params=params,
                headers=self._headers(),
            )
            if resp.status_code == 200:
                return resp.json()
            return None
        except httpx.HTTPError:
            return None

    def get_offerings(self, ticker: str, as_of: str | None = None) -> list[dict[str, Any]]:
        """Get offerings for ticker."""
        params = {}
        if as_of:
            params["as_of"] = as_of
        try:
            resp = self._client.get(
                f"{self._base_url}/api/v1/offerings/{ticker}",
                params=params,
                headers=self._headers(),
            )
            if resp.status_code == 200:
                return resp.json().get("offerings", [])
            return []
        except httpx.HTTPError:
            return []

    def get_registrations(self, ticker: str, as_of: str | None = None) -> list[dict[str, Any]]:
        """Get registrations for ticker."""
        params = {}
        if as_of:
            params["as_of"] = as_of
        try:
            resp = self._client.get(
                f"{self._base_url}/api/v1/registrations/{ticker}",
                params=params,
                headers=self._headers(),
            )
            if resp.status_code == 200:
                return resp.json().get("registrations", [])
            return []
        except httpx.HTTPError:
            return []

    def get_warrants(self, ticker: str, as_of: str | None = None) -> list[dict[str, Any]]:
        """Get warrants for ticker."""
        params = {}
        if as_of:
            params["as_of"] = as_of
        try:
            resp = self._client.get(
                f"{self._base_url}/api/v1/warrants/{ticker}",
                params=params,
                headers=self._headers(),
            )
            if resp.status_code == 200:
                return resp.json().get("warrants", [])
            return []
        except httpx.HTTPError:
            return []

    def get_convertibles(self, ticker: str, as_of: str | None = None) -> list[dict[str, Any]]:
        """Get convertibles for ticker."""
        params = {}
        if as_of:
            params["as_of"] = as_of
        try:
            resp = self._client.get(
                f"{self._base_url}/api/v1/convertibles/{ticker}",
                params=params,
                headers=self._headers(),
            )
            if resp.status_code == 200:
                return resp.json().get("convertibles", [])
            return []
        except httpx.HTTPError:
            return []

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> EQIEngineClient:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()
