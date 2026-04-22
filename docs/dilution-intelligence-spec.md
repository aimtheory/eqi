# EQI Dilution Intelligence Design Specification

## Executive Summary

This document specifies the design for extending EQI (Equity Capital Indexer) from a foundational SEC EDGAR ingestion service into a comprehensive dilution intelligence platform. The target capability set matches the proprietary dilution analysis provided by AskEdgar V2, but built on a clean-room, deterministic, auditable foundation using only public SEC data sources.

**Core principle:** Every signal must be traceable to a specific SEC filing, with extraction logic visible in code. No black-box models. No undisclosed data sources.

**Scope:** This specification covers architecture, data models, component designs, and API contracts. Implementation sequencing and project planning are outside scope.

---

## 1. Current State (EQI v1)

EQI today provides:
- **Company snapshots**: ticker → CIK → submissions + companyfacts → shares outstanding, shares authorized, HQ metadata
- **Filing event feed**: near-real-time ingestion of dilution-relevant forms (S-1, S-3, 424B, 8-K, 10-K, 10-Q, etc.) from SEC Atom feed
- **Deterministic scoring**: single urgency score (0-100) based on form type weight, recency decay, and share headroom
- **Hotlist**: tickers ranked by filing activity in a time window
- **Filing document cache**: local storage of SEC submission text files with best-effort plaintext extraction
- **API**: RESTful endpoints for companies, filings, hotlist, and document retrieval

**Storage**: SQLite with WAL mode (cache entries, filing events, filing documents)

---

## 2. Target Capabilities

### 2.1 Dilution Risk Rating

Five sub-scores that compose an overall dilution risk assessment:

| Sub-score | Description | Primary Sources |
|-----------|-------------|-----------------|
| **Offering Ability** | Can the company issue new shares? (shelf active? ATM? S-1 pending?) | S-3, S-1, EFFECT, 8-K |
| **Dilution %** | Historical dilution pressure (shares issued / current O/S) | Offerings ledger, companyfacts history |
| **Offering Frequency** | How often has the company raised capital? | Filing event history |
| **Cash Need** | Urgency of cash need (months of runway) | 10-Q, 10-K XBRL (cash position, burn) |
| **Warrant Exercise Risk** | In-the-money warrants outstanding vs. float | 8-K, S-1, warrant exercise filings |

Each sub-score produces a discrete rating: `High`, `Medium`, `Low`, or `Unknown`.

The overall rating is a weighted composition of sub-scores, not an average. Weights are configurable and versioned.

### 2.2 Offerings Ledger

A structured historical record of every capital raise:
- Filing accession and form type
- Offering type classification (registered offering, ATM, private placement, PIPE, debt offering, etc.)
- Shares offered, share price, gross proceeds
- Warrants included (amount, exercise price, expiration)
- Underwriters / placement agents
- Investors (if disclosed)
- Status pipeline: filed → amended → effective → completed

### 2.3 SEC Registrations Tracker

Active shelf registrations, ATM programs, and equity lines:
- Registration type (S-3 shelf, SPA equity line, etc.)
- Filing date, effective date, expiration date
- Total amount registered
- Amount remaining / drawn
- Baby shelf status (over/under $75M limit)
- Underwriting banks

### 2.4 Warrant & Convertible Securities Tracker

Per-ticker inventory of outstanding dilutive instruments:
- Warrants: amount issued, amount remaining, exercise price, exercisable date, expiration date, registration status
- Convertible notes: conversion price, maturity date, original principal, remaining principal, underlying shares if converted
- Pre-funded warrants: cost basis

### 2.5 Historical Capital Structure Time-Series

Quarterly-resolution history derived from SEC filings:
- Shares outstanding
- Shares authorized
- Float (best-effort from 10-K/10-Q when disclosed)
- Insider / affiliate / institutional ownership percentages
- Market cap (requires external price feed)

### 2.6 Reverse Split Tracker

Historical and upcoming reverse splits:
- Split ratio, execution date, announcement date
- Current float and O/S at time of split
- Status (announced, pending, executed)

### 2.7 Filing Categorization & Enrichment

Every dilution-relevant filing tagged with:
- Form family (S-1, S-3, 424B, 8-K, etc.)
- Event type (new offering, amendment, effectiveness notice, completion, etc.)
- Dilution relevance score (how directly related to share issuance)
- Extracted entities (offering amount, shares, price, warrants, banks)

