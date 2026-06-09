# EQI Design (Complete)

EQI (Equity Capital Indexer) is a clean-room, deterministic service that:
- fetches issuer capital structure data on-demand from SEC EDGAR, and
- ingests dilution-relevant filing events with low latency,
- exposing both via a public API (no auth) plus a minimal human UI.

The UI is a convenience layer; the API is the primary interface for downstream trading systems.

## Goals

- Provide a reliable, low-latency "filing just dropped" signal from SEC EDGAR, relative to what is publicly available.
- For each issuer (ticker): return the most recent known:
  - company name
  - ticker
  - HQ country/location (as available from SEC submissions)
  - shares outstanding
  - shares authorized
- Provide a public API that is usable by automated agents (polling + streaming).
- Respect SEC fair-access constraints: 10 requests/sec per IP and required `User-Agent` contact info.
- Deterministic by default; any AI/LLM features are optional and off the critical path.

## Non-goals

- Not an execution system; EQI must never be in the deterministic order routing/execution path.
- Not a full dilution model (ATM capacity, warrants, convertibles, shelf sizes, etc.) yet.
- Not a full market scanner at sub-second horizons; we are constrained by SEC delivery primitives.
- Authentication/entitlements scaffold exists but is disabled by default (planned for launch pricing).

## Architecture overview

Components:
- FastAPI app (`src/eqi/main.py`)
- SEC client (`src/eqi/sec_client.py`) with an in-process token bucket rate limiter
- SQLite cache/event store (`src/eqi/cache.py`)
- Optional background filings watcher (`src/eqi/filings_watcher.py`)
- Optional daily-index backfill (EDGAR `master.idx`) to seed new environments
- Minimal HTML UI (`src/eqi/templates/index.html`) that calls the public API endpoints

Data flow:
1) Company snapshot (on-demand): ticker -> CIK -> submissions + companyfacts -> derived snapshot -> cached.
2) Filing events (near-real-time): poll SEC latest filings Atom feed -> filter for dilution-relevant forms -> persist events -> optional best-effort enrichment with share facts.
3) Backfill (when enabled): if the local event store is empty, fetch EDGAR daily index files for the last N days, filter for dilution-relevant forms, and seed the event store.
4) Filing document cache (optional): given a filing accession (or when new events arrive), download the SEC "complete submission text file" and store it locally so downstream users/AI do not multiply SEC requests.
5) SEC trading suspensions (optional): poll the SEC trading-suspensions RSS feed, normalize orders as H10 suspension events, and expose a current/audit API for Halt Tracker consumers.

## Data sources (SEC EDGAR)

EQI uses only public SEC endpoints (clean-room):
- Ticker/CIK mapping:
  - `https://www.sec.gov/files/company_tickers.json`
- Issuer submissions (issuer metadata + recent filings list):
  - `https://data.sec.gov/submissions/CIK##########.json`
- Issuer company facts (XBRL facts used to derive shares):
  - `https://data.sec.gov/api/xbrl/companyfacts/CIK##########.json`
- Latest filings discovery (Atom feed):
  - `https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&output=atom&count={count}`
- Trading suspensions discovery:
  - `https://www.sec.gov/enforcement-litigation/trading-suspensions/rss`

Required request header:
- `User-Agent` must include contact information.
  - Default: `EQI/0.1 (contact: customer.service@aimtheory.com)`

## How company snapshot fields are determined

Entry point:
- `GET /api/v1/companies/{ticker}`

Steps:
1) Map ticker -> CIK using `company_tickers.json`.
2) Fetch issuer `submissions` JSON for issuer metadata.
3) Fetch issuer `companyfacts` JSON for XBRL facts.
4) Determine:
   - `name`: from submissions name, falling back to tickers mapping.
   - `hq_country`: from `submissions.addresses.{business|mailing}.stateOrCountryDescription` or `stateOrCountry`.
5) Determine shares:
   - Outstanding tags (in priority order):
     - `dei:EntityCommonStockSharesOutstanding`
     - `us-gaap:CommonStockSharesOutstanding`
   - Authorized tags (in priority order):
     - `us-gaap:CommonStockSharesAuthorized`
     - `us-gaap:CommonStockSharesAuthorizedUnlimited`
6) Select the "latest" fact by comparing the `end` date (preferred) and `filed` date as a tiebreaker.
7) `as_of_date` is the selected fact's `end` (or `filed` if missing).

Outputs:
- `shares_outstanding`, `shares_authorized`, `as_of_date`
- `tag_used_outstanding`, `tag_used_authorized` for traceability
- `filed_at_outstanding`, `filed_at_authorized` from the chosen fact entries

