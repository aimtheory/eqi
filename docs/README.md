# EQI Documentation

## Overview
EQI (Equity Capital Indexer) is a clean-room service that fetches US equity capital structure data on demand from SEC EDGAR. It exposes a public API plus a minimal UI for ticker lookups.

## Data sources
EQI uses the SEC EDGAR public data APIs:
- `https://www.sec.gov/files/company_tickers.json` (ticker → CIK mapping)
- `https://data.sec.gov/submissions/CIK##########.json` (company metadata)
- `https://data.sec.gov/api/xbrl/companyfacts/CIK##########.json` (XBRL facts)

Shares are derived from the latest available XBRL facts across tags:
- Outstanding: `dei:EntityCommonStockSharesOutstanding`, `us-gaap:CommonStockSharesOutstanding`
- Authorized: `us-gaap:CommonStockSharesAuthorized`, `us-gaap:CommonStockSharesAuthorizedUnlimited`

## Configuration
All configuration is via environment variables:
- `EQI_SEC_USER_AGENT` (default: `EQI/0.1 (contact: customer.service@aimtheory.com)`)
- `EQI_CACHE_TTL_SECONDS` (default: `21600`)
- `EQI_TICKERS_CACHE_TTL_SECONDS` (default: `86400`)
- `EQI_CACHE_DB_PATH` (default: `.eqi-data/eqi.sqlite`)
- `EQI_SEC_TIMEOUT_SECONDS` (default: `20`)
- `EQI_SEC_RATE_LIMIT_RPS` (default: `10`)
- `EQI_ENABLE_FILING_WATCHER` (default: `false`; staging enables this)
- `EQI_EDGAR_POLL_INTERVAL_SECONDS` (default: `1`)
- `EQI_EDGAR_ATOM_COUNT` (default: `100`)
- `EQI_BACKFILL_ON_START` (default: `false`; staging enables this)
- `EQI_BACKFILL_DAYS` (default: `7`)
- `EQI_BACKFILL_MAX_EVENTS` (default: `2000`)
- `EQI_ENABLE_SHARES_ENRICHMENT` (default: `false`; staging enables this)
- `EQI_SHARES_ENRICH_BATCH_CIKS` (default: `5`)
- `EQI_SHARES_ENRICH_INTERVAL_SECONDS` (default: `60`)
- `EQI_AUTH_ENABLED` (default: `false`)
- `EQI_AUTH_ALLOW_SIGNUP` (default: `false`)
- `EQI_AUTH_SECRET` (**required** when auth or API auth is enabled; keep secret)
- `EQI_AUTH_COOKIE_NAME` (default: `eqi_session`)
- `EQI_AUTH_SESSION_TTL_SECONDS` (default: `604800`)
- `EQI_AUTH_DEFAULT_UI_ACCESS` (default: `true`)
- `EQI_AUTH_DEFAULT_API_ACCESS` (default: `false`)
- `EQI_API_AUTH_ENABLED` (default: `false`)
- `EQI_API_KEY_HEADER` (default: `X-EQI-API-Key`)

## Running locally
```bash
python -m venv .venv
source .venv/bin/activate
pip install -e .[dev]

export EQI_SEC_USER_AGENT="EQI/0.1 (contact: customer.service@aimtheory.com)"
uvicorn eqi.main:app --reload
```

## API
- OpenAPI: `GET /openapi.json` (machine-readable), `GET /docs` (Swagger UI)
- `GET /api/v1/companies/{ticker}`
- `GET /api/v1/companies?query=...&limit=20&offset=0`
- `GET /api/v1/filings/recent?window=15m&limit=100&sort=newest|score`
- `GET /api/v1/filings/after?after_id=0&limit=250`
- `GET /api/v1/filings/stream` (SSE)
- `POST /api/v1/filings/poll` (one-shot poll; useful for PR previews)
- `GET /api/v1/hotlist?window=24h&limit=50&sort=newest|score`
- `GET /health`

Notes:
- `forms=` filters are treated as prefix matches by default (e.g., `S-1` matches `S-1/A`).

## Reference docs
- [Complete design](design.md)
- [SEC EDGAR API specs + 10 rps retrieval strategy](edgar-api-specs.md)
- [Vendor notes: SEC filings alert APIs](vendors/filings-alert-providers.md)
- Launch planning:
  - [Competitor feature matrix (DilutionTracker + AskEdgar)](launch/competitor-feature-matrix.md)
  - [Auth + billing plan](launch/auth-billing.md)
  - [Cloud architecture (Kubernetes + ArgoCD)](launch/cloud-architecture.md)

## Kubernetes (staging)
The repo includes `k8s/overlays/staging` for ArgoCD deployment. The ingress hosts are:
- `eqi.aimtheory.com` (primary)
- `staging.eqi.aimtheory.com` (staging alias)

NodePort fallback (if ingress/DNS is unavailable):
- `http://192.168.0.10:30090`

## Kubernetes (PR preview)
The repo includes `k8s/overlays/preview` intended for per-PR preview environments. It is designed to be deployed
with a unique namespace suffix and ingress host:
- `dev-pr<PR#>-<branch_slug>.eqi.aimtheory.com`

## Tests
```bash
pytest
```