---

## 3. Architecture Overview

### 3.1 Component Diagram

```
┌─────────────────────────────────────────────────────────────────────┐
│                         EQI FastAPI App                              │
│  ┌──────────────┐  ┌──────────────┐  ┌──────────────┐              │
│  │   Company    │  │   Filing     │  │   Dilution   │              │
│  │   Service    │  │   Service    │  │ Intelligence │              │
│  └──────────────┘  └──────────────┘  └──────────────┘              │
│         │                 │                  │                      │
│  ┌─────────────────────────────────────────────────────────────┐   │
│  │              Dilution Intelligence Engine                    │   │
│  │  ┌─────────────┐  ┌──────────────┐  ┌─────────────────────┐ │   │
│  │  │  Document   │  │   Issuer     │  │   Risk Scoring      │ │   │
│  │  │ Extraction  │──│   State      │──│     Engine          │ │   │
│  │  │  Pipeline   │  │   Machine    │  │                     │ │   │
│  │  └─────────────┘  └──────────────┘  └─────────────────────┘ │   │
│  └─────────────────────────────────────────────────────────────┘   │
└─────────────────────────────────────────────────────────────────────┘
                              │
              ┌───────────────┼───────────────┐
              ▼               ▼               ▼
    ┌─────────────────┐ ┌──────────┐ ┌──────────────┐
    │  SQLite Event   │ │ Document │ │  External    │
    │    Store        │ │  Cache   │ │ Price Feed   │
    │  (Extended)     │ │ (.txt)   │ │  (Optional)  │
    └─────────────────┘ └──────────┘ └──────────────┘
```

### 3.2 Component Descriptions

**Document Extraction Pipeline**
- Reads cached SEC filing text from local document store
- Applies deterministic extraction rules (regex, pattern matching) for common structures
- Falls back to LLM-based extraction for ambiguous or complex filings
- Outputs structured JSON with confidence scores per field
- Stores extracted facts in normalized tables

**Issuer State Machine**
- Maintains per-ticker state across filing lifecycle
- Tracks offerings from S-1 filing through completion
- Tracks shelf registrations from filing through expiration
- Tracks warrant/convertible inventory (issuances, exercises, expirations)
- Reconciles amendments and supersessions

**Risk Scoring Engine**
- Computes 5 sub-scores from issuer state and extracted facts
- Applies configurable, versioned weights to produce overall rating
- All scores deterministic and auditable (no ML at runtime)
- Supports backtesting via point-in-time reconstruction

---

## 4. Data Model

### 4.1 Core Tables (Extended from EQI v1)

#### `filing_events` (Existing — Extended)

| Column | Type | Description |
|--------|------|-------------|
| `id` | INTEGER PK | Auto-increment |
| `accession` | TEXT UNIQUE | SEC accession number |
| `cik` | TEXT | Company CIK |
| `ticker` | TEXT | Ticker symbol |
| `form_type` | TEXT | SEC form type |
| `filed_date` | TEXT | Filing date |
| `event_type` | TEXT | **NEW:** classification (offering_filed, amendment, effectiveness, completion, etc.) |
| `dilution_relevance` | REAL | **NEW:** 0-1 score of dilution relevance |
| `parent_accession` | TEXT | **NEW:** for amendments, links to original filing |
| `extracted_facts` | JSON | **NEW:** structured extraction output |
| `extraction_confidence` | REAL | **NEW:** overall confidence 0-1 |
| `score` | REAL | Urgency score (existing) |
| `score_components` | JSON | Score breakdown (existing) |

#### `offerings` (New)

| Column | Type | Description |
|--------|------|-------------|
| `id` | INTEGER PK | |
| `accession` | TEXT | Filing accession |
| `ticker` | TEXT | |
| `offering_type` | TEXT | registered, atm, private_placement, pipe, debt, etc. |
| `status` | TEXT | filed, amended, effective, completed, withdrawn |
| `shares_offered` | INTEGER | |
| `share_price` | REAL | |
| `gross_proceeds` | REAL | |
| `warrants_included` | BOOLEAN | |
| `warrant_shares` | INTEGER | |
| `warrant_exercise_price` | REAL | |
| `underwriters` | JSON | Array of bank names |
| `investors` | JSON | Array of investor names |
| `filed_at` | TEXT | |
| `effective_at` | TEXT | |
| `completed_at` | TEXT | |
| `superseded_by` | TEXT | Accession of superseding amendment |

