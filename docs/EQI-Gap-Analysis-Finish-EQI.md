# EQI Gap Analysis: Finishing the Dilution Intelligence Platform

**Date:** 2026-04-26
**Status:** Active — issues created, work in progress
**Owner:** QuantifAI Engineering

---

## 1. Executive Summary

EQI (Equity Capital Indexer) is a clean-room SEC EDGAR ingestion service that provides US equity capital structure data via REST API. The codebase has a solid v1 foundation but is missing the full dilution-intelligence layer required to match competitor capabilities (AskEdgar V2).

**Most critically:** AskEdgar announced a new "Historical Dilution Ratings" API (backtesting to 2021) rolling out next month. EQI's open PR #3 designs for this capability, but it is unmerged and unimplemented.

This document captures the complete gap between EQI today and EQI's target state, and serves as the durable reference for all work items.

---

## 2. Current State (EQI v1 — Deployed)

### 2.1 Capabilities
- **Company snapshots**: ticker → CIK → submissions + companyfacts → shares outstanding, shares authorized, HQ metadata
- **Filing event feed**: near-real-time ingestion of dilution-relevant forms (S-1, S-3, 424B, 8-K, 10-K, 10-Q) from SEC Atom feed
- **Deterministic urgency scoring**: single score (0-100) based on form type weight, recency decay, and share headroom
- **Hotlist**: tickers ranked by filing activity in a time window
- **Filing document cache**: local storage of SEC submission text files with plaintext extraction
- **REST API + minimal UI**

### 2.2 Architecture
- FastAPI app with SQLite (WAL mode) for cache, filing events, and documents
- K8s deployment with staging/preview overlays
- Deterministic parsing, no runtime LLM dependency

### 2.3 Data Model (Current)
- `filing_events` — accession, CIK, ticker, form_type, filed_date, score (computed on demand), discovered_at
- `filing_documents` — cached submission text
- `app_state` — watcher counters, backfill progress
- **No historical score storage, no point-in-time snapshots, no offerings/registrations/warrants tables**

### 2.4 API Endpoints (Current)
- `GET /api/v1/filings/recent`
- `GET /api/v1/filings/after`
- `GET /api/v1/hotlist`
- Company lookup endpoints
- Document retrieval endpoints

### 2.5 Limitations
- Scores are **recomputed at request time**, not stored historically
- `filing_events` rows are **enriched in-place** (shares data overwrites historical values)
- No offerings ledger, shelf registration tracker, warrant inventory, or convertible tracker
- No point-in-time query capability (`as_of`)
- No backtesting support

---

## 3. Target State (Full Dilution Intelligence)

### 3.1 AskEdgar V2 Parity (PR #3 Spec)
The open PR #3 (`docs/dilution-intelligence-spec.md`) specifies:

#### Dilution Risk Rating
Five sub-scores composing an overall rating:
| Sub-score | Description | Sources |
|-----------|-------------|---------|
| **Offering Ability** | Can company issue new shares? | S-3, S-1, EFFECT, 8-K |
| **Dilution %** | Historical dilution pressure | Offerings ledger, companyfacts |
| **Offering Frequency** | Capital raise frequency | Filing event history |
| **Cash Need** | Runway urgency | 10-Q, 10-K XBRL |
| **Warrant Exercise Risk** | ITM warrants vs float | 8-K, S-1, warrant filings |

#### Structured Trackers
- **Offerings Ledger**: every capital raise with type, shares, price, proceeds, warrants, underwriters, status pipeline
- **SEC Registrations Tracker**: shelf registrations, ATM programs, equity lines with remaining capacity
- **Warrant & Convertible Securities Tracker**: outstanding instruments with exercise/conversion terms
- **Historical Capital Structure Time-Series**: quarterly shares outstanding, authorized, float, ownership
- **Reverse Split Tracker**: historical and upcoming splits

#### API Additions
- `GET /api/v1/dilution/{ticker}` — current ratings
- `GET /api/v1/dilution/{ticker}/history?as_of=YYYY-MM-DD` — point-in-time ratings
- `GET /api/v1/offerings/{ticker}` — offerings ledger
- `GET /api/v1/registrations/{ticker}` — active registrations
- `GET /api/v1/warrants/{ticker}` — warrant inventory
- `GET /api/v1/convertibles/{ticker}` — convertible inventory

### 3.2 Historical Backtesting (AskEdgar New Feature)
- Query dilution ratings for any ticker on any date back to 2021
- Consistent score versioning for comparable historical analysis
- Append-only event store for reproducible reconstruction
- State materializer for point-in-time snapshots

---

## 4. Gap Analysis

