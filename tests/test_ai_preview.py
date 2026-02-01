import os
import time
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from eqi.cache import CacheStore
from eqi.config import Settings
from eqi.main import create_app, get_cache, get_settings


def test_ai_mock_endpoints_can_start_and_answer(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    cache.insert_filing_event(
        {
            "accession": "0000000000-26-000001",
            "cik": "0000123456",
            "ticker": "ACME",
            "form_type": "S-1",
            "filed_date": "2026-01-30",
            "updated_at": "2026-01-30",
            "index_url": "https://example.com/acme-s1",
            "company_name": "ACME CORP",
            "title": "S-1 Registration Statement",
        }
    )

    settings = Settings(
        sec_user_agent="test",
        cache_ttl_seconds=60,
        tickers_cache_ttl_seconds=60,
        cache_db_path=db_path,
        sec_timeout_seconds=5.0,
        sec_rate_limit_rps=10.0,
        enable_filing_watcher=False,
        edgar_poll_interval_seconds=1.0,
        edgar_atom_count=10,
        backfill_on_start=False,
        backfill_days=1,
        backfill_max_events=100,
    )

    app = create_app()
    app.dependency_overrides[get_cache] = lambda: cache
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)

    # Default should be stopped.
    status = client.get("/api/v1/ai/status").json()
    assert status["state"] in ("stopped", None)

    # Start (mock should become ready quickly with 0 delay).
    old_provider = os.environ.get("EQI_AI_PROVIDER")
    old_delay = os.environ.get("EQI_AI_MOCK_START_DELAY_SECONDS")
    os.environ["EQI_AI_PROVIDER"] = "mock"
    os.environ["EQI_AI_MOCK_START_DELAY_SECONDS"] = "0"
    started = client.post("/api/v1/ai/start").json()
    assert started["state"] in ("starting", "ready")

    # Give the background thread a moment.
    time.sleep(0.05)
    status2 = client.get("/api/v1/ai/status").json()
    assert status2["state"] == "ready"

    # Ask should return an answer and citations.
    resp = client.post("/api/v1/ai/ask", json={"ticker": "ACME", "question": "Any dilution risk?"})
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["provider"] == "mock"
    assert payload["ticker"] == "ACME"
    assert "Mock answer" in payload["answer"]
    assert payload["citations"] == ["https://example.com/acme-s1"]

    if old_provider is None:
        os.environ.pop("EQI_AI_PROVIDER", None)
    else:
        os.environ["EQI_AI_PROVIDER"] = old_provider
    if old_delay is None:
        os.environ.pop("EQI_AI_MOCK_START_DELAY_SECONDS", None)
    else:
        os.environ["EQI_AI_MOCK_START_DELAY_SECONDS"] = old_delay

    cache.close()


def test_ai_openai_requires_key(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    settings = Settings(
        sec_user_agent="test",
        cache_ttl_seconds=60,
        tickers_cache_ttl_seconds=60,
        cache_db_path=db_path,
        sec_timeout_seconds=5.0,
        sec_rate_limit_rps=10.0,
        enable_filing_watcher=False,
        edgar_poll_interval_seconds=1.0,
        edgar_atom_count=10,
        backfill_on_start=False,
        backfill_days=1,
        backfill_max_events=100,
    )

    app = create_app()
    app.dependency_overrides[get_cache] = lambda: cache
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)

    old_provider = os.environ.get("EQI_AI_PROVIDER")
    old_allow = os.environ.get("EQI_AI_ALLOW_PUBLIC")
    old_key = os.environ.get("OPENAI_API_KEY")
    os.environ["EQI_AI_PROVIDER"] = "openai"
    os.environ["EQI_AI_ALLOW_PUBLIC"] = "true"
    os.environ.pop("OPENAI_API_KEY", None)

    resp = client.post("/api/v1/ai/ask", json={"ticker": "AAPL", "question": "What happened?"})
    assert resp.status_code == 503

    if old_provider is None:
        os.environ.pop("EQI_AI_PROVIDER", None)
    else:
        os.environ["EQI_AI_PROVIDER"] = old_provider
    if old_allow is None:
        os.environ.pop("EQI_AI_ALLOW_PUBLIC", None)
    else:
        os.environ["EQI_AI_ALLOW_PUBLIC"] = old_allow
    if old_key is None:
        os.environ.pop("OPENAI_API_KEY", None)
    else:
        os.environ["OPENAI_API_KEY"] = old_key

    cache.close()