Caching:
- The computed snapshot is cached in SQLite for `EQI_CACHE_TTL_SECONDS`.
- The ticker/CIK mapping is cached for `EQI_TICKERS_CACHE_TTL_SECONDS`.

## How filing events are determined

Entry points:
- Background (staging): watcher runs continuously when `EQI_ENABLE_FILING_WATCHER=true`.
- On-demand (previews/manual): `POST /api/v1/filings/poll`.
- Backfill (staging/default): runs when `EQI_BACKFILL_ON_START=true` and the event store is empty.

Discovery source:
- SEC latest filings Atom feed (`getcurrent&output=atom`).

Parsing:
- `src/eqi/edgar_feed.py` parses Atom entries and extracts:
  - accession number
  - CIK
  - company name + title
  - form type
  - filed/updated timestamps
  - index URL

Dilution-relevant filter (deterministic):
- Include form families:
  - `S-1*`, `S-3*`, `424B*`, `8-K*`, `10-Q*`, `10-K*`, `S-8*`
  - Proxy-related: `DEF 14A`, `DEFA14A`, `PRE 14A`, `PREM14A` (spaces ignored)
- Exclude other forms by default (e.g., Forms 3/4 are high-volume and not directly dilution-focused).

Event persistence:
- Each event is inserted once keyed by `accession`.
- `discovered_at` is the local epoch timestamp of insertion time.

## Status / explainability (for humans)

`GET /api/v1/status` returns cache-only state (no SEC calls) so humans can understand:
- whether the watcher is enabled,
- when the last poll ran and how many filings were seen/relevant/inserted,
- whether backfill ran (and how many it inserted),
- how many events exist in the local store.

Best-effort enrichment (deterministic):
- If the CIK maps to a ticker, EQI fetches `companyfacts` and writes:
  - `shares_outstanding`, `shares_authorized`, `as_of_date`, and tags used
  onto the filing event record.
- Enrichment failures do not block event insertion.
- When enabled (`EQI_ENABLE_SHARES_ENRICHMENT=true`), EQI also runs a bounded, rate-limited
  background enrich pass to fill missing share facts on **existing** filing events (primarily
  backfilled history), deduping SEC `companyfacts` calls by CIK.

Why events may appear "empty":
- In PR previews the DB starts empty and the background watcher is disabled.
- Even after polling, the SEC feed may be dominated by non-included form types (e.g., 3/4), yielding 0 inserts.

## Storage model (SQLite)

EQI uses a local SQLite DB (default `.eqi-data/eqi.sqlite`) with WAL mode enabled.

Tables:

1) `cache_entries`
- `cache_key` (PK)
- `payload_json`
- `fetched_at` (epoch)
- `expires_at` (epoch)

2) `filing_events`
- `id` (PK autoincrement)
- `accession` (unique)
- `cik`
- `ticker` (nullable)
- `form_type`
- `filed_date` (string)
- `updated_at` (string)
- `index_url` (string)
- `company_name` (string)
- `title` (string)
- `discovered_at` (epoch)
- `shares_outstanding` (REAL nullable)
- `shares_authorized` (REAL nullable)
- `as_of_date` (string nullable)
- `tag_used_outstanding` (string nullable)
- `tag_used_authorized` (string nullable)

3) `filing_documents`
- Tracks the cache status + local storage paths for SEC filing documents (by accession).
- The raw "complete submission text file" and extracted plaintext are stored under:
  - `.eqi-data/filings/<accession_no_dashes>/submission.txt`
  - `.eqi-data/filings/<accession_no_dashes>/primary.txt` (best-effort extraction)
- Key fields:
  - `accession` (PK)
  - `cik`
  - `status` (`pending` | `fetching` | `ready` | `error`)
  - `submission_url` (SEC URL for `<accession>.txt`)
  - `raw_path`, `text_path`
  - `primary_doc_type`, `primary_doc_filename` (best-effort)
  - `size_bytes`, `sha256`
  - `attempts`, `next_retry_at`, `last_error`

Indexes:
- `idx_filing_events_discovered_at`
- `idx_filing_events_ticker`
 - `idx_filing_documents_status`
 - `idx_filing_documents_next_retry_at`

4) `sec_trading_suspensions`
- Append-only SEC trading suspension events for Halt Tracker H10 coverage.
- Key fields:
  - `event_key` (unique idempotency key)
  - `source`, `source_id`, `release_no`, `order_url`, `source_url`
  - `symbol` (nullable), `cik` (nullable), `company_name`
  - `effective_at`, `observed_at`, `expires_at`
  - `reason_code` (`H10`), `reason_text`, `mapping_confidence`