### 4.1 Data Model Gaps
| Gap | Impact | Effort |
|-----|--------|--------|
| No `dilution_scores` table | Cannot store/query historical ratings | Medium |
| No `issuer_state` snapshot table | Cannot reconstruct point-in-time state | Medium |
| No `offerings` table | Cannot track capital raise history | Medium |
| No `registrations` table | Cannot track shelf/ATM capacity | Medium |
| No `warrants` table | Cannot track dilutive instruments | Medium |
| No `convertibles` table | Cannot track debt-to-equity risk | Medium |
| In-place row updates | Destroys historical fidelity | High |
| No immutable event store | Cannot reconstruct past state accurately | High |

### 4.2 Pipeline Gaps
| Gap | Impact | Effort |
|-----|--------|--------|
| No document extraction pipeline | Cannot extract structured data from filings | High |
| No issuer state machine | Cannot track offering/registration lifecycles | High |
| No historical backfill pipeline | Cannot seed data back to 2021 | High |
| No price feed integration | Cannot calculate warrant moneyness | Medium |
| No XBRL cash/burn parser | Cannot compute cash need sub-score | High |

### 4.3 API/Contract Gaps
| Gap | Impact | Effort |
|-----|--------|--------|
| No `as_of` query parameter | Cannot do point-in-time lookups | Low |
| No OpenAPI schema | Engine/strategy clients lack machine-readable contract | Medium |
| No SSE event versioning | Streaming format not contractized | Medium |
| No dilution rating endpoints | Full API surface unimplemented | Medium |

### 4.4 Cross-Repo Dependencies
| Dependency | Source | Status |
|------------|--------|--------|
| Engine catalyst adapter | ADR-0064 | EQI is canonical `sec_filings` provider |
| Company reference data | ADR-0036 | Engine depends on EQI for shares outstanding, SIC, HQ |
| Scanner universe logic | ADR-0043 | Needs Exchange, ListingTier from EQI refdata |
| Filing taxonomy router | ADR-0044 | Deterministic parsing required (no LLM at runtime) |
| Fail-closed catalyst | ADR-0064 / contract | `RequireCatalyst=true` blocks entry on missing data |
| Strategy dependencies | 4 strategy specs | Gap 424B3, 8K Material Change, Intraday Capital Raise, Open Spike |

---

## 5. Work Breakdown

### Phase 1: Foundation (Merge PR #3, Schema, Immutable Store)
1. **Merge or iterate PR #3** — dilution intelligence design spec
2. **Implement immutable event store** — stop in-place updates, append-only semantics
3. **Create new database tables** — `dilution_scores`, `issuer_state`, `offerings`, `registrations`, `warrants`, `convertibles`
4. **Add database indexes** — PIT lookup indexes, backtesting indexes
5. **Create OpenAPI schema** — formal API contract for all endpoints

### Phase 2: Extraction & State Machine
6. **Build document extraction pipeline** — deterministic rules + LLM fallback for filing text
7. **Implement issuer state machine** — offering lifecycle (FILED → AMENDED → EFFECTIVE → COMPLETED)
8. **Implement registration tracker** — shelf/ATM lifecycle with drawdown tracking
9. **Implement warrant inventory tracker** — issuances, exercises, expirations, adjustments
10. **Implement convertible tracker** — conversion terms, maturity, principal tracking

### Phase 3: Scoring & Historical Data
11. **Build risk scoring engine** — 5 sub-scores with configurable weights
12. **Implement score versioning** — consistent historical comparison
13. **Build historical backfill pipeline** — seed 2021-present from SEC `master.idx` + `submission.txt`
14. **Implement state materializer** — daily snapshot generation for `issuer_state`
15. **Add XBRL cash/burn parser** — 10-Q/10-K financial data extraction

### Phase 4: API & Integration
16. **Implement dilution rating endpoints** — current + historical (`as_of`)
17. **Implement offerings/registrations/warrants/convertibles endpoints**
18. **Add price feed integration** — for warrant moneyness calculation
19. **Update engine client** — consume new EQI endpoints
20. **Update strategy specs** — validate with new dilution data

### Phase 5: Polish & Operations
21. **Storage/retention policy** — cached filing text lifecycle
22. **Rate limiting & billing** — auth/billing enforcement
23. **Monitoring & alerting** — pipeline health, extraction accuracy
24. **Documentation** — API docs, integration guide, runbook

---

## 6. Risks & Blockers

| Risk | Severity | Mitigation |
|------|----------|------------|
| AskEdgar launches historical ratings first | High | Accelerate Phase 1-2; consider MVP with limited historical range |
| SEC EDGAR API changes or rate limits | Medium | Monitor SEC announcements; implement robust retry/backoff |
| Historical reconstruction accuracy | High | Validate against known events; build audit trail |
| Cross-repo coordination (engine, deploy, strategies) | Medium | Maintain ADR alignment; update contracts before implementation |
| LLM extraction cost at scale | Medium | Prioritize deterministic rules; use cheap models (GPT-4o-mini) |
| Data quality (amendments, supersessions) | High | Build amendment chain tracking; versioned state reconciliation |

