# EQI Documentation

## Overview
EQI (Equity Capital Indexer) is a clean-room service that fetches US equity capital structure data on demand from SEC EDGAR. It exposes a public API plus a minimal UI for ticker lookups.

## Data sources
EQI uses the SEC EDGAR public data APIs:
- `https://www.sec.gov/files/company_tickers.json` (ticker → CIK mapping)
- `https://data.sec.gov/submissions/CIK##########.json` (company metadata)
- `https://data.sec.gov/api/xbrl/companyfacts/CIK##########.json` (XBRL facts)
- `https://www.sec.gov/enforcement-litigation/trading-suspensions/rss` (SEC trading suspension orders)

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
- `EQI_ENABLE_TRADING_SUSPENSIONS_WATCHER` (default: `false`; staging enables this)
- `EQI_TRADING_SUSPENSIONS_POLL_INTERVAL_SECONDS` (default: `300`)
- `EQI_TRADING_SUSPENSIONS_WINDOW_DAYS` (default: `14`; H10 suspension expiry window exposed to consumers)
- `EQI_TRADING_SUSPENSIONS_RSS_URL` (default: SEC trading suspensions RSS URL)
- `EQI_BACKFILL_ON_START` (default: `false`; staging enables this)
- `EQI_BACKFILL_DAYS` (default: `7`)
- `EQI_BACKFILL_MAX_EVENTS` (default: `2000`)
- `EQI_BACKFILL_START_DATE` (default: `2021-01-01`; lower bound for historical repair)
- `EQI_BACKFILL_END_DATE` (default: unset; upper bound for historical repair, defaults to current date when unset)
- `EQI_BACKFILL_MAX_MONTHS_PER_RUN` (default: `1`; bounded historical repair batch size)
- `EQI_BACKFILL_REPAIR_LEASE_TTL_SECONDS` (default: `21600`; stale historical repair lease takeover window)
- `EQI_BACKFILL_REQUEST_TIMEOUT_SECONDS` (default: `3600`; API request timeout used by the repair Job client)
- `EQI_BACKFILL_POLL_INTERVAL_SECONDS` (default: `60`; status polling cadence after a long repair request times out)
- `EQI_BACKFILL_POLL_TIMEOUT_SECONDS` (default: `86400`; maximum status-observation window for the repair Job client)
- `EQI_RECONCILIATION_DAILY_LAG_DAYS` (default: `1`; daily T+1 reconciliation target lag)
- `EQI_RECONCILIATION_ROLLING_DAYS` (default: `30`; rolling repair reconciliation window)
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
- `EQI_ENABLE_EXTRACTION` (default: `false`; the doc worker only extracts when this is true, and the LLM extractor requires it)
- `EQI_EXTRACTION_LLM_ENABLED` (default: `false`; see [LLM extraction](llm-extraction.md))
- `EQI_EXTRACTION_LLM_API_KEY` (**required** when the LLM extractor is enabled; keep secret)
- `EQI_EXTRACTION_LLM_BASE_URL` (default: `https://api.deepinfra.com/v1/openai`)
- `EQI_EXTRACTION_LLM_MODEL` (default: `meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo`)
- `EQI_EXTRACTION_LLM_VERIFY_MODEL` (default: `deepseek-ai/DeepSeek-V3.2`; empty disables Tier 2)
- `EQI_EXTRACTION_LLM_TIMEOUT_SECONDS` (default: `30`)
- `EQI_EXTRACTION_LLM_MAX_ATTEMPTS` (default: `3`)
- `EQI_EXTRACTION_LLM_MAX_INPUT_CHARS` (default: `12000`)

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
- `GET /api/v1/hq-countries?query=Ch&limit=20`
- `GET /api/v1/filings/recent?window=15m&limit=100&sort=newest|score`
- `GET /api/v1/filings/after?after_id=0&limit=250`
- `GET /api/v1/filings/stream` (SSE)
- `POST /api/v1/filings/poll` (one-shot poll; useful for PR previews)
- `GET /api/v1/trading-suspensions?window=14d&current=false&symbols=ALPH&limit=100`
- `POST /api/v1/trading-suspensions/poll` (one-shot SEC suspension poll; useful for previews/manual testing)
- `POST /api/v1/admin/backfill` (bounded historical repair/backfill; accepts `start_date`, `end_date`, `resume`, and `max_months`)
- `POST /api/v1/admin/reconcile` (scheduled daily T+1 + rolling repair reconciliation)
- `GET /api/v1/hotlist?window=24h&limit=50&sort=newest|score`
- `GET /health`

Notes:
- `forms=` filters are treated as prefix matches by default (e.g., `S-1` matches `S-1/A`).
- HQ country typeahead is backed by EQI's internal country memory and overlays observed cached company-snapshot counts when present. It does not require `company:*` cache entries to be populated. SEC headquarters state values such as `CA`, `TX`, or `California` are counted as `United States` for this reference endpoint.
- SEC trading suspensions are normalized as `reason_code=H10`. The watcher enriches RSS rows with linked SEC order PDF text when available and maps only explicit ticker evidence, including parenthesized symbols, `Trading Symbol:` labels, and exchange-symbol prose such as "under the symbol". Rows without deterministic ticker evidence are retained for audit with `symbol=null` and `mapping_confidence=unmapped`; rows with multiple conflicting explicit symbols are retained with `mapping_confidence=ambiguous_symbol`. Engine consumers should only enforce rows with a symbol and `mapping_confidence=explicit_symbol`.

