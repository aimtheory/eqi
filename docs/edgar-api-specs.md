# SEC EDGAR API Specs (Quick Reference) + 10 RPS Retrieval Strategy

EQI uses SEC EDGAR public endpoints. The SEC enforces a fair-access policy, including a hard cap of **10 requests/second** per IP and a **required** `User-Agent` with contact information.

This doc is intended to be memorized by the team and to serve as the canonical reference for:
- Which endpoints to use (and why)
- What headers/limits the SEC expects
- How to allocate the **10 rps** budget for the lowest-latency "new filing detected" workflow

## Fair-access constraints (must follow)

- **Rate limit**: 10 requests/second per IP (aggregate across endpoints).
- **User-Agent**: must uniquely identify your app and include a way to contact you (email or phone).
- **Respect caching**: use conditional requests (ETag / If-Modified-Since) and short-lived caches where practical.

Recommended default `User-Agent` for EQI:

```text
EQI/0.1 (contact: customer.service@aimtheory.com)
```

## Core endpoints (used by EQI today)

Ticker/CIK mapping (refresh daily, cache locally):

```text
https://www.sec.gov/files/company_tickers.json
```

Company "submissions" (fastest per-company filing index; also includes name, SIC, state/country, etc.):

```text
https://data.sec.gov/submissions/CIK##########.json
```

Company facts (XBRL facts; used for shares outstanding/authorized):

```text
https://data.sec.gov/api/xbrl/companyfacts/CIK##########.json
```

Company concept (pull a single concept without downloading the entire companyfacts blob):

```text
https://data.sec.gov/api/xbrl/companyconcept/CIK##########/us-gaap/{concept}.json
```

Notes:
- `CIK##########` is a zero-padded 10-digit CIK.
- Company facts are organized by taxonomy and concept, typically `us-gaap` and `dei`.

## Low-latency "new filing" detection options

There is no official "push" from the SEC public endpoints. To detect new filings as soon as they are publicly visible,
we must poll an endpoint that updates quickly and contains the newest filings.

### Option A: Poll "Latest Filings" Atom feed (global discovery)

This is the most cost-efficient way to discover new filings across *all* issuers, using a small number of requests.

```text
https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&output=atom
```

Common query params:
- `type=8-K` (or `S-3`, `S-1`, etc.) to limit noise
- `count=100` to request more entries per fetch

Tradeoff:
- Best for discovering filings without maintaining a huge hotlist.
- Still requires follow-up requests to fetch structured data for tickers you care about.

### Option B: Poll per-company submissions for a hotlist (targeted monitoring)

If you already know the tickers/CIKs that matter (a hotlist), polling submissions is extremely fast and deterministic:

```text
https://data.sec.gov/submissions/CIK##########.json
```

Tradeoff:
- Very low latency *for the hotlist*, but you cannot cover the full market at high frequency within 10 rps.

### Option C: RSS feeds (too slow for "as soon as public")

SEC RSS feeds update on a coarse cadence (e.g., ~10 minutes). They are useful for humans, not for trading-grade alerting.

## 10 requests/second budget allocation (recommended)

Goal: detect filings as soon as they are public, then immediately enrich with enough structured data to drive
trading-side logic (form type, issuer/ticker, and dilution-relevant share facts).

### Baseline allocation

Reserve the budget as follows:

- **2 rps**: global discovery polling (Atom Latest Filings)
- **6 rps**: hotlist submissions polling (only if/when hotlist exists; otherwise keep this for enrichment)
- **2 rps**: enrichment work queue (companyfacts/companyconcept + filing index fetch)

### Hotlist frequency math

If you allocate `R` requests/sec to hotlist submissions and your hotlist size is `N` tickers,
each ticker is polled every `N / R` seconds.

Examples (R=6 rps):
- N=60 tickers -> 10s per ticker
- N=180 tickers -> 30s per ticker
- N=360 tickers -> 60s per ticker

### Enrichment priority order (when a new filing is detected)

Enrichment should be staged so the trading app gets a usable event quickly:

1) **Emit event immediately** with what we already know:
   - accession number / filing URL
   - form type
   - filing timestamp
   - CIK + mapped ticker (from cached mapping)
2) Fetch **companyfacts** (or targeted companyconcept) to compute:
   - shares outstanding (best-available tag)
   - shares authorized (best-available tag)
   - headroom = authorized - outstanding
3) (Optional) Fetch the filing index to locate the primary doc for deeper parsing (ATM, shelf amount, etc.)

This allows "split second" decisioning to start on metadata and follow up with richer parsing as it arrives.

## Vendor options (faster delivery primitives)

If we need webhooks/streams and don't want to maintain polling infrastructure ourselves,
there are commercial vendors that provide real-time filing alerts and APIs. They are not earlier than EDGAR acceptance,
but can reduce operational burden and may provide faster push-style delivery than building our own pollers.

If/when we evaluate vendors, record:
- measured latency vs SEC website visibility
- webhook reliability and replay guarantees
- pricing and licensing constraints

## EQI client usage (trading app)

EQI exposes "dilution-relevant filing events" as a low-latency stream you can consume directly:

- Streaming (recommended): `GET /api/v1/filings/stream?after_id=<last_seen_id>`
- Polling alternative: `GET /api/v1/filings/after?after_id=<last_seen_id>`
- Candidate symbols: `GET /api/v1/hotlist?window=24h&limit=50`

In all cases: treat EQI as the data/analysis plane only (never the deterministic execution path).
