from __future__ import annotations

from functools import lru_cache
import json
import os
from pathlib import Path
import threading
import time
import httpx
from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.responses import JSONResponse
from fastapi.responses import StreamingResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from eqi.cache import CacheStore
from eqi.ai_openai import OpenAIConfig, OpenAIError, create_response
from eqi.config import Settings, load_settings
from eqi.filings_watcher import FilingsWatcher
from eqi.rate_limiter import TokenBucketRateLimiter
from eqi.scoring import score_filing_event, score_hotlist_item
from eqi.sec_client import SecClient
from eqi.service import CompanyService

import logging

LOGGER = logging.getLogger(__name__)

class AIAskRequest(BaseModel):
    ticker: str = Field(..., min_length=1, description="Ticker symbol (e.g., AAPL)")
    question: str = Field(..., min_length=1, max_length=4000, description="User question about filings")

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


TEMPLATES = Jinja2Templates(directory=resolve_template_dir())


def get_settings() -> Settings:
    return load_settings()

@lru_cache
def get_rate_limiter(rps: float) -> TokenBucketRateLimiter:
    return TokenBucketRateLimiter(rate_per_sec=rps, capacity=rps)


def get_cache(settings: Settings = Depends(get_settings)) -> CacheStore:
    cache = CacheStore(settings.cache_db_path)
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


def create_app() -> FastAPI:
    app = FastAPI(title="EQI", version="0.1.0")
    watcher_stop = threading.Event()

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> HTMLResponse:
        return TEMPLATES.TemplateResponse("index.html", {"request": request})

    @app.get("/api/v1/companies/{ticker}")
    def get_company(
        ticker: str, service: CompanyService = Depends(get_company_service)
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
        service: CompanyService = Depends(get_company_service),
    ) -> dict[str, object]:
        try:
            results = service.search(query=query, limit=limit, offset=offset)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail="SEC data fetch failed") from exc
        return {"query": query, "limit": limit, "offset": offset, "results": results}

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
        cache: CacheStore = Depends(get_cache),
    ) -> dict[str, object]:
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

    @app.get("/api/v1/status")
    def get_status(
        settings: Settings = Depends(get_settings),
        cache: CacheStore = Depends(get_cache),
    ) -> dict[str, object]:
        # app_state is a durable, local cache-only status record (no SEC calls).
        total_events = cache.count_filing_events()
        backfill_in_progress = cache.get_state("backfill.in_progress")
        backfill_started_at = cache.get_state("backfill.started_at")
        backfill_finished_at = cache.get_state("backfill.finished_at")
        backfill_scanned_days = cache.get_state("backfill.scanned_days")
        backfill_seen = cache.get_state("backfill.seen")
        backfill_relevant = cache.get_state("backfill.relevant")
        backfill_inserted = cache.get_state("backfill.inserted")
        backfill_latest_filed_date = cache.get_state("backfill.latest_filed_date")
        last_poll_at = cache.get_state("watcher.last_poll_at")
        last_poll_seen = cache.get_state("watcher.last_poll_seen")
        last_poll_relevant = cache.get_state("watcher.last_poll_relevant")
        last_poll_inserted = cache.get_state("watcher.last_poll_inserted")
        last_inserted_at = cache.get_state("watcher.last_inserted_at")
        last_poll_latest_updated_at = cache.get_state("watcher.last_poll_latest_updated_at")

        hint = None
        if total_events == 0:
            hint = (
                "This environment currently has an empty local event store. "
                "It will populate when a dilution-relevant filing appears in EDGAR's current feed "
                "or after the daily-index backfill completes."
            )

        return {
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
            "store": {"total_events": int(total_events)},
            "hint": hint,
        }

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
            cache2 = CacheStore(settings.cache_db_path)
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
        if state["state"] != "ready":
            if auto_start and state["state"] == "stopped":
                _ai_set_state(cache, "starting")
                _ai_start(settings, cache, provider)
                state = _ai_get_state(cache)
                # If OpenAI is misconfigured, surface it immediately instead of returning 202 forever.
                if provider == "openai" and state["state"] == "error":
                    return JSONResponse(
                        status_code=503,
                        content={
                            "status": "error",
                            "message": state.get("last_error") or "OpenAI is not configured",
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
                },
            )

        if provider == "openai":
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
                "Use ONLY the provided filing metadata + links. "
                "If the question requires details inside the filing text that are not provided, "
                "say what is missing and point the user to the relevant SEC filing link(s). "
                "Be concise and avoid guessing."
            )
            filings_block = "\n".join(bullets) if bullets else "- None in local cache window."
            user_prompt = "\n".join(
                [
                    f"Ticker: {ticker}",
                    f"Question: {question}",
                    "",
                    "Known dilution-relevant filings in EQI's local cache (last 30d):",
                    filings_block,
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
        watcher: FilingsWatcher = Depends(get_filings_watcher),
        sec: SecClient = Depends(get_sec_client),
        cache: CacheStore = Depends(get_cache),
    ) -> dict[str, int]:
        inserted = watcher.poll_once(sec=sec, cache=cache)
        return {"inserted": int(inserted)}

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

    @app.on_event("shutdown")
    def stop_filings_watcher() -> None:
        watcher_stop.set()
        thread = getattr(app.state, "filings_watcher_thread", None)
        if thread is not None:
            thread.join(timeout=5)

    return app


app = create_app()