#### `registrations` (New)

| Column | Type | Description |
|--------|------|-------------|
| `id` | INTEGER PK | |
| `accession` | TEXT | S-3 or S-1 accession |
| `ticker` | TEXT | |
| `registration_type` | TEXT | shelf, atm, equity_line, share_resale |
| `total_amount` | REAL | Total dollars registered |
| `amount_remaining` | REAL | |
| `is_effective` | BOOLEAN | |
| `filed_at` | TEXT | |
| `effective_at` | TEXT | |
| `expiration_at` | TEXT | |
| `over_baby_shelf` | BOOLEAN | |
| `banks` | JSON | |

#### `warrants` (New)

| Column | Type | Description |
|--------|------|-------------|
| `id` | INTEGER PK | |
| `ticker` | TEXT | |
| `issuance_accession` | TEXT | Filing where issued |
| `warrants_amount` | INTEGER | Total issued |
| `warrants_remaining` | INTEGER | Outstanding |
| `exercise_price` | REAL | |
| `exercisable_date` | TEXT | |
| `expiration_date` | TEXT | |
| `registered` | TEXT | Registration status |
| `prefunded_cost` | REAL | If pre-funded |

#### `convertibles` (New)

| Column | Type | Description |
|--------|------|-------------|
| `id` | INTEGER PK | |
| `ticker` | TEXT | |
| `issuance_accession` | TEXT | |
| `conversion_price` | REAL | |
| `principal_amount` | REAL | Original |
| `principal_remaining` | REAL | |
| `maturity_date` | TEXT | |
| `underlying_shares` | INTEGER | If fully converted |

#### `dilution_scores` (New)

| Column | Type | Description |
|--------|------|-------------|
| `id` | INTEGER PK | |
| `ticker` | TEXT | |
| `computed_at` | TEXT | Timestamp |
| `score_version` | TEXT | Weight config version |
| `overall` | TEXT | High / Medium / Low / Unknown |
| `offering_ability` | TEXT | |
| `dilution_pct` | TEXT | |
| `offering_frequency` | TEXT | |
| `cash_need` | TEXT | |
| `warrant_exercise` | TEXT | |
| `raw_values` | JSON | Numeric inputs for transparency |

#### `issuer_state` (New)

Per-ticker point-in-time state snapshot:

| Column | Type | Description |
|--------|------|-------------|
| `ticker` | TEXT PK | |
| `snapshot_at` | TEXT PK | |
| `active_shelves` | INTEGER | Count of effective shelf registrations |
| `active_atms` | INTEGER | |
| `shelf_capacity_remaining` | REAL | |
| `pending_s1` | BOOLEAN | |
| `pending_s1_shares` | INTEGER | |
| `warrants_outstanding` | INTEGER | |
| `convertibles_outstanding` | INTEGER | |
| `last_offering_at` | TEXT | |
| `offerings_12m` | INTEGER | Count |

### 4.2 Indexes

```sql
-- For point-in-time lookups
CREATE INDEX idx_issuer_state_ticker_time ON issuer_state(ticker, snapshot_at);

-- For backtesting
CREATE INDEX idx_dilution_scores_ticker_time ON dilution_scores(ticker, computed_at);

-- For offering pipeline queries
CREATE INDEX idx_offerings_ticker_status ON offerings(ticker, status);

-- For registration lookups
CREATE INDEX idx_registrations_ticker_effective ON registrations(ticker, is_effective);
```

---

## 5. Document Extraction Pipeline Design

### 5.1 Two-Pass Architecture

```
Filing Text (submission.txt)
    │
    ▼
┌─────────────────────┐
│  Pass 1: Structural │
│  - Segment into     │
│    cover page,      │
│    prospectus,      │
│    exhibits         │
│  - Detect form type │
│    and filing party │
└──────────┬──────────┘
           │
           ▼
┌─────────────────────┐
│  Pass 2: Extraction │
│  - Deterministic    │
│    rules first      │
│  - LLM fallback     │
│    for ambiguous    │
│    sections         │
└──────────┬──────────┘
           │
           ▼
┌─────────────────────┐
│  Validation Layer   │
│  - Range checks     │
│  - Cross-field      │
│    consistency      │
│  - Confidence       │
│    scoring          │
└─────────────────────┘
```