- Rows without a ticker are retained for audit and not used by engine enforcement until mapped.

## Public API (no auth)

Company snapshot:
- `GET /api/v1/companies/{ticker}`
- `GET /api/v1/companies?query=...&limit=...&offset=...`

Filing events:
- `GET /api/v1/filings/recent?window=15m&limit=...&forms=...&tickers=...`
  - `forms` are treated as prefix matches by default (e.g., `S-1` matches `S-1/A`).
- `GET /api/v1/filings/after?after_id=...&limit=...&forms=...&tickers=...`
  - Cursor-based polling alternative to streaming.
- `GET /api/v1/filings/stream?after_id=...&forms=...&tickers=...`
  - Server-Sent Events (SSE); emits `event: filing`.
- `POST /api/v1/filings/poll` (one-shot ingest, useful for previews/manual testing)

Filing documents (text cache):
- `GET /api/v1/filings/{id}/document` (cache status + metadata)
- `POST /api/v1/filings/{id}/document/fetch?wait_seconds=...`
  - In staging/production, this queues work for the background doc-cache worker.
  - In previews/local (when the worker is disabled), this performs a one-shot fetch inline.
- `GET /api/v1/filings/{id}/text?max_chars=...` (extracted plaintext, truncated by default)
- `GET /api/v1/filings/{id}/raw` (download `submission.txt` as `text/plain`)

Hotlist:
- `GET /api/v1/hotlist?window=24h&limit=...&min_events=...&forms=...`
  - Returns tickers with dilution-relevant events in the window, with the latest event metadata and counts by form family.
  - Adds `headroom_shares = shares_authorized - shares_outstanding` when both are present.
  - Adds `headroom_ratio = shares_authorized / shares_outstanding` when both are present.

Trading suspensions:
- `GET /api/v1/trading-suspensions?window=14d&current=false&after_id=...&limit=...&symbols=...`
  - Returns normalized SEC H10 suspension rows from the local cache.
  - `current=true` filters to `effective_at <= now <= expires_at`.
  - `symbols` filters by one or more uppercase tickers.
- `POST /api/v1/trading-suspensions/poll`
  - One-shot poll of the SEC suspension RSS feed.
  - Staging normally uses `EQI_ENABLE_TRADING_SUSPENSIONS_WATCHER=true` instead.

## Rate limiting and caching

Rate limiting:
- In-process token bucket limiter is applied to SEC requests (default `EQI_SEC_RATE_LIMIT_RPS=10`).
- This is an app-level guardrail to help remain within SEC fair-access limits.

Caching:
- On-demand company snapshots are cached for hours (default `EQI_CACHE_TTL_SECONDS=21600`).
- Ticker mapping is cached for a day (default `EQI_TICKERS_CACHE_TTL_SECONDS=86400`).
- Filing documents are cached locally when enabled:
  - `EQI_ENABLE_FILING_DOC_CACHE=true` starts a background worker that downloads documents for newly discovered dilution-relevant events.
  - Downloads are throttled by both the global SEC limiter and an additional doc budget:
    - `EQI_FILING_DOC_RATE_LIMIT_RPS` (default: `1`)
    - `EQI_FILING_DOC_WORKER_INTERVAL_SECONDS` (default: `1`)
  - Storage location: `EQI_FILING_DOC_CACHE_DIR` (default: `.eqi-data/filings`)
  - Optional small “seed” backfill (off by default): `EQI_FILING_DOC_INITIAL_BACKFILL_EVENTS` (default: `0`)

Note: the filings watcher is intentionally low-latency (default poll interval is 1 second) and uses the same rate limiter.

## Deployment model (k3s + ArgoCD)

Staging:
- ArgoCD app name: `eqi`
- Overlay: `k8s/overlays/staging`
- Ingress:
- `https://eqi.quantifai.aimtheory.com/`
- Staging enables the background filings watcher via kustomize patch.
- Staging enables the trading-suspensions watcher via kustomize patch for Halt Tracker H10 coverage.

PR previews:
- Generated by an ArgoCD ApplicationSet (`eqi-pr-previews`) from open PRs.
- Each open PR gets its own namespace and hostname:
- `http://dev-preview.eqi.aimtheory.com/`
- Preview apps are deleted when the PR is closed.
- Preview overlay is intentionally prevented from creating/deleting the staging namespace.

