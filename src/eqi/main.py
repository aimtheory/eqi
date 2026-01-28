from __future__ import annotations

import os
from pathlib import Path
import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from eqi.cache import CacheStore
from eqi.config import Settings, load_settings
from eqi.sec_client import SecClient
from eqi.service import CompanyService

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
    return SecClient(settings=settings, cache=cache)


def get_company_service(sec_client: SecClient = Depends(get_sec_client)) -> CompanyService:
    return CompanyService(sec_client)


def create_app() -> FastAPI:
    app = FastAPI(title="EQI", version="0.1.0")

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

    return app


app = create_app()