### 5.2 Deterministic Extraction Rules

**Cover Page Patterns**
- `Offering Price?:?\s*\$?([0-9,.]+)` — share price
- `([0-9,]+)\s*shares?` — shares offered
- `\$([0-9,.]+)\s*million` — proceeds in millions
- `(ATM|At-the-Market)` — ATM detection

**Prospectus Table Extraction**
- Locate "Summary of the Offering" or "The Offering" sections
- Extract tabular data for price, shares, warrants
- Handle HTML tables and plain-text ASCII tables

**Warrant Terms**
- `Warrant Exercise Price[:\s]+\$?([0-9,.]+)`
- `([0-9,]+)\s*Series\s*\w+\s*warrants?`
- `exercisable\s+(?:commencing\s+)?([A-Z][a-z]+ \d{1,2},? \d{4})`

**Convertible Terms**
- `Conversion Price[:\s]+\$?([0-9,.]+)`
- `convertible\s+(?:at\s+)?\$?([0-9,.]+)\s*per\s*share`
- `Maturity Date[:\s]+([A-Z][a-z]+ \d{1,2},? \d{4})`

### 5.3 LLM Fallback Design

**When to use LLM:**
- Deterministic rules return no match for a critical field
- Multiple conflicting values detected (ambiguous parsing)
- Complex legal language that doesn't match standard patterns
- Exhibit attachments with non-standard formatting

**Prompt structure:**
```
You are a financial document parser. Extract structured data from this SEC filing excerpt.

Form type: {form_type}
Section: {section_name}

Extract the following fields. If a field is not present, return null.
- shares_offered (integer)
- share_price (decimal)
- gross_proceeds (decimal)
- warrants_included (boolean)
- warrant_shares (integer)
- warrant_exercise_price (decimal)

Return ONLY a JSON object. No explanation.

Excerpt:
{excerpt_text}
```

**Model choice:** GPT-4o-mini or equivalent cheap, fast model. Temperature 0.0 for determinism.

### 5.4 Validation Layer

Every extracted field passes through validators:

```python
validators = {
    "share_price": lambda x: 0.0001 < x < 10000,
    "shares_offered": lambda x: 1000 < x < 10_000_000_000,
    "gross_proceeds": lambda x: 1000 < x < 100_000_000_000,
    "warrant_exercise_price": lambda x: 0.0001 < x < 10000,
}
```

Cross-field consistency:
- `gross_proceeds ≈ shares_offered × share_price` (within 20%)
- `warrant_exercise_price` should be near `share_price` (within 2x)

Confidence scoring:
- `1.0` — deterministic rule matched cleanly
- `0.8` — deterministic rule matched with minor ambiguity
- `0.6` — LLM extraction with validation pass
- `0.4` — LLM extraction without validation
- `0.0` — extraction failed

---

## 6. Issuer State Machine Design

### 6.1 Offering Lifecycle

```
States: FILED → AMENDED → EFFECTIVE → COMPLETED | WITHDRAWN

Transitions:
  S-1 filed              → FILED
  S-1/A filed            → AMENDED (update terms, link to parent)
  EFFECT declared        → EFFECTIVE
  424B filed             → (no state change, but record prospectus terms)
  8-K (completion)       → COMPLETED
  S-1 withdrawn          → WITHDRAWN
```

**Supersession logic:**
- An amendment (S-1/A) supersedes the previous version for term extraction
- The original accession remains in the chain for audit
- `superseded_by` column links to the newer accession
- When querying "current offering terms," follow the supersession chain to the latest non-superseded version

### 6.2 Registration Lifecycle

```
States: FILED → EFFECTIVE → ACTIVE → EXPIRED | FULLY_DRAWN

Transitions:
  S-3 filed              → FILED
  EFFECT declared        → EFFECTIVE → ACTIVE
  8-K (takedown)         → ACTIVE (reduce amount_remaining)
  8-K (completion)       → ACTIVE or FULLY_DRAWN
  Expiration date passed → EXPIRED
```

**Remaining capacity calculation:**
```
amount_remaining = total_amount - sum(takedown_amounts)
```

Track each takedown from 8-K filings that reference the shelf accession.

