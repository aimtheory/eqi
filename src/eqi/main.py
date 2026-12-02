from __future__ import annotations

from functools import lru_cache
from datetime import datetime, timezone
from collections.abc import Callable
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import threading
import time
from typing import Any, Generator
from urllib.parse import quote
import httpx
from fastapi import Body, Depends, FastAPI, Form, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from eqi.dilution_schema import DilutionSchema
from eqi.auth import hmac_hex, hash_password, new_token, verify_password
from eqi.cache import CacheStore, ticker_map_fetcher_for_settings
from eqi.ai_openai import OpenAIConfig, OpenAIError, create_response
from eqi.config import Settings, load_settings
from eqi.backfill_pipeline import BackfillPipeline, HistoricalRepairAlreadyRunning
from eqi.retention import cleanup_old_documents
from eqi.filing_docs import (
    FilingDocumentWorker,
    fetch_and_cache_filing_document,
    filing_doc_paths,
    submission_txt_url,
)
from eqi.filings_watcher import FilingsWatcher
from eqi.rate_limiter import TokenBucketRateLimiter
from eqi.reconciliation import CANONICAL_DILUTION_FORM_SCOPE, ReconciliationService
from eqi.scoring import score_filing_event, score_hotlist_item
from eqi.sec_client import SecClient
from eqi.sec_suspensions import TradingSuspensionWatcher
from eqi.service import CompanyService

import logging

LOGGER = logging.getLogger(__name__)

_STORAGE_SUMMARY_LOCK = threading.Lock()
_STORAGE_SUMMARY_CACHE: dict[str, Any] = {"expires_at": 0.0, "value": None}
_ENGINE_ENDPOINT_ROUTE_ENUMS = frozenset({"filings_recent", "dilution_current"})
_ENGINE_ENDPOINT_RESULT_ENUMS = frozenset({"success", "bad_request", "not_found", "timeout", "db_busy", "error"})
_ENGINE_OBSERVABILITY_DURATION_BUCKETS_MS = (50, 100, 250, 500, 1000, 2000)
_ENGINE_OBSERVABILITY_LOCK = threading.Lock()
_ENGINE_OBSERVABILITY: dict[str, dict[str, dict[str, Any]]] = {
    route: {
        result: {
            "count": 0,
            "duration_ms_sum": 0.0,
            "duration_ms_max": 0.0,
            "duration_buckets": {str(bucket): 0 for bucket in _ENGINE_OBSERVABILITY_DURATION_BUCKETS_MS},
        }
        for result in _ENGINE_ENDPOINT_RESULT_ENUMS
    }
    for route in _ENGINE_ENDPOINT_ROUTE_ENUMS
}

ALLOWED_CORS_ORIGINS = [
    "https://staging.quantifai.aimtheory.com",
    "https://dashboard.quantifai.aimtheory.com",
    "http://localhost:5173",
]

class AIAskRequest(BaseModel):
    ticker: str = Field(..., min_length=1, description="Ticker symbol (e.g., AAPL)")
    question: str = Field(..., min_length=1, max_length=4000, description="User question about filings")


class BackfillRequest(BaseModel):
    start_date: str | None = Field(default=None, description="Inclusive ISO start date")
    end_date: str | None = Field(default=None, description="Inclusive ISO end date")
    resume: bool = Field(default=False, description="Resume from the stored checkpoint")
    max_months: int | None = Field(default=None, ge=1, description="Maximum calendar months to process in one bounded run")


class ReconciliationRequest(BaseModel):
    mode: str = Field(default="daily_and_rolling", pattern="^(daily_t_plus_one|rolling_repair|daily_and_rolling|range)$")
    start_date: str | None = Field(default=None, description="Inclusive ISO start date for range mode")
    end_date: str | None = Field(default=None, description="Inclusive ISO end date for range mode")

def resolve_template_dir() -> str:
    env_dir = os.getenv("EQI_TEMPLATE_DIR")
    candidates = [
        env_dir,
        str(Path(__file__).parent / "templates"),
        "/app/src/eqi/templates",
    ]
    for candidate in candidates:
        if not candidate:
            continue
        if Path(candidate).is_dir():
            return candidate
    return str(Path(__file__).parent / "templates")


TEMPLATES: Any = Jinja2Templates(directory=resolve_template_dir())


def get_settings() -> Settings:
    return load_settings()

@lru_cache
def get_rate_limiter(rps: float) -> TokenBucketRateLimiter:
    return TokenBucketRateLimiter(rate_per_sec=rps, capacity=rps)


def get_cache(settings: Settings = Depends(get_settings)) -> Generator[CacheStore, None, None]:
    cache = CacheStore(
        settings.cache_db_path,
        ticker_map_fetcher=ticker_map_fetcher_for_settings(settings),
    )
    try:
        yield cache
    finally:
        cache.close()


def get_sec_client(
    settings: Settings = Depends(get_settings),
    cache: CacheStore = Depends(get_cache),
) -> SecClient:
    limiter = get_rate_limiter(settings.sec_rate_limit_rps)
    return SecClient(settings=settings, cache=cache, rate_limiter=limiter)

def get_filings_watcher(settings: Settings = Depends(get_settings)) -> FilingsWatcher:
    limiter = get_rate_limiter(settings.sec_rate_limit_rps)
    return FilingsWatcher(settings=settings, rate_limiter=limiter)


def get_company_service(sec_client: SecClient = Depends(get_sec_client)) -> CompanyService:
    return CompanyService(sec_client)


def get_dilution_schema(settings: Settings = Depends(get_settings)) -> Generator[DilutionSchema, None, None]:
    schema = DilutionSchema(settings.cache_db_path)
    try:
        yield schema
    finally:
        schema.close()


def _format_bytes(value: int) -> str:
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    size = float(max(value, 0))
    for unit in units:
        if size < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{int(size)} B"


def _path_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size

    # Large filing-document caches can contain enough files that pathlib.rglob()
    # makes /api/v1/status unusably slow. Prefer GNU du's apparent-size scan in
    # production; fall back to Python for local/dev platforms that lack `du -sb`.
    try:
        timeout_seconds = float(os.getenv("EQI_STORAGE_DU_TIMEOUT_SECONDS", "45"))
    except ValueError:
        timeout_seconds = 45.0
    try:
        result = subprocess.run(
            ["du", "-sb", str(path)],
            check=True,
            capture_output=True,
            text=True,
            timeout=max(timeout_seconds, 1.0),
        )
        first_field = result.stdout.split(maxsplit=1)[0]
        return int(first_field)
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        pass

    total = 0
    for item in path.rglob("*"):
        if item.is_file():
            total += item.stat().st_size
    return total


def _eqi_storage_summary(settings: Settings) -> dict[str, object]:
    now = time.monotonic()
    cached_value = _STORAGE_SUMMARY_CACHE.get("value")
    cache_expires_at = float(_STORAGE_SUMMARY_CACHE.get("expires_at", 0.0))
    if isinstance(cached_value, dict) and now < cache_expires_at:
        return cached_value

    if not _STORAGE_SUMMARY_LOCK.acquire(blocking=False):
        if isinstance(cached_value, dict):
            return cached_value
        _STORAGE_SUMMARY_LOCK.acquire()

    try:
        cached_value = _STORAGE_SUMMARY_CACHE.get("value")
        cache_expires_at = float(_STORAGE_SUMMARY_CACHE.get("expires_at", 0.0))
        if isinstance(cached_value, dict) and now < cache_expires_at:
            return cached_value

        try:
            ttl_seconds = float(os.getenv("EQI_STORAGE_STATUS_CACHE_SECONDS", "300"))
        except ValueError:
            ttl_seconds = 300.0

        summary = _compute_eqi_storage_summary(settings)
        _STORAGE_SUMMARY_CACHE["value"] = summary
        _STORAGE_SUMMARY_CACHE["expires_at"] = time.monotonic() + max(ttl_seconds, 1.0)
        return summary
    finally:
        _STORAGE_SUMMARY_LOCK.release()


def _compute_eqi_storage_summary(settings: Settings) -> dict[str, object]:
    cache_db = Path(settings.cache_db_path)
    cache_db_paths = [cache_db, Path(f"{settings.cache_db_path}-wal"), Path(f"{settings.cache_db_path}-shm")]
    cache_db_bytes = sum(_path_size_bytes(path) for path in cache_db_paths)
    filing_docs = Path(settings.filing_doc_cache_dir)
    filing_docs_bytes = _path_size_bytes(filing_docs)
    total_bytes = cache_db_bytes + filing_docs_bytes
    return {
        "total_bytes": total_bytes,
        "total_human": _format_bytes(total_bytes),
        "components": {
            "cache_db": {
                "path": str(cache_db),
                "bytes": cache_db_bytes,
                "human": _format_bytes(cache_db_bytes),
            },
            "filing_docs": {
                "path": str(filing_docs),
                "bytes": filing_docs_bytes,
                "human": _format_bytes(filing_docs_bytes),
            },
        },
    }


def _refresh_status_summary_snapshot(settings: Settings) -> dict[str, Any]:
    """Refresh bounded status snapshot fields outside the request path.

    This deliberately keeps aggregate work out of the HTTP request path. The
    filing document readiness query is refreshed here so the dashboard can show
    the real cache-readiness progress without making /api/v1/status rebuild it
    inline on every request.
    """

    cache = CacheStore(
        settings.cache_db_path,
        ticker_map_fetcher=ticker_map_fetcher_for_settings(settings),
    )
    try:
        storage_summary = _eqi_storage_summary(settings)
        docs_backlog = cache.filing_document_backlog_summary(
            stale_fetching_after_seconds=settings.filing_doc_fetching_stale_seconds
        )
        docs_by_status = {
            status: int(docs_backlog.get(status, 0) or 0)
            for status in ("ready", "pending", "fetching", "error")
            if int(docs_backlog.get(status, 0) or 0) > 0
        }
        def update_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
            snapshot["generated_at"] = datetime.now(timezone.utc).isoformat()
            snapshot["source"] = "bounded-refresh"
            snapshot["filing_docs"] = {
                "total": int(docs_backlog.get("total", 0) or 0),
                "by_status": docs_by_status,
                "backlog": docs_backlog,
            }
            snapshot["storage"] = storage_summary
            return snapshot

        return cache.update_status_summary_snapshot(update_snapshot)
    finally:
        cache.close()


def _run_status_summary_refresher(settings: Settings, stop: threading.Event) -> None:
    try:
        interval_seconds = float(os.getenv("EQI_STATUS_SUMMARY_REFRESH_SECONDS", "600"))
    except ValueError:
        interval_seconds = 600.0
    interval_seconds = max(interval_seconds, 60.0)
    while not stop.is_set():
        started = time.monotonic()
        try:
            _refresh_status_summary_snapshot(settings)
            LOGGER.info("Refreshed EQI status summary snapshot in %.1fs", time.monotonic() - started)
        except Exception:
            LOGGER.exception("Failed to refresh EQI status summary snapshot")
        stop.wait(interval_seconds)