## EQI reconciliation and repair semantics
EQI is the source of truth for EQI dilution-intelligence inputs. It retains live watcher events in the local append-only/PIT SQLite store and uses scheduled SEC daily-index reconciliation to prove and repair completeness. EQI does **not** harvest or replicate this data into `quantifai-engine` or any other foundational-data database.

Canonical in-scope SEC forms/data products for EQI dilution intelligence are:
- registration/offering forms: `S-1`, `S-1/A`, `S-3`, `S-3/A`, `S-3ASR`, `F-1`, `F-1/A`, `F-3`, `F-3/A`
- prospectus supplements: `424B*`
- live watcher context forms exposed in the feed/status path: `8-K`, `10-Q`, `10-K`, `S-8`, and proxy forms (`DEF 14A`, `DEFA14A`, `PRE 14A`, `PREM14A`) when they are dilution-relevant

Operational loop for automated consumers:
1. The live watcher continuously retains in-scope EDGAR current-feed events with accession/provenance uniqueness.
2. The scheduled reconciliation job runs daily after SEC index publication and calls `POST /api/v1/admin/reconcile` in `daily_and_rolling` mode.
3. The `daily_t_plus_one` pass checks the prior business day from SEC `master.idx`; the `rolling_repair` pass rechecks the recent configured window to catch outages, delayed filings, mapping changes, and document/extraction failures.
4. Missing in-scope accessions are repaired through the same idempotent backfill/document/extraction path used by historical backfill.
5. PIT manifests and quality gates are regenerated/validated after each reconciliation; `/api/v1/status` exposes watcher freshness, reconciliation coverage, missing documents, extraction failures, manifest status, and last successful repair.

Historical repair for the 2021-present corpus is intentionally bounded. The `eqi.backfill_job` entrypoint calls `POST /api/v1/admin/backfill` with `resume=true` and `max_months=1` by default, so operators can run repeated Berlin Jobs without a single unbounded API process. Each run acquires a DB-backed repair lease, returns `409` if another repair is already active, refreshes `/api/v1/status.historical_repair.heartbeat_at` while running, allows stale lease takeover after `EQI_BACKFILL_REPAIR_LEASE_TTL_SECONDS`, advances the durable monthly checkpoint under `/api/v1/status.historical_repair.checkpoint`, reuses the canonical `S-1`/`S-3`/`F-1`/`F-3`/`424B*` form scope, and repairs existing accessions through versioned event updates rather than in-place PIT mutation. If the synchronous API request runs longer than `EQI_BACKFILL_REQUEST_TIMEOUT_SECONDS`, the Job client observes `/api/v1/status.historical_repair` until the durable server-side run finishes and exits based on `last_error`/`last_result`, avoiding false Kubernetes Job failures while a bounded repair is still healthy. Filing-document retries remain in the `filing_documents` queue with explicit `pending`/`fetching`/`error`/`ready` states, and unavailable share or extracted facts remain visible through the status coverage and risk readiness gates instead of being zero-filled.

Backtesting/live consumers should fail closed for EQI-dependent checks when `/api/v1/status` reports stale watcher timestamps, reconciliation `stop_the_line=true`, missing documents/extraction failures that exceed the consumer's tolerance, or PIT/risk gates with `STOP`/`REJECTED`. Consumers that need reproducibility should pin the PIT manifest/version evidence rather than treating the latest repaired dataset as a silent replacement for prior research runs.

## Reference docs
- [Complete design](design.md)
- [LLM extraction (two-tier) and scoring recompute design](llm-extraction.md)
- [Issue 73 engine latency profile and observability plan](issue-73-engine-latency-plan.md)
- [SEC EDGAR API specs + 10 rps retrieval strategy](edgar-api-specs.md)
- [Share-structure coverage measurement](share-structure-coverage.md)
- [Vendor notes: SEC filings alert APIs](vendors/filings-alert-providers.md)
- Launch planning:
  - [Competitor feature matrix (DilutionTracker + AskEdgar)](launch/competitor-feature-matrix.md)
  - [Auth + billing plan](launch/auth-billing.md)
  - [Cloud architecture (Kubernetes + ArgoCD)](launch/cloud-architecture.md)

## Kubernetes (staging)
The repo includes `k8s/overlays/staging` for ArgoCD deployment. The staging ingress host is:
- `eqi.quantifai.aimtheory.com`

NodePort fallback (if ingress/DNS is unavailable):
- `http://192.168.0.10:30090`

## Kubernetes (PR preview)
The repo includes `k8s/overlays/preview` intended for per-PR preview environments. It is designed to be deployed
with a unique namespace suffix and ingress host:
- `dev-preview.eqi.aimtheory.com`

## Tests
```bash
pytest
```