### 6.3 Warrant Inventory

```
Events:
  ISSUANCE (from S-1, 8-K)     → add to warrants_remaining
  EXERCISE (from 8-K)          → reduce warrants_remaining
  EXPIRATION (date passed)     → reduce warrants_remaining
  ADJUSTMENT (from 8-K)        → update exercise_price, warrants_amount
```

**In-the-money calculation:**
```
if external_price_feed_available:
    itm = (market_price - exercise_price) / exercise_price
    warrant_risk = High if itm > 0.25 else Medium if itm > 0 else Low
else:
    warrant_risk = Unknown  # Cannot calculate without price
```

---

## 7. Risk Scoring Engine Design

### 7.1 Sub-Score Definitions

#### Offering Ability

Determines whether the company has mechanisms in place to issue new shares.

```python
def offering_ability_score(ticker_state):
    score = 0
    
    if ticker_state.active_shelves > 0:
        score += 40
    if ticker_state.active_atms > 0:
        score += 30
    if ticker_state.pending_s1:
        score += 30
    if ticker_state.shelf_capacity_remaining > 10_000_000:
        score += 20
        
    if score >= 70:
        return "High"
    elif score >= 40:
        return "Medium"
    elif score > 0:
        return "Low"
    else:
        return "Unknown"
```

#### Dilution %

Measures historical dilution relative to current capital structure.

```python
def dilution_pct_score(offerings_history, current_shares_outstanding):
    if not current_shares_outstanding:
        return "Unknown"
    
    # Sum all shares issued in past 24 months
    shares_issued_24m = sum(
        o.shares_offered for o in offerings_history
        if o.completed_at and o.completed_at > (now - 24 months)
    )
    
    dilution_ratio = shares_issued_24m / current_shares_outstanding
    
    if dilution_ratio > 0.50:
        return "High"
    elif dilution_ratio > 0.20:
        return "Medium"
    elif dilution_ratio > 0:
        return "Low"
    else:
        return "Unknown"
```

#### Offering Frequency

How often has the company raised capital recently?

```python
def offering_frequency_score(offerings_history):
    offerings_12m = count(offerings_history, window=12 months)
    offerings_24m = count(offerings_history, window=24 months)
    
    if offerings_12m >= 3 or offerings_24m >= 5:
        return "High"
    elif offerings_12m >= 2 or offerings_24m >= 3:
        return "Medium"
    elif offerings_12m >= 1:
        return "Low"
    else:
        return "Unknown"
```

#### Cash Need

Urgency based on cash runway. **Requires external data or 10-Q/10-K parsing.**

```python
def cash_need_score(financial_data):
    if not financial_data:
        return "Unknown"
    
    months_remaining = financial_data.cash_remaining_months
    
    if months_remaining < 6:
        return "High"
    elif months_remaining < 12:
        return "Medium"
    elif months_remaining < 24:
        return "Low"
    else:
        return "Unknown"
```

**Note:** This sub-score is tiered — basic version uses cash position from XBRL; advanced version requires quarterly burn rate calculation.

#### Warrant Exercise Risk

Risk of near-term warrant exercise dilution.

```python
def warrant_exercise_score(warrants, price_feed=None):
    if not warrants:
        return "Unknown"
    
    if not price_feed:
        # Without price, use time-based heuristic
        near_expiration = sum(1 for w in warrants 
                            if w.expiration_date < (now + 90 days))
        if near_expiration > 0:
            return "Medium"  # Can't determine moneyness without price
        return "Low"
    
    # With price feed: calculate in-the-money warrants
    itm_warrants = sum(
        w.warrants_remaining for w in warrants
        if price_feed.current_price > w.exercise_price
    )
    
    itm_ratio = itm_warrants / total_warrants if total_warrants else 0
    
    if itm_ratio > 0.50:
        return "High"
    elif itm_ratio > 0.20:
        return "Medium"
    elif itm_ratio > 0:
        return "Low"
    else:
        return "Unknown"
```

### 7.2 Overall Score Composition

