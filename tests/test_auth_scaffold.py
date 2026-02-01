from pathlib import Path

from fastapi.testclient import TestClient

from eqi.cache import CacheStore
from eqi.config import Settings
from eqi.main import create_app, get_cache, get_settings


def _settings(*, db_path: str, auth_enabled: bool, allow_signup: bool, api_auth_enabled: bool, api_access: bool) -> Settings:
    return Settings(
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
        enable_shares_enrichment=False,
        shares_enrichment_batch_ciks=1,
        shares_enrichment_interval_seconds=60.0,
        auth_enabled=auth_enabled,
        auth_allow_signup=allow_signup,
        auth_secret="test-secret",
        auth_cookie_name="eqi_session",
        auth_session_ttl_seconds=3600,
        auth_default_ui_access=True,
        auth_default_api_access=api_access,
        api_auth_enabled=api_auth_enabled,
        api_key_header="X-EQI-API-Key",
    )


def test_auth_disabled_leaves_ui_and_api_public(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    settings = _settings(db_path=db_path, auth_enabled=False, allow_signup=False, api_auth_enabled=False, api_access=False)

    app = create_app()
    app.dependency_overrides[get_cache] = lambda: cache
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)

    r = client.get("/")
    assert r.status_code == 200

    # No API auth enforcement when disabled.
    r2 = client.get("/api/v1/hotlist?window=24h&limit=5")
    assert r2.status_code == 200


def test_auth_enabled_redirects_to_login(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    settings = _settings(db_path=db_path, auth_enabled=True, allow_signup=True, api_auth_enabled=False, api_access=False)

    app = create_app()
    app.dependency_overrides[get_cache] = lambda: cache
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)

    r = client.get("/", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"].startswith("/login")


def test_signup_and_account_page(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    settings = _settings(db_path=db_path, auth_enabled=True, allow_signup=True, api_auth_enabled=False, api_access=False)

    app = create_app()
    app.dependency_overrides[get_cache] = lambda: cache
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)

    r = client.post(
        "/signup?next=/account",
        data={"email": "user@example.com", "password": "password123"},
        follow_redirects=False,
    )
    assert r.status_code == 302
    assert settings.auth_cookie_name in r.headers.get("set-cookie", "")

    r2 = client.get("/account")
    assert r2.status_code == 200


def test_api_key_enforcement(tmp_path: Path) -> None:
    db_path = str(tmp_path / "eqi.sqlite")
    cache = CacheStore(db_path)
    settings = _settings(db_path=db_path, auth_enabled=True, allow_signup=True, api_auth_enabled=True, api_access=True)

    app = create_app()
    app.dependency_overrides[get_cache] = lambda: cache
    app.dependency_overrides[get_settings] = lambda: settings

    # Logged-in user creates an API key.
    client = TestClient(app)
    client.post("/signup", data={"email": "api@example.com", "password": "password123"}, follow_redirects=False)
    created = client.post("/api/v1/api-keys").json()
    api_key = created["api_key"]

    # Unauthed client must provide API key.
    client2 = TestClient(app)
    r_no_key = client2.get("/api/v1/hotlist?window=24h&limit=1")
    assert r_no_key.status_code == 401

    r_key = client2.get("/api/v1/hotlist?window=24h&limit=1", headers={settings.api_key_header: api_key})
    assert r_key.status_code == 200