def get_backfill_pipeline(
    cache: CacheStore = Depends(get_cache),
    schema: DilutionSchema = Depends(get_dilution_schema),
    settings: Settings = Depends(get_settings),
) -> BackfillPipeline:
    return BackfillPipeline(cache=cache, schema=schema, settings=settings)


def get_reconciliation_service(
    cache: CacheStore = Depends(get_cache),
    pipeline: BackfillPipeline = Depends(get_backfill_pipeline),
) -> ReconciliationService:
    return ReconciliationService(cache=cache, pipeline=pipeline)


def create_app() -> FastAPI:
    app = FastAPI(title="EQI", version="0.1.0")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=ALLOWED_CORS_ORIGINS,
        allow_methods=["GET", "OPTIONS"],
        allow_headers=["*"],
    )
    watcher_stop = threading.Event()
    docs_stop = threading.Event()
    status_stop = threading.Event()
    suspensions_stop = threading.Event()

    @app.on_event("startup")
    def initialize_cache_schema() -> None:
        settings = load_settings()
        started = time.monotonic()
        CacheStore.ensure_schema_initialized(settings.cache_db_path)
        DilutionSchema.ensure_schema_initialized(settings.cache_db_path)
        LOGGER.info("Initialized EQI cache schema in %.3fs", time.monotonic() - started)

    def _get_session_user(
        request: Request,
        *,
        settings: Settings,
        cache: CacheStore,
    ) -> dict[str, object] | None:
        if not settings.auth_enabled:
            return None
        token = request.cookies.get(settings.auth_cookie_name)
        if not token:
            return None
        token_h = hmac_hex(settings.auth_secret, token)
        user = cache.get_user_by_session_token_hmac(token_h)
        return user

    def _redirect_to_login(*, next_path: str) -> RedirectResponse:
        return RedirectResponse(url=f"/login?next={quote(next_path)}", status_code=302)

    def _require_api_user(
        request: Request,
        *,
        settings: Settings,
        cache: CacheStore,
    ) -> dict[str, object] | None:
        """Enforce API access when enabled, via session or API key."""
        if not settings.api_auth_enabled:
            return _get_session_user(request, settings=settings, cache=cache)

        user = _get_session_user(request, settings=settings, cache=cache)
        if user and bool(user.get("api_access")):
            return user

        key = request.headers.get(settings.api_key_header)
        if key:
            key_h = hmac_hex(settings.auth_secret, key)
            user_by_key = cache.get_user_by_api_key_hmac(key_h)
            if user_by_key and bool(user_by_key.get("api_access")):
                return user_by_key

        raise HTTPException(status_code=401, detail="API access requires a valid API key or session")

    def require_api_access(
        request: Request,
        settings: Settings = Depends(get_settings),
        cache: CacheStore = Depends(get_cache),
    ) -> dict[str, object] | None:
        return _require_api_user(request, settings=settings, cache=cache)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/", response_class=HTMLResponse)
    def index(
        request: Request,
        settings: Settings = Depends(get_settings),
        cache: CacheStore = Depends(get_cache),
    ) -> Response:
        user = _get_session_user(request, settings=settings, cache=cache)
        if settings.auth_enabled and not user:
            return _redirect_to_login(next_path="/")
        if settings.auth_enabled and user and not bool(user.get("ui_access")):
            return TEMPLATES.TemplateResponse(
                request,
                "login.html",
                {
                    "mode": "login",
                    "error": "UI access is not enabled for this account.",
                    "next": "/",
                    "allow_signup": bool(settings.auth_allow_signup),
                },
                status_code=403,
            )
        return TEMPLATES.TemplateResponse(
            request,
            "index.html",
            {"user": user, "auth_enabled": bool(settings.auth_enabled)},
        )

    @app.get("/filings/{filing_id}", response_class=HTMLResponse)
    def filing_page(
        request: Request,
        filing_id: int,
        settings: Settings = Depends(get_settings),
        cache: CacheStore = Depends(get_cache),
    ) -> Response:
        user = _get_session_user(request, settings=settings, cache=cache)
        if settings.auth_enabled and not user:
            return _redirect_to_login(next_path=f"/filings/{int(filing_id)}")
        if settings.auth_enabled and user and not bool(user.get("ui_access")):
            raise HTTPException(status_code=403, detail="UI access is not enabled for this account")
        event = cache.get_filing_event_by_id(filing_id)
        if not event:
            raise HTTPException(status_code=404, detail="Filing not found")
        return TEMPLATES.TemplateResponse(
            request,
            "filing.html",
            {"filing": event, "auth_enabled": bool(settings.auth_enabled)},
        )

    @app.get("/login", response_class=HTMLResponse)
    def login_page(
        request: Request,
        next: str = Query("/", alias="next"),  # noqa: A002
        settings: Settings = Depends(get_settings),
        cache: CacheStore = Depends(get_cache),
    ) -> Response:
        if not settings.auth_enabled:
            return RedirectResponse(url="/", status_code=302)
        user = _get_session_user(request, settings=settings, cache=cache)
        if settings.auth_enabled and user:
            return RedirectResponse(url=next or "/", status_code=302)
        return TEMPLATES.TemplateResponse(
            request,
            "login.html",
            {"mode": "login", "error": None, "next": next or "/", "allow_signup": bool(settings.auth_allow_signup)},
        )

    @app.post("/login")
    def login_submit(
        request: Request,
        email: str = Form(...),
        password: str = Form(...),
        next: str = Query("/", alias="next"),  # noqa: A002
        settings: Settings = Depends(get_settings),
        cache: CacheStore = Depends(get_cache),
    ) -> Response:
        if not settings.auth_enabled:
            raise HTTPException(status_code=400, detail="Auth is disabled")
        user = cache.get_user_by_email(email)
        if not user or not verify_password(password, str(user.get("password_hash") or "")):
            return TEMPLATES.TemplateResponse(
                request,
                "login.html",
                {"mode": "login", "error": "Invalid email or password.", "next": next or "/", "allow_signup": bool(settings.auth_allow_signup)},
                status_code=401,
            )

        token = new_token()
        cache.create_session(
            user_id=int(user["id"]),
            token_hmac=hmac_hex(settings.auth_secret, token),
            ttl_seconds=int(settings.auth_session_ttl_seconds),
        )
        resp = RedirectResponse(url=next or "/", status_code=302)
        resp.set_cookie(
            settings.auth_cookie_name,
            token,
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https",
            max_age=int(settings.auth_session_ttl_seconds),
        )
        return resp

    @app.get("/signup", response_class=HTMLResponse)
    def signup_page(
        request: Request,
        next: str = Query("/", alias="next"),  # noqa: A002
        settings: Settings = Depends(get_settings),
    ) -> Response:
        if not settings.auth_enabled:
            raise HTTPException(status_code=400, detail="Auth is disabled")
        if not settings.auth_allow_signup:
            raise HTTPException(status_code=404, detail="Signup disabled")
        return TEMPLATES.TemplateResponse(
            request,
            "login.html",
            {"mode": "signup", "error": None, "next": next or "/", "allow_signup": True},
        )

    @app.post("/signup")
    def signup_submit(
        request: Request,
        email: str = Form(...),
        password: str = Form(...),
        next: str = Query("/", alias="next"),  # noqa: A002
        settings: Settings = Depends(get_settings),
        cache: CacheStore = Depends(get_cache),
    ) -> Response:
        if not settings.auth_enabled:
            raise HTTPException(status_code=400, detail="Auth is disabled")
        if not settings.auth_allow_signup:
            raise HTTPException(status_code=404, detail="Signup disabled")
        if cache.get_user_by_email(email):
            return TEMPLATES.TemplateResponse(
                request,
                "login.html",
                {"mode": "signup", "error": "Email already registered.", "next": next or "/", "allow_signup": True},
                status_code=400,
            )
        if len(password) < 8:
            return TEMPLATES.TemplateResponse(
                request,
                "login.html",
                {"mode": "signup", "error": "Password must be at least 8 characters.", "next": next or "/", "allow_signup": True},
                status_code=400,
            )
        user_id = cache.create_user(
            email=email,
            password_hash=hash_password(password),
            ui_access=bool(settings.auth_default_ui_access),
            api_access=bool(settings.auth_default_api_access),
        )
        token = new_token()
        cache.create_session(
            user_id=user_id,
            token_hmac=hmac_hex(settings.auth_secret, token),
            ttl_seconds=int(settings.auth_session_ttl_seconds),
        )
        resp = RedirectResponse(url=next or "/", status_code=302)
        resp.set_cookie(
            settings.auth_cookie_name,
            token,
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https",
            max_age=int(settings.auth_session_ttl_seconds),
        )
        return resp

    @app.get("/logout")
    def logout(
        request: Request,
        settings: Settings = Depends(get_settings),
        cache: CacheStore = Depends(get_cache),
    ) -> Response:
        if settings.auth_enabled:
            token = request.cookies.get(settings.auth_cookie_name)
            if token:
                cache.delete_session_token_hmac(hmac_hex(settings.auth_secret, token))
        resp = RedirectResponse(url="/login", status_code=302)
        resp.delete_cookie(settings.auth_cookie_name)
        return resp

    def require_session_user(
        request: Request,
        settings: Settings = Depends(get_settings),
        cache: CacheStore = Depends(get_cache),
    ) -> dict[str, object]:
        if not settings.auth_enabled:
            raise HTTPException(status_code=400, detail="Auth is disabled")
        user = _get_session_user(request, settings=settings, cache=cache)
        if not user:
            raise HTTPException(status_code=401, detail="Not authenticated")
        return user

    @app.get("/account", response_class=HTMLResponse)
    def account_page(
        request: Request,
        settings: Settings = Depends(get_settings),
        cache: CacheStore = Depends(get_cache),
    ) -> Response:
        if not settings.auth_enabled:
            return RedirectResponse(url="/", status_code=302)
        user = _get_session_user(request, settings=settings, cache=cache)
        if not user:
            return _redirect_to_login(next_path="/account")
        keys = cache.list_api_keys(user_id=int(str(user["id"])))
        return TEMPLATES.TemplateResponse(
            request,
            "account.html",
            {"user": user, "keys": keys, "api_key_header": settings.api_key_header},
        )

    @app.get("/api/v1/me")
    def get_me(user: dict[str, object] = Depends(require_session_user)) -> dict[str, object]:
        return {
            "email": user.get("email"),
            "ui_access": bool(user.get("ui_access")),
            "api_access": bool(user.get("api_access")),
        }

    @app.post("/api/v1/api-keys")
    def create_api_key(
        request: Request,
        settings: Settings = Depends(get_settings),
        cache: CacheStore = Depends(get_cache),
        user: dict[str, object] = Depends(require_session_user),
    ) -> dict[str, object]:
        raw = f"eqi_{new_token(nbytes=24)}"
        prefix = raw[:12]
        cache.create_api_key(
            user_id=int(str(user["id"])),
            key_hmac=hmac_hex(settings.auth_secret, raw),
            prefix=prefix,
        )
        return {"api_key": raw, "prefix": prefix, "api_key_header": settings.api_key_header}

    @app.post("/api/v1/api-keys/{prefix}/revoke")
    def revoke_api_key(
        prefix: str,
        cache: CacheStore = Depends(get_cache),
        user: dict[str, object] = Depends(require_session_user),
    ) -> dict[str, object]:
        cache.revoke_api_key(user_id=int(str(user["id"])), prefix=prefix)
        return {"status": "ok"}

    @app.get("/api/v1/companies/{ticker}")
    def get_company(
        ticker: str,
        _api_user: dict[str, object] | None = Depends(require_api_access),
        service: CompanyService = Depends(get_company_service),
    ) -> dict[str, object]:
        try:
            data = service.get_company(ticker)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail="SEC data fetch failed") from exc
        if not data:
            raise HTTPException(status_code=404, detail="Ticker not found")
        return data

    @app.get("/api/v1/companies")
    def search_companies(
        query: str = Query(..., min_length=1),
        limit: int = Query(20, ge=1, le=100),
        offset: int = Query(0, ge=0),
        _api_user: dict[str, object] | None = Depends(require_api_access),
        service: CompanyService = Depends(get_company_service),
    ) -> dict[str, object]:
        try:
            results = service.search(query=query, limit=limit, offset=offset)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail="SEC data fetch failed") from exc
        return {"query": query, "limit": limit, "offset": offset, "results": results}

    @app.get("/api/v1/hq-countries")
    def search_hq_countries(
        query: str = Query(..., min_length=1),
        limit: int = Query(20, ge=1, le=100),
        _api_user: dict[str, object] | None = Depends(require_api_access),
        service: CompanyService = Depends(get_company_service),
    ) -> dict[str, object]:
        results = service.search_hq_countries(query=query, limit=limit)
        return {"query": query, "limit": limit, "results": results}

    def _parse_as_of(as_of: str | None) -> tuple[str | None, int | None]:
        raw = (as_of or "").strip()
        if not raw:
            return None, None
        try:
            if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
                dt = datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            else:
                dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
            return dt.strftime("%Y-%m-%d"), int(dt.timestamp())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid as_of format; use YYYY-MM-DD or ISO8601") from exc

    def _cik_to_ticker_cache_key(ticker: str) -> str:
        return ticker.strip().upper()

    def _classify_endpoint_result(status_code: int) -> str:
        if 200 <= status_code < 300:
            return "success"
        if status_code == 400:
            return "bad_request"
        if status_code == 404:
            return "not_found"
        if status_code == 503:
            return "db_busy"
        if status_code == 504:
            return "timeout"
        return "error"

    def _record_engine_endpoint_observation(*, route: str, result: str, status_code: int, elapsed_ms: float) -> None:
        if route not in _ENGINE_ENDPOINT_ROUTE_ENUMS or result not in _ENGINE_ENDPOINT_RESULT_ENUMS:
            return
        with _ENGINE_OBSERVABILITY_LOCK:
            stats = _ENGINE_OBSERVABILITY[route][result]
            stats["count"] = int(stats["count"]) + 1
            stats["duration_ms_sum"] = float(stats["duration_ms_sum"]) + elapsed_ms
            stats["duration_ms_max"] = max(float(stats["duration_ms_max"]), elapsed_ms)
            for bucket in _ENGINE_OBSERVABILITY_DURATION_BUCKETS_MS:
                if elapsed_ms <= float(bucket):
                    stats["duration_buckets"][str(bucket)] = int(stats["duration_buckets"][str(bucket)]) + 1
        LOGGER.info("eqi.engine_endpoint route=%s result=%s status=%s elapsed_ms=%.3f", route, result, status_code, elapsed_ms)

    def _engine_endpoint_observability_snapshot() -> dict[str, Any]:
        with _ENGINE_OBSERVABILITY_LOCK:
            routes: dict[str, Any] = {}
            for route, by_result in _ENGINE_OBSERVABILITY.items():
                route_counts: dict[str, int] = {}
                route_durations: dict[str, dict[str, float]] = {}
                route_buckets: dict[str, dict[str, int]] = {}
                for result, stats in by_result.items():
                    count = int(stats["count"])
                    route_counts[result] = count
                    route_buckets[result] = {k: int(v) for k, v in dict(stats["duration_buckets"]).items()}
                    route_durations[result] = {
                        "max": float(stats["duration_ms_max"]),
                        "avg": (float(stats["duration_ms_sum"]) / count) if count > 0 else 0.0,
                    }
                routes[route] = {
                    "counts": route_counts,
                    "duration_ms": route_durations,
                    "duration_buckets": route_buckets,
                }
        return {
            "routes": routes,
            "route_enum": sorted(_ENGINE_ENDPOINT_ROUTE_ENUMS),
            "result_enum": sorted(_ENGINE_ENDPOINT_RESULT_ENUMS),
            "duration_bucket_upper_bounds_ms": list(_ENGINE_OBSERVABILITY_DURATION_BUCKETS_MS),
        }

    @contextmanager
    def _timed_engine_endpoint(route: str) -> Generator[Callable[[int], None], None, None]:
        started = time.perf_counter()
        finished = False

        def finish(status_code: int) -> None:
            nonlocal finished
            if finished:
                return
            finished = True
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            result = _classify_endpoint_result(status_code)
            _record_engine_endpoint_observation(route=route, result=result, status_code=status_code, elapsed_ms=elapsed_ms)

        try:
            yield finish
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                finish(503)
                raise HTTPException(status_code=503, detail="Database busy") from exc
            finish(500)
            raise
        except HTTPException as exc:
            finish(exc.status_code)
            raise
        except Exception:
            finish(500)
            raise
        else:
            finish(200)

    def _get_cik_by_ticker(ticker: str, cache: CacheStore) -> str | None:
        norm = _cik_to_ticker_cache_key(ticker)
        if not norm:
            return None
        return cache.get_latest_cik_by_ticker(norm)

    @app.get("/api/v1/dilution/{ticker}/history")
    def get_dilution_history(
        ticker: str,
        as_of: str = Query(...),
        _api_user: dict[str, object] | None = Depends(require_api_access),
        cache: CacheStore = Depends(get_cache),
        schema: DilutionSchema = Depends(get_dilution_schema),
    ) -> dict[str, object]:
        _, as_of_ts = _parse_as_of(as_of)
        if as_of_ts is None:
            raise HTTPException(status_code=400, detail="as_of is required")
        cik = _get_cik_by_ticker(ticker, cache)
        if not cik:
            raise HTTPException(status_code=404, detail="Ticker not found")
        score = schema.get_dilution_score_pit(cik, as_of_ts)
        if not score:
            raise HTTPException(status_code=404, detail="No dilution score found for the requested date")
        return score

    @app.get("/api/v1/dilution/{ticker}/current")
    def get_dilution_current(
        ticker: str,
        _api_user: dict[str, object] | None = Depends(require_api_access),
        cache: CacheStore = Depends(get_cache),
        schema: DilutionSchema = Depends(get_dilution_schema),
    ) -> dict[str, object]:
        with _timed_engine_endpoint("dilution_current"):
            cik = _get_cik_by_ticker(ticker, cache)
            if not cik:
                raise HTTPException(status_code=404, detail="Ticker not found")
            score = schema.get_latest_dilution_score(cik)
            if not score:
                raise HTTPException(status_code=404, detail="No dilution score found")
            return score

    @app.get("/api/v1/issuer/{ticker}/state")
    def get_issuer_state_history(
        ticker: str,
        as_of: str = Query(...),
        _api_user: dict[str, object] | None = Depends(require_api_access),
        cache: CacheStore = Depends(get_cache),
        schema: DilutionSchema = Depends(get_dilution_schema),
    ) -> dict[str, object]:
        _, as_of_ts = _parse_as_of(as_of)
        if as_of_ts is None:
            raise HTTPException(status_code=400, detail="as_of is required")
        cik = _get_cik_by_ticker(ticker, cache)
        if not cik:
            raise HTTPException(status_code=404, detail="Ticker not found")
        state = schema.get_issuer_state_pit(cik, as_of_ts)
        if not state:
            raise HTTPException(status_code=404, detail="No issuer state found for the requested date")
        return state

    @app.get("/api/v1/offerings/{ticker}")
    def get_offerings_history(
        ticker: str,
        as_of: str = Query(...),
        _api_user: dict[str, object] | None = Depends(require_api_access),
        cache: CacheStore = Depends(get_cache),
        schema: DilutionSchema = Depends(get_dilution_schema),
    ) -> dict[str, object]:
        as_of_date, _ = _parse_as_of(as_of)
        if as_of_date is None:
            raise HTTPException(status_code=400, detail="as_of is required")
        cik = _get_cik_by_ticker(ticker, cache)
        if not cik:
            raise HTTPException(status_code=404, detail="Ticker not found")
        return {"ticker": ticker.upper(), "as_of": as_of_date, "offerings": schema.list_offerings_pit(cik, as_of_date)}

    @app.get("/api/v1/registrations/{ticker}")
    def get_registrations_history(
        ticker: str,
        as_of: str = Query(...),
        _api_user: dict[str, object] | None = Depends(require_api_access),
        cache: CacheStore = Depends(get_cache),
        schema: DilutionSchema = Depends(get_dilution_schema),
    ) -> dict[str, object]:
        as_of_date, _ = _parse_as_of(as_of)
        if as_of_date is None:
            raise HTTPException(status_code=400, detail="as_of is required")
        cik = _get_cik_by_ticker(ticker, cache)
        if not cik:
            raise HTTPException(status_code=404, detail="Ticker not found")
        return {"ticker": ticker.upper(), "as_of": as_of_date, "registrations": schema.list_registrations_pit(cik, as_of_date)}

    @app.get("/api/v1/warrants/{ticker}")
    def get_warrants_history(
        ticker: str,
        as_of: str = Query(...),
        _api_user: dict[str, object] | None = Depends(require_api_access),
        cache: CacheStore = Depends(get_cache),
        schema: DilutionSchema = Depends(get_dilution_schema),
    ) -> dict[str, object]:
        as_of_date, _ = _parse_as_of(as_of)
        if as_of_date is None:
            raise HTTPException(status_code=400, detail="as_of is required")
        cik = _get_cik_by_ticker(ticker, cache)
        if not cik:
            raise HTTPException(status_code=404, detail="Ticker not found")
        return {"ticker": ticker.upper(), "as_of": as_of_date, "warrants": schema.list_warrants_pit(cik, as_of_date)}

    @app.get("/api/v1/convertibles/{ticker}")
    def get_convertibles_history(
        ticker: str,
        as_of: str = Query(...),
        _api_user: dict[str, object] | None = Depends(require_api_access),
        cache: CacheStore = Depends(get_cache),
        schema: DilutionSchema = Depends(get_dilution_schema),
    ) -> dict[str, object]:
        as_of_date, _ = _parse_as_of(as_of)
        if as_of_date is None:
            raise HTTPException(status_code=400, detail="as_of is required")
        cik = _get_cik_by_ticker(ticker, cache)
        if not cik:
            raise HTTPException(status_code=404, detail="Ticker not found")
        return {"ticker": ticker.upper(), "as_of": as_of_date, "convertibles": schema.list_convertibles_pit(cik, as_of_date)}

    @app.get("/api/v1/pit/manifest")
    def get_pit_manifest(
        source_start: str | None = Query(None),
        source_end: str | None = Query(None),
        extraction_version: str = Query("deterministic", min_length=1),
        _api_user: dict[str, object] | None = Depends(require_api_access),
        cache: CacheStore = Depends(get_cache),
    ) -> dict[str, object]:
        start_date, _ = _parse_as_of(source_start) if source_start else (None, None)
        end_date, _ = _parse_as_of(source_end) if source_end else (None, None)
        if start_date and end_date and start_date > end_date:
            raise HTTPException(status_code=400, detail="source_start must be <= source_end")
        return cache.pit_dataset_manifest(
            source_start=start_date,
            source_end=end_date,
            extraction_version=extraction_version,
        )

    @app.get("/api/v1/research/walk-forward")
    def get_walk_forward_validation_pack(
        source_start: str | None = Query(None),
        source_end: str | None = Query(None),
        extraction_version: str = Query("deterministic", min_length=1),
        min_temporal_folds: int = Query(3, ge=1, le=20),
        _api_user: dict[str, object] | None = Depends(require_api_access),
        cache: CacheStore = Depends(get_cache),
    ) -> dict[str, object]:
        start_date, _ = _parse_as_of(source_start) if source_start else (None, None)
        end_date, _ = _parse_as_of(source_end) if source_end else (None, None)
        if start_date and end_date and start_date > end_date:
            raise HTTPException(status_code=400, detail="source_start must be <= source_end")
        return cache.walk_forward_validation_evidence_pack(
            source_start=start_date,
            source_end=end_date,
            extraction_version=extraction_version,
            min_temporal_folds=min_temporal_folds,
        )

    @app.get("/api/v1/signals/contract")
    def get_signal_contract(
        source_start: str | None = Query(None),
        source_end: str | None = Query(None),
        extraction_version: str = Query("deterministic", min_length=1),
        _api_user: dict[str, object] | None = Depends(require_api_access),
        cache: CacheStore = Depends(get_cache),
    ) -> dict[str, object]:
        start_date, _ = _parse_as_of(source_start) if source_start else (None, None)
        end_date, _ = _parse_as_of(source_end) if source_end else (None, None)
        if start_date and end_date and start_date > end_date:
            raise HTTPException(status_code=400, detail="source_start must be <= source_end")
        return cache.deterministic_signal_contract(
            source_start=start_date,
            source_end=end_date,
            extraction_version=extraction_version,
        )

    @app.get("/api/v1/signals/paper-gate")
    def get_signal_paper_gate(
        validation_evidence_ref: str | None = Query(None),
        source_start: str | None = Query(None),
        source_end: str | None = Query(None),
        extraction_version: str = Query("deterministic", min_length=1),
        _api_user: dict[str, object] | None = Depends(require_api_access),
        cache: CacheStore = Depends(get_cache),
    ) -> dict[str, object]:
        start_date, _ = _parse_as_of(source_start) if source_start else (None, None)
        end_date, _ = _parse_as_of(source_end) if source_end else (None, None)
        if start_date and end_date and start_date > end_date:
            raise HTTPException(status_code=400, detail="source_start must be <= source_end")
        return cache.paper_shadow_gate(
            validation_evidence_ref=validation_evidence_ref,
            source_start=start_date,
            source_end=end_date,
            extraction_version=extraction_version,
        )

    @app.get("/api/v1/risk/readiness")
    def get_risk_readiness(
        target_stage: str = Query("paper", pattern="^(paper|shadow|live|capital_at_risk)$"),
        source_start: str | None = Query(None),
        source_end: str | None = Query(None),
        extraction_version: str = Query("deterministic", min_length=1),
        risk_signoff_ref: str | None = Query(None),
        _api_user: dict[str, object] | None = Depends(require_api_access),
        cache: CacheStore = Depends(get_cache),
    ) -> dict[str, object]:
        start_date, _ = _parse_as_of(source_start) if source_start else (None, None)
        end_date, _ = _parse_as_of(source_end) if source_end else (None, None)
        if start_date and end_date and start_date > end_date:
            raise HTTPException(status_code=400, detail="source_start must be <= source_end")
        return cache.risk_readiness_gate(
            target_stage=target_stage,
            risk_signoff_ref=risk_signoff_ref,
            source_start=start_date,
            source_end=end_date,
            extraction_version=extraction_version,
        )

    def parse_window_seconds(value: str) -> int:
        raw = (value or "").strip().lower()
        if not raw:
            raise ValueError("empty")
        if raw.isdigit():
            return int(raw)
        unit = raw[-1]
        num = raw[:-1]
        if not num.isdigit():
            raise ValueError("invalid window")
        n = int(num)
        if unit == "s":
            return n
        if unit == "m":
            return n * 60
        if unit == "h":
            return n * 60 * 60
        if unit == "d":
            return n * 60 * 60 * 24
        raise ValueError("invalid unit")

    @app.get("/api/v1/filings/recent")
    def get_recent_filings(
        window: str = Query("15m"),
        limit: int = Query(100, ge=1, le=1000),
        sort: str = Query("newest", pattern="^(newest|score)$"),
        forms: list[str] | None = Query(None),
        tickers: list[str] | None = Query(None),
        _api_user: dict[str, object] | None = Depends(require_api_access),
        cache: CacheStore = Depends(get_cache),
    ) -> dict[str, object]:
        with _timed_engine_endpoint("filings_recent"):
            try:
                window_seconds = parse_window_seconds(window)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid window") from exc
            since_epoch = int(time.time()) - window_seconds
            norm_forms = [f.strip().upper() for f in forms] if forms else None
            norm_tickers = [t.strip().upper() for t in tickers] if tickers else None
            events = cache.list_filing_events(
                since_epoch=since_epoch,
                limit=limit,
                forms=norm_forms,
                tickers=norm_tickers,
            )
            now_epoch = int(time.time())
            for e in events:
                score_filing_event(e, now_epoch=now_epoch)
            if sort == "score":
                events.sort(
                    key=lambda e: (
                        float(e.get("score") or 0.0),
                        int(e.get("discovered_at") or 0),
                        int(e.get("id") or 0),
                    ),
                    reverse=True,
                )
        return {"window": window, "limit": limit, "sort": sort, "count": len(events), "events": events}

    @app.get("/api/v1/trading-suspensions")
    def get_trading_suspensions(
        window: str = Query("14d"),
        current: bool = Query(False),
        after_id: int = Query(0, ge=0),
        limit: int = Query(100, ge=1, le=1000),
        symbols: list[str] | None = Query(None),
        now: int | None = Query(None, ge=0),
        _api_user: dict[str, object] | None = Depends(require_api_access),
        cache: CacheStore = Depends(get_cache),
    ) -> dict[str, object]:
        try:
            window_seconds = parse_window_seconds(window)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid window") from exc
        reference_now = int(time.time()) if now is None else int(now)
        since_epoch = reference_now - window_seconds
        norm_symbols = [s.strip().upper() for s in symbols] if symbols else None
        events = cache.list_sec_trading_suspensions(
            since_epoch=since_epoch,
            current_only=current,
            now_epoch=reference_now,
            symbols=norm_symbols,
            after_id=after_id,
            limit=limit,
        )
        return {
            "window": window,
            "current": current,
            "after_id": after_id,
            "limit": limit,
            "count": len(events),
            "events": events,
        }

    @app.post("/api/v1/trading-suspensions/poll")
    def poll_trading_suspensions(
        _api_user: dict[str, object] | None = Depends(require_api_access),
        settings: Settings = Depends(get_settings),
        cache: CacheStore = Depends(get_cache),
        sec: SecClient = Depends(get_sec_client),
    ) -> dict[str, object]:
        watcher = TradingSuspensionWatcher(
            rss_url=settings.trading_suspensions_rss_url,
            poll_interval_seconds=settings.trading_suspensions_poll_interval_seconds,
            suspension_window_days=settings.trading_suspensions_window_days,
        )
        inserted = watcher.poll_once(sec=sec, cache=cache)
        return {"inserted": inserted}

    @app.get("/api/v1/status")
    def get_status(
        detail: str = Query("summary", pattern="^(summary|full)$"),
        settings: Settings = Depends(get_settings),
        cache: CacheStore = Depends(get_cache),
    ) -> dict[str, object]:
        # app_state is a durable, local cache-only status record (no SEC calls).
        full_detail = detail == "full"
        status_snapshot = cache.get_status_summary_snapshot()
        if full_detail:
            # Full detail remains an explicit diagnostics path. The default
            # summary endpoint must only read the bounded-latency snapshot.
            total_events = cache.count_filing_events()
            ticker_mapping_quality = cache.ticker_mapping_quality_summary()
            total_docs = cache.count_filing_documents()
            docs_by_status = cache.count_filing_documents_by_status()
            storage_summary = _eqi_storage_summary(settings)
            docs_backlog = cache.filing_document_backlog_summary(
                stale_fetching_after_seconds=settings.filing_doc_fetching_stale_seconds
            )
            shares_coverage = cache.shares_enrichment_coverage_summary()
            offering_fact_coverage = cache.offering_fact_coverage_summary()
        else:
            store_raw = status_snapshot.get("store")
            store_snapshot: dict[str, Any] = store_raw if isinstance(store_raw, dict) else {}
            total_events = int(store_snapshot.get("total_events") or 0)
            ticker_mapping_quality = status_snapshot.get("ticker_mapping") or cache._empty_ticker_mapping_summary()
            filing_docs_raw = status_snapshot.get("filing_docs")
            filing_docs_snapshot: dict[str, Any] = filing_docs_raw if isinstance(filing_docs_raw, dict) else {}
            total_docs = int(filing_docs_snapshot.get("total") or 0)
            by_status_raw = filing_docs_snapshot.get("by_status")
            docs_by_status = by_status_raw if isinstance(by_status_raw, dict) else {}
            backlog_raw = filing_docs_snapshot.get("backlog")
            docs_backlog = backlog_raw if isinstance(backlog_raw, dict) else cache._empty_filing_document_backlog_summary()
            storage_summary = status_snapshot.get("storage") or cache._empty_storage_summary()
            shares_coverage = status_snapshot.get("shares_enrichment_coverage") or cache._empty_shares_enrichment_summary()
            offering_fact_coverage = status_snapshot.get("offering_fact_counts") or cache._empty_offering_fact_counts_summary()
        backfill_in_progress = cache.get_state("backfill.in_progress")
        backfill_started_at = cache.get_state("backfill.started_at")
        backfill_finished_at = cache.get_state("backfill.finished_at")
        backfill_scanned_days = cache.get_state("backfill.scanned_days")
        backfill_seen = cache.get_state("backfill.seen")
        backfill_relevant = cache.get_state("backfill.relevant")
        backfill_inserted = cache.get_state("backfill.inserted")
        backfill_latest_filed_date = cache.get_state("backfill.latest_filed_date")
        historical_repair_in_progress = cache.get_state("historical_repair.in_progress")
        historical_repair_started_at = cache.get_state("historical_repair.started_at")
        historical_repair_finished_at = cache.get_state("historical_repair.finished_at")
        historical_repair_current_month = cache.get_state("historical_repair.current_month")
        historical_repair_start_date = cache.get_state("historical_repair.start_date")
        historical_repair_end_date = cache.get_state("historical_repair.end_date")
        historical_repair_max_months = cache.get_state("historical_repair.max_months_per_run")
        historical_repair_heartbeat_at = cache.get_state("historical_repair.heartbeat_at")
        historical_repair_lease_ttl_seconds = cache.get_state("historical_repair.lease_ttl_seconds")
        historical_repair_last_result = cache.get_state("historical_repair.last_result")
        historical_repair_last_error = cache.get_state("historical_repair.last_error")
        historical_repair_checkpoint_year = cache.get_state("backfill_pipeline.last_year")
        historical_repair_checkpoint_month = cache.get_state("backfill_pipeline.last_month")
        historical_repair_checkpoint_start = cache.get_state("backfill_pipeline.range_start")
        historical_repair_checkpoint_end = cache.get_state("backfill_pipeline.range_end")
        historical_repair_checkpoint_updated_at = cache.get_state("backfill_pipeline.updated_at")
        last_poll_at = cache.get_state("watcher.last_poll_at")
        last_poll_seen = cache.get_state("watcher.last_poll_seen")
        last_poll_relevant = cache.get_state("watcher.last_poll_relevant")
        last_poll_inserted = cache.get_state("watcher.last_poll_inserted")
        last_inserted_at = cache.get_state("watcher.last_inserted_at")
        last_poll_latest_updated_at = cache.get_state("watcher.last_poll_latest_updated_at")
        suspension_last_poll_at = cache.get_state("sec_suspensions.last_poll_at")
        suspension_last_poll_seen = cache.get_state("sec_suspensions.last_poll_seen")
        suspension_last_poll_inserted = cache.get_state("sec_suspensions.last_poll_inserted")
        suspension_last_error = cache.get_state("sec_suspensions.last_error")
        enrich_in_progress = cache.get_state("enrich.shares.in_progress")
        enrich_started_at = cache.get_state("enrich.shares.started_at")
        enrich_finished_at = cache.get_state("enrich.shares.finished_at")
        enrich_last_run_at = cache.get_state("enrich.shares.last_run_at")
        enrich_last_processed_ciks = cache.get_state("enrich.shares.last_processed_ciks")
        enrich_last_updated_rows = cache.get_state("enrich.shares.last_updated_rows")
        enrich_total_ciks_processed = cache.get_state("enrich.shares.total_ciks_processed")
        enrich_total_rows_updated = cache.get_state("enrich.shares.total_rows_updated")
        enrich_remaining_ciks = cache.get_state("enrich.shares.remaining_ciks")
        reconciliation_in_progress = cache.get_state("reconciliation.in_progress")
        reconciliation_started_at = cache.get_state("reconciliation.started_at")
        reconciliation_finished_at = cache.get_state("reconciliation.finished_at")
        reconciliation_last_result = cache.get_state("reconciliation.last_result")
        reconciliation_last_successful_repair_at = cache.get_state("reconciliation.last_successful_repair_at")
        pit_manifest = cache.pit_dataset_manifest() if full_detail else None
        walk_forward_validation = cache.walk_forward_validation_evidence_pack() if full_detail else None
        signal_contract = cache.deterministic_signal_contract() if full_detail else None
        signal_paper_gate = cache.paper_shadow_gate() if full_detail else None
        risk_readiness = cache.risk_readiness_gate(target_stage="paper") if full_detail else None

        historical_repair_active = bool(historical_repair_in_progress) if historical_repair_in_progress is not None else False
        remaining_months = None
        if isinstance(historical_repair_last_result, dict):
            try:
                remaining_months = int(historical_repair_last_result.get("remaining_months_estimate") or 0)
            except (TypeError, ValueError):
                remaining_months = None
        if historical_repair_active:
            historical_repair_state = "running"
        elif historical_repair_last_error is not None:
            historical_repair_state = "error"
        elif remaining_months is not None and remaining_months > 0:
            historical_repair_state = "waiting_next_run"
        elif remaining_months == 0 and historical_repair_last_result is not None:
            historical_repair_state = "complete"
        else:
            historical_repair_state = "not_started"

        hint = None
        if total_events == 0:
            hint = (
                "This environment currently has an empty local event store. "
                "It will populate when a dilution-relevant filing appears in EDGAR's current feed "
                "or after the daily-index backfill completes."
            )

        payload: dict[str, object] = {
            "detail": detail,
            "backfill": {
                "configured_on_start": bool(settings.backfill_on_start),
                "days": int(settings.backfill_days),
                "max_events": int(settings.backfill_max_events),
                "in_progress": bool(backfill_in_progress) if backfill_in_progress is not None else False,
                "started_at": backfill_started_at,
                "finished_at": backfill_finished_at,
                "scanned_days": backfill_scanned_days,
                "seen": backfill_seen,
                "relevant": backfill_relevant,
                "inserted": backfill_inserted,
                "latest_filed_date": backfill_latest_filed_date,
            },
            "historical_repair": {
                "start_date": historical_repair_start_date or settings.backfill_start_date,
                "end_date": historical_repair_end_date or settings.backfill_end_date,
                "max_months_per_run": int(historical_repair_max_months or settings.backfill_max_months_per_run),
                "in_progress": bool(historical_repair_in_progress) if historical_repair_in_progress is not None else False,
                "state": historical_repair_state,
                "started_at": historical_repair_started_at,
                "finished_at": historical_repair_finished_at,
                "heartbeat_at": historical_repair_heartbeat_at,
                "lease_ttl_seconds": int(historical_repair_lease_ttl_seconds or settings.backfill_repair_lease_ttl_seconds),
                "current_month": historical_repair_current_month,
                "last_result": historical_repair_last_result,
                "last_error": historical_repair_last_error,
                "restart": {
                    "safe_to_start": not historical_repair_active,
                    "mode": "cronjob",
                    "name": "eqi-historical-repair",
                    "max_months_per_run": int(historical_repair_max_months or settings.backfill_max_months_per_run),
                    "reason": "bounded repair processes one checkpoint month per run and resumes from stored checkpoint",
                },
                "checkpoint": {
                    "year": historical_repair_checkpoint_year,
                    "month": historical_repair_checkpoint_month,
                    "range_start": historical_repair_checkpoint_start,
                    "range_end": historical_repair_checkpoint_end,
                    "updated_at": historical_repair_checkpoint_updated_at,
                },
            },
            "watcher": {
                "enabled": bool(settings.enable_filing_watcher),
                "sec_rate_limit_rps": float(settings.sec_rate_limit_rps),
                "edgar_poll_interval_seconds": float(settings.edgar_poll_interval_seconds),
                "edgar_atom_count": int(settings.edgar_atom_count),
                "last_poll_at": last_poll_at,
                "last_poll_seen": last_poll_seen,
                "last_poll_relevant": last_poll_relevant,
                "last_poll_inserted": last_poll_inserted,
                "last_inserted_at": last_inserted_at,
                "last_poll_latest_updated_at": last_poll_latest_updated_at,
            },
            "trading_suspensions": {
                "enabled": bool(settings.enable_trading_suspensions_watcher),
                "rss_url": settings.trading_suspensions_rss_url,
                "poll_interval_seconds": float(settings.trading_suspensions_poll_interval_seconds),
                "window_days": int(settings.trading_suspensions_window_days),
                "last_poll_at": suspension_last_poll_at,
                "last_poll_seen": suspension_last_poll_seen,
                "last_poll_inserted": suspension_last_poll_inserted,
                "last_error": suspension_last_error,
            },
            "shares_enrichment": {
                "enabled": bool(settings.enable_shares_enrichment),
                "batch_ciks": int(settings.shares_enrichment_batch_ciks),
                "interval_seconds": float(settings.shares_enrichment_interval_seconds),
                "in_progress": bool(enrich_in_progress) if enrich_in_progress is not None else False,
                "started_at": enrich_started_at,
                "finished_at": enrich_finished_at,
                "last_run_at": enrich_last_run_at,
                "last_processed_ciks": enrich_last_processed_ciks,
                "last_updated_rows": enrich_last_updated_rows,
                "total_ciks_processed": enrich_total_ciks_processed,
                "total_rows_updated": enrich_total_rows_updated,
                "remaining_ciks": enrich_remaining_ciks,
                "coverage": shares_coverage,
            },
            "ticker_mapping": ticker_mapping_quality,
            "reconciliation": {
                "canonical_form_scope": list(CANONICAL_DILUTION_FORM_SCOPE),
                "daily_lag_days": int(settings.reconciliation_daily_lag_days),
                "rolling_days": int(settings.reconciliation_rolling_days),
                "in_progress": bool(reconciliation_in_progress) if reconciliation_in_progress is not None else False,
                "started_at": reconciliation_started_at,
                "finished_at": reconciliation_finished_at,
                "last_successful_repair_at": reconciliation_last_successful_repair_at,
                "last_result": reconciliation_last_result,
                "watcher_freshness": {
                    "last_poll_at": last_poll_at,
                    "last_inserted_at": last_inserted_at,
                    "last_poll_latest_updated_at": last_poll_latest_updated_at,
                },
            },
            "filing_docs": {
                "enabled": bool(settings.enable_filing_doc_cache),
                "cache_dir": settings.filing_doc_cache_dir,
                "doc_rate_limit_rps": float(settings.filing_doc_rate_limit_rps),
                "worker_interval_seconds": float(settings.filing_doc_worker_interval_seconds),
                "max_attempts": int(settings.filing_doc_max_attempts),
                "initial_backfill_events": int(settings.filing_doc_initial_backfill_events),
                "fetching_stale_seconds": int(settings.filing_doc_fetching_stale_seconds),
                "total": int(total_docs),
                "by_status": docs_by_status,
                "backlog": docs_backlog,
            },
            "offering_facts": {"coverage": offering_fact_coverage},
            "store": {"total_events": int(total_events)},
            "storage": storage_summary,
            "engine_endpoint_observability": _engine_endpoint_observability_snapshot(),
            "hint": hint,
        }
        if full_detail:
            if (
                pit_manifest is None
                or walk_forward_validation is None
                or signal_contract is None
                or signal_paper_gate is None
                or risk_readiness is None
            ):
                raise RuntimeError("full status detail was requested but diagnostics were not computed")
            payload.update(
                {
                "pit_manifest": pit_manifest,
                "walk_forward_validation": {
                    "validation_status": walk_forward_validation["validation_status"],
                    "stop_the_line": walk_forward_validation["stop_the_line"],
                    "paper_trading_eligibility": walk_forward_validation["paper_trading_eligibility"],
                    "walk_forward_results": walk_forward_validation["walk_forward_results"],
                },
                "signal_contract": {
                    "contract_name": signal_contract["contract_name"],
                    "contract_version": signal_contract["contract_version"],
                    "sha256": signal_contract["serialization"]["sha256"],
                    "deterministic": signal_contract["deterministic"],
                    "execution_path": signal_contract["execution_path"],
                },
                "signal_paper_gate": {
                    "decision": signal_paper_gate["decision"],
                    "stop_the_line": signal_paper_gate["stop_the_line"],
                    "contract_sha256": signal_paper_gate["contract_sha256"],
                },
                "risk_readiness": {
                    "decision": risk_readiness["decision"],
                    "stop_the_line": risk_readiness["stop_the_line"],
                    "target_stage": risk_readiness["target_stage"],
                    "risk_control_state": risk_readiness["risk_control_state"],
                    "signal_gate_decision": risk_readiness["signal_gate_decision"],
                },
            }
            )
        return payload

    @app.post("/api/v1/admin/backfill")
    def trigger_backfill(
        payload: BackfillRequest = Body(default_factory=BackfillRequest),
        _api_user: dict[str, object] | None = Depends(require_api_access),
        pipeline: BackfillPipeline = Depends(get_backfill_pipeline),
        settings: Settings = Depends(get_settings),
    ) -> dict[str, object]:
        start_date = payload.start_date or settings.backfill_start_date
        end_date = payload.end_date or settings.backfill_end_date or datetime.now(timezone.utc).date().isoformat()
        max_months = payload.max_months or settings.backfill_max_months_per_run
        try:
            result = pipeline.resume_backfill(max_months=max_months) if payload.resume else pipeline.backfill_range(start_date, end_date, max_months=max_months)
        except HistoricalRepairAlreadyRunning as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "result": result.__dict__}

    @app.post("/api/v1/admin/reconcile")
    def trigger_reconciliation(
        payload: ReconciliationRequest = Body(default_factory=ReconciliationRequest),
        _api_user: dict[str, object] | None = Depends(require_api_access),
        reconciliation: ReconciliationService = Depends(get_reconciliation_service),
    ) -> dict[str, object]:
        if payload.mode == "range":
            if not payload.start_date or not payload.end_date:
                raise HTTPException(status_code=400, detail="start_date and end_date are required for range mode")
            result = reconciliation.reconcile_range(
                start_date=payload.start_date,
                end_date=payload.end_date,
                mode="range",
            )
            return {"ok": True, "result": result.__dict__}
        if payload.mode == "daily_t_plus_one":
            result = reconciliation.reconcile_daily()
            return {"ok": True, "result": result.__dict__}
        if payload.mode == "rolling_repair":
            result = reconciliation.reconcile_rolling()
            return {"ok": True, "result": result.__dict__}
        result_map = reconciliation.reconcile_daily_and_rolling()
        return {"ok": True, "result": {name: result.__dict__ for name, result in result_map.items()}}

    @app.post("/api/v1/admin/retention/cleanup")
    def trigger_retention_cleanup(
        _api_user: dict[str, object] | None = Depends(require_api_access),
        cache: CacheStore = Depends(get_cache),
        schema: DilutionSchema = Depends(get_dilution_schema),
        settings: Settings = Depends(get_settings),
    ) -> dict[str, object]:
        result = cleanup_old_documents(cache=cache, schema=schema, settings=settings)
        return {"ok": True, "result": result}

    def _ai_get_state(cache: CacheStore) -> dict[str, object]:
        return {
            "state": cache.get_state("ai.state") or "stopped",
            "started_at": cache.get_state("ai.started_at"),
            "ready_at": cache.get_state("ai.ready_at"),
            "last_error": cache.get_state("ai.last_error"),
            "provider": os.getenv("EQI_AI_PROVIDER", "mock"),
            "auto_start": os.getenv("EQI_AI_AUTO_START", "true").strip().lower() in ("1", "true", "yes", "on"),
        }

    def _ai_set_state(cache: CacheStore, state: str, *, error: str | None = None) -> None:
        cache.set_state("ai.state", state)
        if state == "starting":
            cache.set_state("ai.started_at", int(time.time()))
            cache.set_state("ai.last_error", None)
        if state == "ready":
            cache.set_state("ai.ready_at", int(time.time()))
            cache.set_state("ai.last_error", None)
        if state == "error":
            cache.set_state("ai.last_error", error or "unknown error")

    def _ai_start(settings: Settings, cache: CacheStore, provider: str) -> None:
        provider = (provider or "mock").strip().lower()
        if provider == "openai":
            allow_public = os.getenv("EQI_AI_ALLOW_PUBLIC", "false").strip().lower() in (
                "1",
                "true",
                "yes",
                "on",
            )
            if not allow_public and not (settings.auth_enabled or settings.api_auth_enabled):
                _ai_set_state(
                    cache,
                    "error",
                    error="OpenAI is disabled without auth. Set EQI_AI_ALLOW_PUBLIC=true for local testing.",
                )
                return
            # OpenAI is "ready" immediately if a key is configured.
            api_key = os.getenv("OPENAI_API_KEY", "").strip()
            if not api_key:
                _ai_set_state(cache, "error", error="OPENAI_API_KEY is not configured")
                return
            _ai_set_state(cache, "ready")
            return

        # Mock provider: simulated “cold start” for preview environments.
        delay = float(os.getenv("EQI_AI_MOCK_START_DELAY_SECONDS", "2.5"))

        def boot() -> None:
            cache2 = CacheStore(
                settings.cache_db_path,
                ticker_map_fetcher=ticker_map_fetcher_for_settings(settings),
            )
            try:
                time.sleep(max(0.0, delay))
                _ai_set_state(cache2, "ready")
            finally:
                cache2.close()

        thread = threading.Thread(target=boot, name="eqi-ai-bootstrap", daemon=True)
        thread.start()
        app.state.ai_bootstrap_thread = thread

    @app.get("/api/v1/ai/status")
    def get_ai_status(cache: CacheStore = Depends(get_cache)) -> dict[str, object]:
        return _ai_get_state(cache)

    @app.post("/api/v1/ai/start")
    def start_ai(
        settings: Settings = Depends(get_settings),
        cache: CacheStore = Depends(get_cache),
    ) -> dict[str, object]:
        state = _ai_get_state(cache)
        if state["state"] in ("starting", "ready"):
            return state
        _ai_set_state(cache, "starting")
        _ai_start(settings, cache, str(state.get("provider") or "mock"))
        return _ai_get_state(cache)

    @app.post("/api/v1/ai/ask")
    def ask_ai(
        payload: AIAskRequest = Body(...),
        settings: Settings = Depends(get_settings),
        cache: CacheStore = Depends(get_cache),
    ) -> JSONResponse:
        ticker = payload.ticker.strip().upper()
        question = payload.question.strip()
        provider = os.getenv("EQI_AI_PROVIDER", "mock").strip().lower()
        auto_start = os.getenv("EQI_AI_AUTO_START", "true").strip().lower() in ("1", "true", "yes", "on")

        state = _ai_get_state(cache)
        if state["state"] == "error":
            msg = str(state.get("last_error") or "AI is in an error state")
            # If the only reason is the safety guardrail, treat this as forbidden (not a transient outage).
            status_code = 403 if "EQI_AI_ALLOW_PUBLIC" in msg or "disabled without auth" in msg.lower() else 503
            return JSONResponse(
                status_code=status_code,
                content={
                    "status": "error",
                    "message": msg,
                    "ai": state,
                },
            )
        if state["state"] != "ready":
            if auto_start and state["state"] == "stopped":
                _ai_set_state(cache, "starting")
                _ai_start(settings, cache, provider)
                state = _ai_get_state(cache)
                if state["state"] == "error":
                    msg = str(state.get("last_error") or "AI is not configured")
                    status_code = 403 if "EQI_AI_ALLOW_PUBLIC" in msg or "disabled without auth" in msg.lower() else 503
                    return JSONResponse(
                        status_code=status_code,
                        content={
                            "status": "error",
                            "message": msg,
                            "ai": state,
                        },
                    )
            return JSONResponse(
                status_code=202,
                content={
                    "status": state["state"],
                    "message": "AI model is starting; please wait and retry.",
                    "ai": state,
                },
            )

        since_epoch = int(time.time()) - (30 * 24 * 60 * 60)
        events = cache.list_filing_events(
            since_epoch=since_epoch,
            limit=20,
            forms=None,
            tickers=[ticker],
        )
        citations = []
        seen = set()
        for e in events:
            url = e.get("index_url")
            if not url or url in seen:
                continue
            seen.add(url)
            citations.append(url)

        bullets = []
        for e in events[:10]:
            bullets.append(
                f"- {e.get('form_type') or 'N/A'} filed {e.get('filed_date') or 'N/A'} "
                f"({e.get('index_url') or 'no link'})"
            )

        # Best-effort: attach small excerpts from cached filing text when available (no embeddings yet).
        def _keywords(q: str) -> list[str]:
            import re

            stop = {
                "what",
                "when",
                "where",
                "which",
                "about",
                "please",
                "could",
                "would",
                "should",
                "ticker",
                "filing",
                "filed",
                "forms",
                "form",
                "sec",
                "edgar",
                "dilution",
                "shares",
                "stock",
                "company",
            }
            toks = re.findall(r"[a-z0-9]{4,}", (q or "").lower())
            out: list[str] = []
            for t in toks:
                if t in stop:
                    continue
                if t not in out:
                    out.append(t)
                if len(out) >= 8:
                    break
            return out

        def _find_snippet(text: str, kws: list[str]) -> str | None:
            if not text or not kws:
                return None
            lower = text.lower()
            for kw in kws:
                idx = lower.find(kw)
                if idx < 0:
                    continue
                start = max(0, idx - 400)
                end = min(len(text), idx + len(kw) + 400)
                snippet = text[start:end].strip()
                if snippet:
                    return snippet
            return None

        snippets: list[dict[str, str]] = []
        kws = _keywords(question)
        if kws:
            for e in events[:10]:
                if len(snippets) >= 3:
                    break
                accession = str(e.get("accession") or "").strip()
                if not accession:
                    continue
                if str(e.get("doc_status") or "").lower() != "ready":
                    continue
                doc = cache.get_filing_document(accession) or {}
                text_path = str(doc.get("text_path") or "").strip()
                if not text_path:
                    continue
                p = Path(text_path)
                if not p.is_file():
                    continue
                try:
                    text = p.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                # Keep context bounded even if the file is huge.
                text = text[:500000]
                snippet = _find_snippet(text, kws)
                if not snippet:
                    continue
                snippets.append(
                    {
                        "accession": accession,
                        "form_type": str(e.get("form_type") or ""),
                        "filed_date": str(e.get("filed_date") or ""),
                        "index_url": str(e.get("index_url") or ""),
                        "snippet": snippet,
                    }
                )

        if provider == "mock":
            answer_lines = [
                "Mock answer (no LLM runtime).",
                "",
                f"Question: {question}",
                "",
                f"Most recent dilution-relevant filings we have cached for {ticker} (last 30d):",
            ]
            if bullets:
                answer_lines.extend(bullets)
            else:
                answer_lines.append("- None in local cache window.")
            if snippets:
                answer_lines.extend(["", "Best-effort excerpts from cached filing text (keyword match):"])
                for s in snippets:
                    answer_lines.append(f"- {s.get('form_type') or 'N/A'} ({s.get('index_url') or 'no link'})")
                    answer_lines.append(f"  {s.get('snippet') or ''}")
            answer_lines.extend(
                [
                    "",
                    "Next step: enable a real AI provider (OpenAI or RunPod) to answer arbitrary questions using filing text.",
                ]
            )
            answer = "\n".join(answer_lines)
            return JSONResponse(
                status_code=200,
                content={
                    "status": "ok",
                    "provider": "mock",
                    "ticker": ticker,
                    "answer": answer,
                    "citations": citations,
                    "events": events[:10],
                    "snippets": snippets,
                },
            )

        if provider == "openai":
            allow_public = os.getenv("EQI_AI_ALLOW_PUBLIC", "false").strip().lower() in (
                "1",
                "true",
                "yes",
                "on",
            )
            if not allow_public and not (settings.auth_enabled or settings.api_auth_enabled):
                return JSONResponse(
                    status_code=403,
                    content={
                        "status": "error",
                        "message": "OpenAI is disabled without auth. Set EQI_AI_ALLOW_PUBLIC=true for local testing.",
                    },
                )
            api_key = os.getenv("OPENAI_API_KEY", "").strip()
            if not api_key:
                _ai_set_state(cache, "error", error="OPENAI_API_KEY is not configured")
                return JSONResponse(
                    status_code=503,
                    content={"status": "error", "message": "OpenAI is not configured (missing OPENAI_API_KEY)."},
                )
            model = os.getenv("EQI_OPENAI_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"
            max_output_tokens = int(os.getenv("EQI_OPENAI_MAX_OUTPUT_TOKENS", "600"))
            temperature = float(os.getenv("EQI_OPENAI_TEMPERATURE", "0.2"))
            timeout_seconds = float(os.getenv("EQI_OPENAI_TIMEOUT_SECONDS", "30"))
            cfg = OpenAIConfig(
                api_key=api_key,
                model=model,
                max_output_tokens=max_output_tokens,
                temperature=temperature,
                timeout_seconds=timeout_seconds,
            )

            system_prompt = (
                "You are EQI, an assistant for day traders who monitor SEC filings for dilution risk. "
                "Use ONLY the provided filing metadata + links + any included text excerpts. "
                "If the question requires details inside the filing text that are not provided, "
                "say what is missing and point the user to the relevant SEC filing link(s). "
                "Be concise and avoid guessing."
            )
            filings_block = "\n".join(bullets) if bullets else "- None in local cache window."
            excerpts_block = "- None available."
            if snippets:
                lines = []
                for s in snippets:
                    lines.append(
                        f"- {s.get('form_type') or 'N/A'} filed {s.get('filed_date') or 'N/A'} "
                        f"({s.get('index_url') or 'no link'})\n"
                        f"  Excerpt: {s.get('snippet') or ''}"
                    )
                excerpts_block = "\n".join(lines)
            user_prompt = "\n".join(
                [
                    f"Ticker: {ticker}",
                    f"Question: {question}",
                    "",
                    "Known dilution-relevant filings in EQI's local cache (last 30d):",
                    filings_block,
                    "",
                    "Best-effort excerpts from cached filing text (may be incomplete):",
                    excerpts_block,
                ]
            )

            try:
                answer = create_response(
                    cfg=cfg,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                )
            except OpenAIError as exc:
                _ai_set_state(cache, "error", error=str(exc))
                return JSONResponse(
                    status_code=502,
                    content={"status": "error", "message": "OpenAI request failed."},
                )

            return JSONResponse(
                status_code=200,
                content={
                    "status": "ok",
                    "provider": "openai",
                    "model": model,
                    "ticker": ticker,
                    "answer": answer,
                    "citations": citations,
                    "events": events[:10],
                    "snippets": snippets,
                },
            )

        return JSONResponse(
            status_code=501,
            content={
                "status": "error",
                "message": f"AI provider '{provider}' is not configured.",
            },
        )

    @app.get("/api/v1/filings/after")
    def get_filings_after_id(
        after_id: int = Query(0, ge=0),
        limit: int = Query(250, ge=1, le=1000),
        forms: list[str] | None = Query(None),
        tickers: list[str] | None = Query(None),
        _api_user: dict[str, object] | None = Depends(require_api_access),
        cache: CacheStore = Depends(get_cache),
    ) -> dict[str, object]:
        norm_forms = [f.strip().upper() for f in forms] if forms else None
        norm_tickers = [t.strip().upper() for t in tickers] if tickers else None
        events = cache.list_filing_events_after_id(
            after_id=after_id,
            limit=limit,
            forms=norm_forms,
            tickers=norm_tickers,
        )
        now_epoch = int(time.time())
        for e in events:
            score_filing_event(e, now_epoch=now_epoch)
        last_id = after_id
        if events:
            last_id = max(last_id, int(events[-1].get("id") or last_id))
        return {
            "after_id": after_id,
            "last_id": last_id,
            "limit": limit,
            "count": len(events),
            "events": events,
        }

    @app.get("/api/v1/hotlist")
    def get_hotlist(
        window: str = Query("24h"),
        limit: int = Query(50, ge=1, le=500),
        min_events: int = Query(1, ge=1, le=1000),
        sort: str = Query("newest", pattern="^(newest|score)$"),
        forms: list[str] | None = Query(None),
        _api_user: dict[str, object] | None = Depends(require_api_access),
        cache: CacheStore = Depends(get_cache),
    ) -> dict[str, object]:
        try:
            window_seconds = parse_window_seconds(window)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid window") from exc
        since_epoch = int(time.time()) - window_seconds
        norm_forms = [f.strip().upper() for f in forms] if forms else None
        items = cache.list_hotlist(
            since_epoch=since_epoch,
            limit=limit,
            min_events=min_events,
            forms=norm_forms,
        )
        now_epoch = int(time.time())
        for item in items:
            so = item.get("shares_outstanding")
            sa = item.get("shares_authorized")
            if isinstance(so, (int, float)) and isinstance(sa, (int, float)):
                item["headroom_shares"] = float(sa) - float(so)
                if so:
                    item["headroom_ratio"] = float(sa) / float(so)
            score_hotlist_item(item, now_epoch=now_epoch)
        if sort == "score":
            items.sort(
                key=lambda i: (
                    float(i.get("score") or 0.0),
                    int(i.get("last_discovered_at") or 0),
                    int(i.get("last_id") or 0),
                    str(i.get("ticker") or ""),
                ),
                reverse=True,
            )
        return {
            "window": window,
            "limit": limit,
            "min_events": min_events,
            "sort": sort,
            "count": len(items),
            "items": items,
        }

    @app.get("/api/v1/filings/stream")
    def stream_filings(
        after_id: int = Query(0, ge=0),
        poll_interval_seconds: float = Query(0.5, ge=0.1, le=5.0),
        heartbeat_seconds: float = Query(15.0, ge=5.0, le=60.0),
        forms: list[str] | None = Query(None),
        tickers: list[str] | None = Query(None),
        _api_user: dict[str, object] | None = Depends(require_api_access),
        cache: CacheStore = Depends(get_cache),
    ) -> StreamingResponse:
        norm_forms = [f.strip().upper() for f in forms] if forms else None
        norm_tickers = [t.strip().upper() for t in tickers] if tickers else None

        def gen():
            last_id = int(after_id)
            last_heartbeat = time.time()
            while True:
                rows = cache.list_filing_events_after_id(
                    after_id=last_id,
                    limit=250,
                    forms=norm_forms,
                    tickers=norm_tickers,
                )
                for row in rows:
                    last_id = max(last_id, int(row.get("id") or 0))
                    score_filing_event(row, now_epoch=int(time.time()))
                    yield "event: filing\n"
                    yield f"data: {json.dumps(row, separators=(',', ':'))}\n\n"

                now = time.time()
                if now - last_heartbeat >= heartbeat_seconds:
                    # Comment line keeps some proxies from timing out idle connections.
                    yield ": heartbeat\n\n"
                    last_heartbeat = now

                time.sleep(poll_interval_seconds)

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.post("/api/v1/filings/poll")
    def poll_filings_once(
        _api_user: dict[str, object] | None = Depends(require_api_access),
        watcher: FilingsWatcher = Depends(get_filings_watcher),
        sec: SecClient = Depends(get_sec_client),
        cache: CacheStore = Depends(get_cache),
    ) -> dict[str, int]:
        inserted = watcher.poll_once(sec=sec, cache=cache)
        return {"inserted": int(inserted)}

    def _ensure_filing_doc_job(*, settings: Settings, cache: CacheStore, event: dict[str, object]) -> None:
        accession = str(event.get("accession") or "").strip()
        cik = str(event.get("cik") or "").strip()
        if not accession or not cik:
            raise HTTPException(status_code=400, detail="Filing event is missing accession/cik")
        paths = filing_doc_paths(settings, accession=accession)
        cache.upsert_filing_document_job(
            accession=accession,
            cik=cik,
            submission_url=submission_txt_url(cik=cik, accession=accession),
            storage_dir=str(paths.storage_dir),
        )

    @app.get("/api/v1/filings/{filing_id}/document")
    def get_filing_document(
        filing_id: int,
        settings: Settings = Depends(get_settings),
        cache: CacheStore = Depends(get_cache),
    ) -> dict[str, object]:
        event = cache.get_filing_event_by_id(filing_id)
        if not event:
            raise HTTPException(status_code=404, detail="Filing not found")
        accession = str(event.get("accession") or "")
        cik = str(event.get("cik") or "")
        doc = cache.get_filing_document(accession)
        if not doc:
            return {
                "status": "missing",
                "filing_id": int(filing_id),
                "accession": accession,
                "submission_url": submission_txt_url(cik=cik, accession=accession),
            }
        out = dict(doc)
        out["filing_id"] = int(filing_id)
        return out

    @app.post("/api/v1/filings/{filing_id}/document/fetch")
    def fetch_filing_document(
        filing_id: int,
        wait_seconds: float = Query(0.0, ge=0.0, le=30.0),
        settings: Settings = Depends(get_settings),
        sec: SecClient = Depends(get_sec_client),
        cache: CacheStore = Depends(get_cache),
    ) -> Response:
        event = cache.get_filing_event_by_id(filing_id)
        if not event:
            raise HTTPException(status_code=404, detail="Filing not found")
        _ensure_filing_doc_job(settings=settings, cache=cache, event=event)
        accession = str(event.get("accession") or "").strip()
        cik = str(event.get("cik") or "").strip()

        doc = cache.get_filing_document(accession)
        if doc and doc.get("status") == "ready":
            return JSONResponse(status_code=200, content={"status": "ready", "document": doc})
        if doc and doc.get("status") == "error":
            return JSONResponse(
                status_code=502,
                content={"status": "error", "document": doc, "message": "Document caching failed."},
            )

        # If the background doc worker is disabled (previews/local), do a one-shot fetch inline.
        if not settings.enable_filing_doc_cache:
            claimed = cache.claim_filing_document_job(
                accession=accession,
                max_attempts=settings.filing_doc_max_attempts,
            )
            if claimed is None:
                doc = cache.get_filing_document(accession)
                return JSONResponse(status_code=202, content={"status": "queued", "document": doc})
            limiter = get_rate_limiter(settings.filing_doc_rate_limit_rps)
            limiter.acquire()
            try:
                fetch_and_cache_filing_document(
                    settings=settings,
                    sec=sec,
                    cache=cache,
                    accession=accession,
                    cik=cik,
                )
            except httpx.HTTPError as exc:
                cache.mark_filing_document_failed(accession, error=str(exc))
                return JSONResponse(
                    status_code=502,
                    content={"status": "error", "message": "SEC fetch failed."},
                )
            doc = cache.get_filing_document(accession)
            return JSONResponse(status_code=200, content={"status": "ready", "document": doc})

        # Otherwise wait briefly for the background worker to finish (optional).
        deadline = time.time() + float(wait_seconds or 0.0)
        while wait_seconds and time.time() < deadline:
            doc = cache.get_filing_document(accession)
            if doc and doc.get("status") == "ready":
                return JSONResponse(status_code=200, content={"status": "ready", "document": doc})
            if doc and doc.get("status") == "error":
                return JSONResponse(
                    status_code=502,
                    content={"status": "error", "document": doc, "message": "Document caching failed."},
                )
            time.sleep(0.25)

        doc = cache.get_filing_document(accession)
        return JSONResponse(status_code=202, content={"status": "queued", "document": doc})

    @app.get("/api/v1/filings/{filing_id}/text")
    def get_filing_text(
        filing_id: int,
        max_chars: int = Query(20000, ge=1000, le=500000),
        settings: Settings = Depends(get_settings),
        cache: CacheStore = Depends(get_cache),
    ) -> Response:
        event = cache.get_filing_event_by_id(filing_id)
        if not event:
            raise HTTPException(status_code=404, detail="Filing not found")
        accession = str(event.get("accession") or "")
        doc = cache.get_filing_document(accession)
        if not doc:
            return JSONResponse(status_code=404, content={"status": "missing", "message": "Document not cached."})
        if doc.get("status") != "ready":
            return JSONResponse(status_code=202, content={"status": doc.get("status"), "document": doc})
        text_path = (doc.get("text_path") or "").strip()
        if not text_path:
            return JSONResponse(status_code=404, content={"status": "missing", "message": "No extracted text."})
        p = Path(text_path)
        if not p.is_file():
            return JSONResponse(status_code=404, content={"status": "missing", "message": "Text file missing."})
        text = p.read_text(encoding="utf-8", errors="replace")
        truncated = len(text) > int(max_chars)
        if truncated:
            text = text[: int(max_chars)]
        return JSONResponse(
            status_code=200,
            content={
                "status": "ok",
                "filing_id": int(filing_id),
                "accession": accession,
                "truncated": bool(truncated),
                "text": text,
            },
        )

    @app.get("/api/v1/filings/{filing_id}/raw")
    def download_filing_raw(
        filing_id: int,
        cache: CacheStore = Depends(get_cache),
    ) -> Response:
        event = cache.get_filing_event_by_id(filing_id)
        if not event:
            raise HTTPException(status_code=404, detail="Filing not found")
        accession = str(event.get("accession") or "")
        doc = cache.get_filing_document(accession)
        if not doc or doc.get("status") != "ready":
            return JSONResponse(status_code=404, content={"status": "missing", "message": "Document not cached."})
        raw_path = (doc.get("raw_path") or "").strip()
        if not raw_path:
            return JSONResponse(status_code=404, content={"status": "missing", "message": "Raw file missing."})
        p = Path(raw_path)
        if not p.is_file():
            return JSONResponse(status_code=404, content={"status": "missing", "message": "Raw file missing."})
        return StreamingResponse(
            p.open("rb"),
            media_type="text/plain",
            headers={"Content-Disposition": f"attachment; filename={accession}.txt"},
        )

    @app.on_event("startup")
    def start_filings_watcher() -> None:
        settings = load_settings()
        if not settings.enable_filing_watcher:
            LOGGER.info("Filings watcher disabled (EQI_ENABLE_FILING_WATCHER=false)")
            return
        limiter = get_rate_limiter(settings.sec_rate_limit_rps)
        watcher = FilingsWatcher(settings=settings, rate_limiter=limiter)
        LOGGER.info(
            "Starting filings watcher (poll_interval_seconds=%s atom_count=%s sec_rps=%s)",
            settings.edgar_poll_interval_seconds,
            settings.edgar_atom_count,
            settings.sec_rate_limit_rps,
        )
        thread = threading.Thread(
            target=watcher.run,
            args=(watcher_stop,),
            name="eqi-filings-watcher",
            daemon=True,
        )
        thread.start()
        app.state.filings_watcher_thread = thread

    @app.on_event("startup")
    def start_filing_doc_worker() -> None:
        settings = load_settings()
        if not settings.enable_filing_doc_cache:
            LOGGER.info("Filing doc cache disabled (EQI_ENABLE_FILING_DOC_CACHE=false)")
            return
        global_limiter = get_rate_limiter(settings.sec_rate_limit_rps)
        doc_limiter = get_rate_limiter(settings.filing_doc_rate_limit_rps)
        worker = FilingDocumentWorker(
            settings=settings,
            global_rate_limiter=global_limiter,
            doc_rate_limiter=doc_limiter,
        )
        LOGGER.info(
            "Starting filing doc cache worker (dir=%s doc_rps=%s interval=%ss)",
            settings.filing_doc_cache_dir,
            settings.filing_doc_rate_limit_rps,
            settings.filing_doc_worker_interval_seconds,
        )
        thread = threading.Thread(
            target=worker.run,
            args=(docs_stop,),
            name="eqi-filing-doc-worker",
            daemon=True,
        )
        thread.start()
        app.state.filing_doc_worker_thread = thread

    @app.on_event("startup")
    def start_status_summary_refresher() -> None:
        settings = load_settings()
        thread = threading.Thread(
            target=_run_status_summary_refresher,
            args=(settings, status_stop),
            name="eqi-status-summary-refresher",
            daemon=True,
        )
        thread.start()
        app.state.status_summary_refresher_thread = thread

    @app.on_event("startup")
    def start_trading_suspensions_watcher() -> None:
        settings = load_settings()
        if not settings.enable_trading_suspensions_watcher:
            LOGGER.info("Trading suspensions watcher disabled (EQI_ENABLE_TRADING_SUSPENSIONS_WATCHER=false)")
            return
        watcher = TradingSuspensionWatcher(
            rss_url=settings.trading_suspensions_rss_url,
            poll_interval_seconds=settings.trading_suspensions_poll_interval_seconds,
            suspension_window_days=settings.trading_suspensions_window_days,
        )
        LOGGER.info(
            "Starting trading suspensions watcher (poll_interval_seconds=%s sec_rps=%s)",
            settings.trading_suspensions_poll_interval_seconds,
            settings.sec_rate_limit_rps,
        )
        thread = threading.Thread(
            target=watcher.run,
            args=(suspensions_stop,),
            kwargs={"settings": settings},
            name="eqi-trading-suspensions-watcher",
            daemon=True,
        )
        thread.start()
        app.state.trading_suspensions_watcher_thread = thread

    @app.on_event("shutdown")
    def stop_filings_watcher() -> None:
        watcher_stop.set()
        thread = getattr(app.state, "filings_watcher_thread", None)
        if thread is not None:
            thread.join(timeout=5)

    @app.on_event("shutdown")
    def stop_filing_doc_worker() -> None:
        docs_stop.set()
        thread = getattr(app.state, "filing_doc_worker_thread", None)
        if thread is not None:
            thread.join(timeout=5)

    @app.on_event("shutdown")
    def stop_status_summary_refresher() -> None:
        status_stop.set()
        thread = getattr(app.state, "status_summary_refresher_thread", None)
        if thread is not None:
            thread.join(timeout=5)

    @app.on_event("shutdown")
    def stop_trading_suspensions_watcher() -> None:
        suspensions_stop.set()
        thread = getattr(app.state, "trading_suspensions_watcher_thread", None)
        if thread is not None:
            thread.join(timeout=5)

    return app


app = create_app()