```python
OVERALL_WEIGHTS = {
    "offering_ability": 0.30,
    "dilution_pct": 0.25,
    "offering_frequency": 0.20,
    "cash_need": 0.15,
    "warrant_exercise": 0.10,
}

def overall_risk_rating(sub_scores):
    # Convert text ratings to numeric
    rating_values = {"High": 3, "Medium": 2, "Low": 1, "Unknown": 0}
    
    weighted_sum = sum(
        rating_values.get(sub_scores[key], 0) * weight
        for key, weight in OVERALL_WEIGHTS.items()
    )
    
    # Normalize to 0-3 scale
    max_possible = 3.0  # All High
    normalized = weighted_sum / max_possible  # 0.0 to 1.0
    
    if normalized >= 0.70:
        return "High"
    elif normalized >= 0.40:
        return "Medium"
    elif normalized > 0:
        return "Low"
    else:
        return "Unknown"
```

### 7.3 Score Versioning

All weight configurations are versioned:

```python
SCORE_VERSIONS = {
    "v1": {
        "weights": OVERALL_WEIGHTS,
        "effective_from": "2026-04-01",
        "description": "Initial release with domain-knowledge weights",
    }
}
```

Every `dilution_scores` row records which version was used. This enables:
- Backtesting with consistent scoring
- A/B testing different weight configurations
- Audit trail for score changes

---

## 8. API Design

### 8.1 New Endpoints

#### Dilution Intelligence

```
GET /api/v1/dilution/{ticker}
GET /api/v1/dilution/{ticker}/history?from=YYYY-MM-DD&to=YYYY-MM-DD
GET /api/v1/dilution/screen?risk=High&min_market_cap=...&limit=100
```

**Response:**
```json
{
  "ticker": "XYZ",
  "computed_at": "2026-04-22T10:00:00Z",
  "score_version": "v1",
  "overall": "High",
  "sub_scores": {
    "offering_ability": "High",
    "dilution_pct": "Medium",
    "offering_frequency": "High",
    "cash_need": "Medium",
    "warrant_exercise": "Low"
  },
  "raw_values": {
    "active_shelves": 2,
    "shelf_capacity_remaining": 50000000,
    "offerings_12m": 3,
    "cash_remaining_months": 8,
    "itm_warrants_ratio": 0.15
  }
}
```

#### Offerings

```
GET /api/v1/offerings/{ticker}
GET /api/v1/offerings/{ticker}/active
GET /api/v1/offerings/recent?window=90d&limit=100
```

#### Registrations

```
GET /api/v1/registrations/{ticker}
GET /api/v1/registrations/{ticker}/active
```

#### Warrants & Convertibles

```
GET /api/v1/securities/{ticker}/warrants
GET /api/v1/securities/{ticker}/convertibles
GET /api/v1/securities/{ticker}/dilutive-capacity
```

#### Issuer State (Point-in-Time)

```
GET /api/v1/state/{ticker}?as_of=YYYY-MM-DD
```

**Critical for backtesting** — returns issuer state as it would have appeared on the specified date.

### 8.2 Point-in-Time Query Semantics

The `as_of` parameter enables backtesting-grade historical queries:

```sql
-- For any table with point-in-time data:
SELECT * FROM issuer_state 
WHERE ticker = ? AND snapshot_at <= ? 
ORDER BY snapshot_at DESC LIMIT 1;
```

This pattern applies to:
- `issuer_state`
- `dilution_scores`
- `registrations` (filter by effective_at ≤ as_of ≤ expiration_at)
- `warrants` (filter by issuance ≤ as_of and not yet exercised/expired)

---

## 9. Backtesting Architecture

### 9.1 Immutability Contract