def test_ai_openai_guardrail_requires_allow_or_auth(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    settings = Settings(
        sec_user_agent="test",
        cache_ttl_seconds=60,
        tickers_cache_ttl_seconds=60,
        cache_db_path=db_path,
        sec_timeout_seconds=5.0,
        sec_rate_limit_rps=10.0,
        enable_filing_watcher=False,
        edgar_poll_interval_seconds=1.0,
        edgar_atom_count=10,
        backfill_on_start=False,
        backfill_days=1,
        backfill_max_events=100,
    )

    app = create_app()
    app.dependency_overrides[get_cache] = lambda: cache
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)

    old_provider = os.environ.get("EQI_AI_PROVIDER")
    old_allow = os.environ.get("EQI_AI_ALLOW_PUBLIC")
    old_key = os.environ.get("OPENAI_API_KEY")
    os.environ["EQI_AI_PROVIDER"] = "openai"
    os.environ.pop("EQI_AI_ALLOW_PUBLIC", None)
    os.environ["OPENAI_API_KEY"] = "sk-test"

    resp = client.post("/api/v1/ai/ask", json={"ticker": "AAPL", "question": "What happened?"})
    assert resp.status_code == 403

    if old_provider is None:
        os.environ.pop("EQI_AI_PROVIDER", None)
    else:
        os.environ["EQI_AI_PROVIDER"] = old_provider
    if old_allow is None:
        os.environ.pop("EQI_AI_ALLOW_PUBLIC", None)
    else:
        os.environ["EQI_AI_ALLOW_PUBLIC"] = old_allow
    if old_key is None:
        os.environ.pop("OPENAI_API_KEY", None)
    else:
        os.environ["OPENAI_API_KEY"] = old_key

    cache.close()


def test_ai_openai_can_answer_with_mocked_openai(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    cache.insert_filing_event(
        {
            "accession": "0000000000-26-000001",
            "cik": "0000123456",
            "ticker": "ACME",
            "form_type": "S-1",
            "filed_date": "2026-01-30",
            "updated_at": "2026-01-30",
            "index_url": "https://example.com/acme-s1",
            "company_name": "ACME CORP",
            "title": "S-1 Registration Statement",
        }
    )

    settings = Settings(
        sec_user_agent="test",
        cache_ttl_seconds=60,
        tickers_cache_ttl_seconds=60,
        cache_db_path=db_path,
        sec_timeout_seconds=5.0,
        sec_rate_limit_rps=10.0,
        enable_filing_watcher=False,
        edgar_poll_interval_seconds=1.0,
        edgar_atom_count=10,
        backfill_on_start=False,
        backfill_days=1,
        backfill_max_events=100,
    )

    app = create_app()
    app.dependency_overrides[get_cache] = lambda: cache
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)

    import eqi.main as main_mod

    def fake_create_response(*, cfg, messages):  # type: ignore[no-untyped-def]
        assert cfg.model
        assert isinstance(messages, list)
        return "Real answer from OpenAI (mocked)."

    monkeypatch.setattr(main_mod, "create_response", fake_create_response)

    old_provider = os.environ.get("EQI_AI_PROVIDER")
    old_allow = os.environ.get("EQI_AI_ALLOW_PUBLIC")
    old_key = os.environ.get("OPENAI_API_KEY")
    os.environ["EQI_AI_PROVIDER"] = "openai"
    os.environ["EQI_AI_ALLOW_PUBLIC"] = "true"
    os.environ["OPENAI_API_KEY"] = "sk-test"

    started = client.post("/api/v1/ai/start").json()
    assert started["state"] in ("ready", "starting")

    resp = client.post("/api/v1/ai/ask", json={"ticker": "ACME", "question": "Any dilution risk?"})
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["provider"] == "openai"
    assert "Real answer from OpenAI" in payload["answer"]
    assert payload["citations"] == ["https://example.com/acme-s1"]

    if old_provider is None:
        os.environ.pop("EQI_AI_PROVIDER", None)
    else:
        os.environ["EQI_AI_PROVIDER"] = old_provider
    if old_allow is None:
        os.environ.pop("EQI_AI_ALLOW_PUBLIC", None)
    else:
        os.environ["EQI_AI_ALLOW_PUBLIC"] = old_allow
    if old_key is None:
        os.environ.pop("OPENAI_API_KEY", None)
    else:
        os.environ["OPENAI_API_KEY"] = old_key

    cache.close()
