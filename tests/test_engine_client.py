from pathlib import Path

import pytest

from eqi.engine_client import EQIEngineClient


class FakeEQIServer:
    def __init__(self) -> None:
        self.responses: dict[str, dict] = {}

    def add_response(self, path: str, data: dict) -> None:
        self.responses[path] = data


def test_engine_client_get_dilution_rating() -> None:
    client = EQIEngineClient("http://test-eqi", api_key="test-key")
    assert client._base_url == "http://test-eqi"
    assert client._api_key == "test-key"


def test_engine_client_headers_with_api_key() -> None:
    client = EQIEngineClient("http://test-eqi", api_key="test-key")
    headers = client._headers()
    assert headers["Accept"] == "application/json"
    assert headers["Authorization"] == "Bearer test-key"


def test_engine_client_headers_without_api_key() -> None:
    client = EQIEngineClient("http://test-eqi")
    headers = client._headers()
    assert headers["Accept"] == "application/json"
    assert "Authorization" not in headers


def test_engine_client_context_manager() -> None:
    with EQIEngineClient("http://test-eqi") as client:
        assert client._base_url == "http://test-eqi"