For backtest-valid data, the following tables are **append-only** after initial insertion:
- `filing_events` (never update; corrections are new rows with `correction_of` field)
- `offerings` (status transitions create new rows, don't update existing)
- `registrations` (same)
- `dilution_scores` (new computation = new row)

Only reference tables (ticker mappings, company metadata) may be updated.

### 9.2 Point-in-Time Reconstruction

The backtesting engine queries the database at a specific historical date and reconstructs:

1. **What filings were known as of date X?**
   - All filing_events with `filed_date ≤ X`
   - Exclude any events with `corrected_by` pointing to a later correction

2. **What was the issuer state as of date X?**
   - Latest `issuer_state` snapshot before or on X

3. **What was the dilution risk as of date X?**
   - Latest `dilution_scores` before or on X for the desired score_version

### 9.3 Historical Data Acquisition Strategy

**Phase 1: Initial Backfill**
- Target: 2-3 years of history
- Scope: Dilution-relevant forms only (S-1, S-3, 424B, 8-K, 10-K, 10-Q, EFFECT)
- Method: EDGAR daily index (`master.idx`) → filter forms → download submission.txt
- Rate: 2-5 RPS sustained (well below SEC 10 RPS limit)
- Estimated volume: 50k-150k filings, ~75-200 GB

**Phase 2: Ongoing Incremental**
- Daily: Atom feed poll for new filings
- Document cache worker fetches new filings automatically
- Extraction pipeline processes new documents within hours

**Phase 3: Selective Deep History**
- For specific backtests requiring >3 years, targeted backfill of relevant tickers
- Not required for initial operational use

---

## 10. External Dependencies

### 10.1 Required (SEC Only)
- SEC EDGAR companyfacts (XBRL)
- SEC EDGAR submissions
- SEC EDGAR Atom feed
- SEC EDGAR daily index (`master.idx`)
- SEC EDGAR filing documents (`submission.txt`)

### 10.2 Optional (Enhanced Accuracy)
- **Price feed** — Required for: market cap, warrant moneyness, gap statistics, Nasdaq compliance
  - Recommended: Polygon.io Grouped Daily (1 API call gets all US equities)
- **News feed** — For news categorization and sentiment (defer unless needed)
- **Ownership data** — For institutional ownership percentages (can derive from 13F but delayed)

### 10.3 Not Required
- LLM provider for extraction — optional fallback only
- AskEdgar API — this design replaces it
- Any proprietary data feeds for core functionality

---

## 11. Deterministic Design Principles

1. **No ML at runtime for scoring.** All risk scores are deterministic functions of extracted features.
2. **All weights are versioned and visible.** No hidden configurations.
3. **Every extracted fact links to a source accession.** Full audit trail from score → extracted fact → filing document → SEC EDGAR.
4. **Append-only history.** Never mutate historical records; corrections are new rows.
5. **Graceful degradation.** If external data (prices) is unavailable, scores degrade to "Unknown" rather than failing or hallucinating.
6. **Confidence scoring.** Every extracted field carries a confidence score; consumers decide whether to trust it.

---

## 12. Open Questions

1. **Cash burn calculation**: Should we parse 10-Q/10-K financial statements for cash position and derive runway, or accept that cash_need will be "Unknown" for many tickers without external data?
2. **Float derivation**: Should we attempt to derive float from 10-K/10-Q disclosures (sparse and inconsistent), or treat float as an external-data-only field?
3. **Amendment handling depth**: How many levels of S-1/A → S-1/A chains should we model? Most offerings have 1-3 amendments, but some have 10+.
4. **Warrant adjustment events**: How do we handle anti-dilution adjustments, repricings, and exchanges that modify warrant terms post-issuance?
5. **Cross-filing reconciliation**: When an offering is referenced in multiple filings (S-1, 8-K, 424B, EFFECT), how do we merge them into a single offering record vs. keep them separate?

---

## Appendix A: Comparison to AskEdgar V2

| Capability | AskEdgar V2 | EQI with this spec |
|-----------|-------------|-------------------|
| Data source | AskEdgar proprietary extraction | Clean-room SEC EDGAR only |
| Dilution risk rating | 5 sub-scores + overall | 5 sub-scores + overall (matching) |
| Offerings ledger | Yes | Yes |
| Warrant/convertible tracking | Yes | Yes |
| SEC registrations | Yes | Yes |
| Historical float time-series | Yes | Yes (with gaps for older data) |
| News categorization | Yes | No (out of scope) |
| AI chart analysis | Yes | No (out of scope) |
| Gap statistics | Yes | Only with external price feed |
| Pump-and-dump tracker | Yes | No (out of scope) |
| Nasdaq compliance | Yes | Only with external price feed |
| Reverse splits | Yes | Yes |
| Point-in-time backtesting | Unknown | Explicitly designed for |
| Data immutability | Unknown | Guaranteed by design |
| API rate limit | 1,000/min (Enterprise) | Unlimited (local) |
| Cost | $500-2,000+/mo | Infrastructure only |

**Key differentiator:** EQI provides full provenance (every score traceable to source filing) and immutable historical data. AskEdgar provides convenience and human-audited accuracy, but with vendor lock-in and unknown backtesting validity.
