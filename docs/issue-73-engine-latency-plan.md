# Issue 73 engine latency profile and observability plan

This note defines the W2Q implementation contract for EQI issue #73:
http://gitea.quantifai.aimtheory.com/quantifai/eqi/issues/73.

It is driven by engine issue #229:
http://gitea.quantifai.aimtheory.com/quantifai/quantifai-engine/issues/229.

## Engine request profile

The live scanner consumes these EQI shapes from the Berlin path when a strategy
declares EQI enrichment requirements:

- `GET /api/v1/filings/recent?limit=50&window=26h`
- `GET /api/v1/dilution/{ticker}/current`

Expected W2Q load shape:

- Requests are engine-triggered and may arrive in bursts around active scanner
  bars after engine-side requirement gating is implemented.
- The `filings/recent` request is global, not symbol-scoped. It should remain a
  bounded local read over retained filing events for the requested 26 hour
  window and 50 row limit.
- The `dilution/{ticker}/current` request is symbol-scoped at the route path but
  observability must not label individual symbols.
- The request path must not perform synchronous SEC fetches, document fetches,
  backfills, reconciliation, extraction, or other unbounded external work.
- Current smoke evidence from W0 was fast from the control-plane path, but engine
  logs showed EQI client timeouts under live scanner pressure. W2Q must reproduce
  or explain the difference under an engine-shaped profile rather than relying
  on single-request smoke timings.

## Default endpoint budget

Use this default budget unless EQI/SRE documents a better bound before W2Q
implementation:

- Successful calls: p95 <= 1 second for both engine-facing endpoint shapes.
- Explicit error calls: response completed <= 2 seconds for validation errors,
  misses, DB lock/contention failures, dependency unavailability, or internal
  failures that cannot meet the success contract.
- Timeouts are failures. They must not be treated as successful empty data.
- Expected misses, such as unknown tickers or tickers without a current dilution
  score, must return an explicit non-2xx response within the error budget.

## Required no-fallback semantics

EQI must not return fallback data as success for these engine-facing paths.

Disallowed success semantics:

- stale-while-error values;
- degraded values marked as successful enrichment;
- default, empty, or zero-filled dilution scores;
- fabricated filing events or empty filing lists used to hide an internal
  retrieval/storage error;
- silently substituting old cached data when the authoritative fresh/current row
  is missing or the query fails.

Allowed behavior:

- Return the authoritative current local DB/cache value when it exists and meets
  the endpoint contract.
- Return explicit 4xx/5xx errors for missing data, invalid inputs, local DB
  contention, or failed internal work that cannot complete within the budget.
- Keep background watcher, backfill, reconciliation, document cache, and
  extraction states observable through existing operational endpoints instead of
  performing that work synchronously in the engine request path.

## Likely code paths

W2Q should profile and modify only after measuring these paths:

- `src/eqi/main.py`
  - `get_recent_filings` at `/api/v1/filings/recent` parses `window`, computes
    `since_epoch`, calls `CacheStore.list_filing_events`, scores each returned
    event with `score_filing_event`, optionally sorts by score, and returns the
    events.
  - `get_dilution_current` at `/api/v1/dilution/{ticker}/current` maps ticker to
    CIK via `_get_cik_by_ticker`, calls `DilutionSchema.get_latest_dilution_score`,
    and returns 404 when ticker or score is missing.
  - `_get_cik_by_ticker` currently resolves ticker by calling
    `CacheStore.list_filing_events(since_epoch=0, limit=1, tickers=[ticker])`.
- `src/eqi/cache.py`
  - SQLite connection uses WAL and a 5 second busy timeout.
  - `list_filing_events` reads current filing events, left joins document status,
    filters by `discovered_at`, optional forms/tickers, orders by
    `discovered_at DESC, id DESC`, and limits the result.
  - Existing indexes include `idx_filing_events_discovered_at`,
    `idx_filing_events_ticker`, and `idx_filing_events_pit`; W2Q should verify
    whether the engine query shape needs a composite current-event index.
- `src/eqi/dilution_schema.py`
  - SQLite connection uses WAL and a 5 second busy timeout.
  - `get_latest_dilution_score` queries `dilution_scores` by `cik` and
    `effective_until IS NULL`, then orders by `version DESC, score_id DESC`.
  - Existing indexes include `idx_dilution_scores_cik` and
    `idx_dilution_scores_pit`; W2Q should verify whether latest-score lookup
    needs a current-row/composite index.
- `src/eqi/config.py`
  - Existing timeout settings are SEC/network oriented. Add endpoint timeout or
    metric configuration only if measurement shows a concrete need.
- Tests under `tests/`
  - `tests/test_filing_endpoints.py` covers `/api/v1/filings/recent` scoring and
    sorting behavior.
  - `tests/test_pit_api.py` covers `/api/v1/dilution/{ticker}/current` returning
    the latest score.
  - W2Q should add focused endpoint/query regression tests and a bounded smoke or
    load-profile proof for the two engine request shapes.

Existing metrics surface:

- No Prometheus `/metrics` endpoint or request histogram/counter surface was
  found in the current Python files.
- Existing status/readiness endpoints expose operational summaries, but they do
  not provide per-route latency/error observations for these engine-facing paths.

## Bounded observability plan

W2Q should add low-cardinality endpoint observability for the two route enums and
bounded result enums only.

Allowed route enum values:

- `filings_recent`
- `dilution_current`

Allowed result enum values:

- `success`
- `bad_request`
- `not_found`
- `timeout`
- `db_busy`
- `error`

Recommended measures:

- endpoint duration histogram or equivalent summary using route/result enum
  labels only;
- endpoint request counter using route/result enum labels only;
- log fields for route enum, result enum, elapsed milliseconds, and HTTP status.

Forbidden labels/fields in metrics:

- ticker/symbol;
- raw URL or query string;
- request ID;
- user/session/API key identity;
- deployment ID, pod name, strategy name, accession, CIK, or other unbounded
  identifiers.

Logs may include bounded route/result/status/duration context. If deeper
debugging needs a ticker, keep it out of metrics and avoid making it the primary
aggregation key.

## W2Q verification contract

W2Q should provide evidence for:

- `GET /api/v1/filings/recent?limit=50&window=26h` success p95 <= 1 second under
  the documented engine-shaped profile, or explicit errors <= 2 seconds.
- `GET /api/v1/dilution/{ticker}/current` success p95 <= 1 second for a known
  scored ticker, and explicit non-2xx <= 2 seconds for a known miss.
- No synchronous SEC/backfill/reconciliation/document/extraction work occurs in
  either engine-facing request path.
- No fallback, degraded, stale, default, or zero-filled success response is
  returned when required data is missing or the local request path fails.
- Observability uses only route/result enum labels and avoids high-cardinality
  labels.