---

## 7. Related Issues & PRs

### Existing
- **Issue #1** — [infra]: serve EQI from QuantifAI domain for Berlin migration (OPEN)
- **PR #3** — docs: add dilution intelligence design spec (OPEN, UNMERGED)

### Created (2026-04-26)
- **Issue #4** — [feat: implement immutable event store and stop in-place updates](http://gitea.quantifai.aimtheory.com/quantifai/eqi/issues/4)
- **Issue #5** — [feat: create dilution intelligence database schema](http://gitea.quantifai.aimtheory.com/quantifai/eqi/issues/5)
- **Issue #6** — [feat: build document extraction pipeline (deterministic + LLM fallback)](http://gitea.quantifai.aimtheory.com/quantifai/eqi/issues/6)
- **Issue #7** — [feat: implement issuer state machine for offering lifecycle tracking](http://gitea.quantifai.aimtheory.com/quantifai/eqi/issues/7)
- **Issue #8** — [feat: build risk scoring engine with 5 sub-scores and versioning](http://gitea.quantifai.aimtheory.com/quantifai/eqi/issues/8)
- **Issue #9** — [feat: implement historical backfill pipeline (2021-present)](http://gitea.quantifai.aimtheory.com/quantifai/eqi/issues/9)
- **Issue #10** — [docs: create formal OpenAPI schema for EQI API](http://gitea.quantifai.aimtheory.com/quantifai/eqi/issues/10)
- **Issue #11** — [feat: integrate price feed for warrant moneyness calculation](http://gitea.quantifai.aimtheory.com/quantifai/eqi/issues/11)
- **Issue #12** — [feat: add XBRL cash/burn parser for cash need sub-score](http://gitea.quantifai.aimtheory.com/quantifai/eqi/issues/12)
- **Issue #13** — [feat: add point-in-time query API (as_of parameter)](http://gitea.quantifai.aimtheory.com/quantifai/eqi/issues/13)
- **Issue #14** — [feat: update engine client to consume dilution intelligence endpoints](http://gitea.quantifai.aimtheory.com/quantifai/eqi/issues/14)
- **Issue #15** — [ops: define storage and retention policy for cached filing documents](http://gitea.quantifai.aimtheory.com/quantifai/eqi/issues/15)

---

## 8. References

### EQI Repo
- `README.md` — Service overview
- `docs/design.md` — Current architecture
- `docs/edgar-api-specs.md` — SEC EDGAR contract
- `docs/launch/` — Launch requirements
- `docs/dilution-intelligence-spec.md` — PR #3 target design

### Cross-Repo ADRs (quantifai-docs)
- ADR-0006 — Catalyst Data Provider Port
- ADR-0036 — Company Reference Data
- ADR-0043 — Two-Stage Scanner Architecture
- ADR-0044 — Filing Taxonomy Router
- ADR-0048 — FINRA Short Interest/FTD Provider (boundary)
- ADR-0064 — Catalyst Event Filter DSL Integration

### Contracts
- Catalyst Event Filter MVP v1
- Scanner Filing Infrastructure
- Short Interest/FTD Data Contract

### Strategy Specs
- Gap 424B3 Short Strategy
- 8K Material Change Strategy
- Intraday Capital Raise Strategy
- Open Spike Strategy

### Evidence
- quantifai-engine/docs/evidence/issue-212-eqi-restart-behavior.md

---

## 9. Next Actions

1. ✅ **Gap analysis captured** — this document is the canonical reference
2. ✅ **Issues #4-15 created** in EQI repo — all linked above
3. **Review and merge PR #3** (or iterate based on issues #4-15)
4. **Prioritize Phase 1 work** — start with issue #4 (immutable store) and issue #5 (schema)
5. **Coordinate with engine team** on ADR-0064/ADR-0036 updates for issue #14
6. **Set milestone** for Phase 1 completion (target: TBD)

---

## 10. How to Continue From Here

If sessions are lost or context is forgotten:
1. **Read this document** first: `EQI-Gap-Analysis-Finish-EQI.md` (local workspace)
2. **Check EQI repo issues** #1 and #4-15: http://gitea.quantifai.aimtheory.com/quantifai/eqi/issues
3. **Review PR #3** for the design spec: http://gitea.quantifai.aimtheory.com/quantifai/eqi/pulls/3
4. **Check cross-repo ADRs** in quantifai-docs for architectural constraints
5. **Priority order**: #4 → #5 → #6 → #7 → #8 → #9 → #13 → #10 → #11 → #12 → #14 → #15

---

*This document is the canonical reference for EQI completion work. Update it as issues are resolved and new gaps are discovered.*