Container images:
- PR previews deploy images tagged by commit SHA.
- `:latest` is updated on main; Kubernetes may require a rollout restart to pick up a new `:latest` image digest.

## Deterministic urgency/scoring design (spec-level)

EQI does not use LLMs at runtime for core ingestion/scoring.

However, we still want a deterministic "urgency score" based on established trading knowledge and objective signals.
This will be implemented as a versioned scoring spec in the repo and measured via evidence loops.

Proposed scoring inputs (deterministic):
1) Form family weight (knowledge-driven):
   - Higher: `S-1*`, `S-3*`, `424B*`
   - Medium: `8-K*`
   - Lower: `10-Q*`, `10-K*`, `S-8*`, proxy forms
2) Recency decay:
   - Newer filings score higher; decay as the filing gets older.
3) Burst factor:
   - Multiple dilution-relevant filings for a ticker in a short window increases urgency.
4) Capacity/headroom factor:
   - Larger `(authorized - outstanding)` or higher ratio implies more capacity to issue.
5) Confidence factor:
   - Penalize when share facts are missing or stale.

Output:
- Every filing event and hotlist row should carry:
  - `score` (0-100)
  - `score_components` (optional breakdown) so the system remains auditable.

Validation:
- Treat the scoring model as a hypothesis; validate via backtest/forward-test metrics defined by the trading team.

### Scoring v1 (implemented)

Implementation:
- `src/eqi/scoring.py`

Filing event score:
- `score = clamp_0_100(confidence * (form + recency + headroom))`
  - `form = 60 * form_weight(form_type)` where `form_weight` is in `[0,1]`
  - `recency = 30 * exp(-age_seconds / tau)` with half-life ~ 2 hours
  - `headroom = 10 * headroom_factor` derived from `shares_authorized / shares_outstanding` (capped)
  - `confidence = 1.0` when both shares facts are present, else `0.85`

Hotlist score:
- `score = clamp_0_100(latest_event_score + burst)`
  - `latest_event_score` is computed using the filing formula above for the latest event
  - `burst = 10 * log1p(event_count)`

API sorting:
- `GET /api/v1/filings/recent` supports `sort=newest|score` (default `newest`)
- `GET /api/v1/hotlist` supports `sort=newest|score` (default `newest`)

Evidence sources (RAG domain `trading_books`):
- *Finding Alphas* (PDF, sha256 `acc4db4b...f9bc4`), pages 141-163 (institutional research accessibility + SEC Regulation FD; and capacity-limited ideas).

## Ask-Edgar style Q&A (optional)

EQI includes an optional Q&A capability intended for *human* usage ("Ask about this ticker's recent filings").

Constraints:
- Must remain **off the deterministic trading execution path**.
- When enabled, it may use an LLM provider, but it must be easy to disable with env flags and must never block ingestion.
- Because the app currently has **no auth**, enabling a paid LLM provider on an environment that others can reach can incur unwanted cost.
  Keep it disabled in production until auth/entitlements are in place.

API:
- `GET /api/v1/ai/status`
- `POST /api/v1/ai/start`
- `POST /api/v1/ai/ask` body: `{ "ticker": "...", "question": "..." }`

Providers:
- `EQI_AI_PROVIDER=mock` (default): deterministic placeholder answers for wiring/UX.
- `EQI_AI_PROVIDER=openai`: uses OpenAI Responses API.
- Future: `EQI_AI_PROVIDER=runpod` (on-demand startup), behind the same interface.

Guardrail:
- OpenAI is rejected unless auth/entitlements are enabled OR `EQI_AI_ALLOW_PUBLIC=true` (intended for local testing only).

OpenAI config (server-side env vars; never commit keys):
- `OPENAI_API_KEY` (required)
- `EQI_OPENAI_MODEL` (default: `gpt-4o-mini`)
- `EQI_OPENAI_MAX_OUTPUT_TOKENS` (default: `600`)
- `EQI_OPENAI_TEMPERATURE` (default: `0.2`)
- `EQI_OPENAI_TIMEOUT_SECONDS` (default: `30`)

## Known limitations / follow-ups

- SEC Atom feed is global; it is noisy and may require additional filtering or targeted hotlists for very large universes.
- Shares derived from companyfacts can lag or vary by taxonomy/tag availability.
- EQI does not yet parse deal terms (ATM size, shelf size, warrants, convertibles, etc.). The filing document cache is the prerequisite for that deeper extraction.
- Scoring v1 is intentionally a transparent triage heuristic; the next step is to validate/iterate with trading-team-defined evidence loops.
