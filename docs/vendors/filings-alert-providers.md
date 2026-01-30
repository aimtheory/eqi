# Vendor Notes: SEC Filings Alert APIs (Push/Stream)

EQI's baseline approach is to poll SEC EDGAR public endpoints directly (subject to SEC fair-access limits).
This is typically the earliest possible source of availability, but it is pull-based (polling).

Vendors can be useful when we want:
- Push delivery (webhooks / websockets) instead of polling.
- Higher throughput for document downloads (hosted mirrors) without SEC IP blocks.
- Extra metadata (ticker mapping, entity graph, normalized tags) and operational reliability.

Important: vendors cannot receive filings *before* they are accepted/published by EDGAR; they can only reduce our
ops burden and provide better delivery primitives.

## What to measure (latency + reliability)

For each candidate provider, benchmark:
- Latency: `first_seen_vendor_ts - first_seen_sec_ts` (seconds)
- Replay: can we backfill from a timestamp or cursor id?
- Delivery: websocket/webhook; reconnect semantics; ordering guarantees; duplicates
- Coverage: all form types vs subset; issuer mapping quality (CIK/ticker history)
- Terms: redistribution restrictions; caching/display limits; licensing constraints

## Candidates to consider

### sec-api.io

Claims a real-time stream of new filings via WebSockets:
- Docs: https://sec-api.io/docs/stream-api
- Endpoint format: `wss://stream.sec-api.io?apiKey=...`

Notes:
- Requires API key and subscription.
- Also offers higher-rate download hosting (vendor-hosted filings/exhibits), which can avoid SEC IP blocks.

### Intrinio

Provides filings endpoints (REST / CSV) including "latest filings" and per-company filings:
- Docs (v2 example): https://docs.intrinio.com/documentation/web_api/get_all_filings_v2
- Company filings: https://docs.intrinio.com/documentation/web_api/get_company_filings_v2

Notes:
- Intrinio's "Fundamentals Silver" guide states filings are typically updated on a rolling basis ~20-30 minutes after
  acceptance/processing.

### Polygon.io

Provides standardized fundamentals data sourced from SEC filings:
- Financials API announcement: https://polygon.io/blog/new-stock-financials-api/

Notes:
- Great for normalized fundamentals and point-in-time reference data.
- Not necessarily optimized for sub-minute, push-style filing alerts.

### Other emerging APIs

There are additional "clean JSON" SEC/filings APIs in the ecosystem; evaluate carefully for:
- actual EDGAR source-of-truth alignment,
- latency claims,
- terms/licensing,
- long-term reliability.

## Recommended path (pragmatic)

1) Keep EQI's direct-to-EDGAR poller as the source-of-truth baseline.
2) If we need push delivery, test one vendor stream in parallel and measure latency + reliability.
3) Choose "build vs buy" based on measured deltas and licensing constraints.

