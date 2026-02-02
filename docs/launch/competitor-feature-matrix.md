# Competitor Feature Matrix (DilutionTracker + AskEdgar)

This document is a clean-room feature comparison to guide EQI launch scope.

## Sources used

Public pages:
- DilutionTracker knowledge base: `https://knowledge.dilutiontracker.com/`
- AskEdgar marketing site: `https://askedgar.io/`

Logged-in DilutionTracker app (headless capture):
- Capture date: 2026-02-02
- Evidence (local only): `/tmp/dt_audit_20260202T033001Z` (screenshots + HTML + `api_calls.json`)
- Notable in-app areas observed:
  - New Filings (dilution-classified feed)
  - Completed Offerings (structured offering ledger)
  - Pending S-1s (pricing pipeline)
  - Reverse Split (upcoming/completed list)
  - Real-Time Notifications (email/SMS alert configuration)
  - Learn Dilution (education content)

## Summary

- **DilutionTracker** is a purpose-built dilution workstation: curated *equity* dilution signals, historical O/S, offering mechanics, reverse split awareness, and notifications.
- **AskEdgar** is an AI-first SEC assistant: Q&A + summaries over filings, plus alerts and a general “explain this filing” experience.
- **EQI** today is an API-first, deterministic filings/event store + company snapshot + (now) cached filing document text. To launch, EQI needs:
  - stable persistence,
  - a richer human view (still API-driven),
  - account/login + entitlements,
  - API keys and rate limits,
  - and (optionally) an AI “Ask” surface in a preview branch.

## DilutionTracker (in-app) feature inventory (observed)

Global / left-nav modules:
- **New Filings**: “New, Updated, and Amended Filings” with columns `Ticker`, `Company Name`, `Dilution Type`, `Dilution Name`, `Date Modified`.
- **Completed Offerings**: “Recently Completed Offerings” with columns `Ticker`, `Type`, `Method`, `Share Equivalent`, `Price`, `Warrants`, `Offering Amt`, `Bank`, `Investors`, `Date`.
- **Pending S-1s**: “Pending S-1 Offerings” with a pricing/status pipeline (includes underwriting + warrant coverage fields).
- **Reverse Split**: “Upcoming & Completed Reverse Splits” with `Symbol`, `Effective Date`, `Split Ratio`, `Current Float (m)`, `Status`.
- **Real-Time Notifications**: notification management UI with:
  - notification method (Email / SMS),
  - ticker coverage (All / DT / Custom),
  - multiple alert categories (offering PR, IPO/uplist PR, reverse split PR, etc.),
  - email verification + SMS setup.
- **Learn Dilution**: structured education content (articles/courses, e.g., SEC filing cheat sheet, ATM offerings, shelf offerings, warrants).

Per-ticker workstation (example: SMX page):
- **Top summary strip**: `Mkt Cap & EV`, `Float & OS`, `Est. Net Cash/Sh`, `Inst Own`, `SI` (short interest).
- **Risk badges** (with info tooltips): `Overall Risk`, `Offering Ability`, `Overhead Supply`, `Historical`, `Cash Need`.
- **Chart**: “Historical O/S & Potential Dilution” with a “Fully Diluted” bar and time series.
- **Tabs**: `Dilution`, `News`, `Holders`, `Filings`, `Financials`, plus external links (Finviz, Yahoo).

Observed DilutionTracker internal API endpoints (names only; clean-room reference):
- `/v1/getNewRelease` (New Filings)
- `/v1/getCompletedOfferings`
- `/v1/getSOne` (Pending S-1s)
- `/v1/getReverseSplit`
- `/v1/getNotificationSubscriptionSettings`
- Per-ticker metrics: `/v1/getCompanyProfile`, `/v1/getMarketData`, `/v1/getMarketCap`, `/v1/getFloat`, `/v1/getSharesOS`, `/v1/getCashPosition`, `/v1/getCashPerShare`, `/v1/getInstOwn`, `/v1/getShortInterest`

## Feature matrix

Legend for “EQI Plan”:
- **Staging**: safe to ship to staging/main (deterministic + non-AI)
- **Preview**: ship via PR preview first (AI features)

| Area | Feature | DilutionTracker | AskEdgar | EQI Today | EQI Plan | Notes |
|---|---|---:|---:|---:|---|---|
| Discovery | New filings feed | Yes | Yes | Yes (recent + stream) | Staging | EQI focuses on dilution-relevant forms; add optional wider forms later if needed. |
| Discovery | New filings: dilution classification (`Dilution Type`, `Dilution Name`) | Yes | ? | Partial (form only) | Staging | Clean-room: deterministic classifier using SEC form + text cues from cached filing docs. |
| Discovery | Hotlist / “symbols to watch” | Yes | Yes (screening) | Yes | Staging | Improve “interestingness” scoring using established trading heuristics; keep deterministic. |
| Data durability | Persistent history | Yes | Yes | **No (was pod-local)** | Staging | Implemented via PVC for now; cloud target should be Postgres. |
| Backfill | Seed data for new envs | Yes | Yes | Limited | Staging | Implemented: EDGAR daily-index backfill when store empty. |
| Company page | Company snapshot (name, ticker, HQ) | Yes | Yes | Yes | Staging | Already via submissions. |
| Capital structure | Shares outstanding + authorized | Yes | Yes | Yes | Staging | Already via companyfacts latest; filings list/headroom still needs enrichment for backfilled history. |
| Capital structure | Historical O/S chart | Yes | Sometimes | Partial | Staging | Add deterministic time-series extraction from companyfacts. |
| Capital structure | Float (public float / float proxy) | Yes | ? | No | Backlog | SEC-only is hard; likely needs a market data provider (or parse “public float” from 10-K/10-Q when present). |
| Offerings | Shelf / ATM / ELOC tracking | Yes | Sometimes | No | Staging (incremental) | Requires additional parsing and rules; start with detecting presence of common offering forms. |
| Offerings | Pending S-1 pipeline | Yes | ? | No | Staging (incremental) | State machine over S-1 / amendments / 424B* / EFFECT; include status + expected dilution fields when parseable. |
| Offerings | Completed offerings ledger | Yes | ? | No | Backlog | Needs state machine + extraction (price, shares, warrants, banks). Some fields may require non-SEC sources or heuristics. |
| Corporate actions | Reverse split tracking | Yes | ? | No | Backlog | Often derived from 8-K / corporate actions data; likely needs additional sources. |
| Alerts | Email/SMS alerts | Yes | Yes | No | Staging (phased) | Add watchlists + webhook/email first; SMS later. |
| Alerts | Alert categories (offering PR / IPO-uplist / reverse split) | Yes | ? | No | Backlog | Start with SEC-based categories; add PR/news-wire categories via separate provider later. |
| UX | Simple, human-first dashboard | Yes | Yes | Improving | Staging | Keep API console view, but default should “just work.” |
| UX | Ticker workstation: risk badges | Yes | ? | Partial (score only) | Staging | Show 4-6 named sub-scores with deterministic definitions + tooltips. |
| UX | Ticker workstation: per-ticker metrics strip (Mkt cap/EV, cash/sh, SI, inst own) | Yes | ? | Partial (shares) | Backlog | Non-SEC data likely required for Mkt cap, SI, inst own; EV needs balance sheet inputs. |
| AI | Filing summarization | No | Yes | No | Preview | Deterministic summarization is brittle; LLM helpful. Must not block trading execution. |
| AI | Q&A over filings (“Ask”) | No | Yes | No | Preview | Implement as optional on-demand model startup (RunPod) with “please wait” + retries. |
| Docs | Cached filing text available for humans + API | ? (implicit) | Yes | Yes | Staging | EQI now caches SEC submission text on-demand and via a rate-limited worker. |
| Auth | Accounts/login | Yes | Yes | No | Staging | Required for launch pricing. |
| Billing | Subscription + entitlements | Yes | Yes | No | Staging | Implement scaffold first; integrate Stripe next. |
| API | Paid API access | Yes (enterprise) | Yes | No auth | Staging | Implement API keys + per-plan quotas; keep safe defaults. |
| Growth | Referral / invite program | Yes ($ incentive) | ? | No | Backlog | Nice-to-have; not core to trading workflow. |
| Education | Learn Dilution content | Yes | Yes (blog) | No | Backlog | Nice-to-have; improves retention and reduces support load. Keep separate from core product. |

## Gap-driven launch roadmap (recommended)

Launch (deterministic, staging/main):
1) Persistence + backfill (done).
2) Shares enrichment for backfilled events (so Hotlist has headroom, not N/A).
3) New Filings classification (dilution type/name) + stronger deterministic score breakdown (risk badges).
4) Account/login + entitlements + API keys (scaffold, then Stripe).
5) Watchlists + alerts (webhook/email first).
6) Offerings pipeline v1: pending S-1 tracking (state machine) with limited, clearly-labeled extracted fields.
7) “Company page” expansion: O/S history chart + key dilution signals (derived from filings/doc text).

Preview (AI features):
1) Ask tab (Q&A) with mocked answers.
2) Optional on-demand model startup flow (RunPod) with “starting” status and retries.
3) Retrieval of filing text + citations (index links) for auditability.

## Clean-room implementation notes (what requires non-SEC data)

SEC-only (good fit for EQI):
- Filings recency, history, and text caching.
- Shares outstanding/authorized (companyfacts) and O/S history (companyfacts timeseries).
- Detecting offering-related filings and building a basic state machine (S-1/S-3/424B*/EFFECT, etc.).
- Extracting some numeric fields from filing text when the patterns are stable enough (must label confidence).

Likely requires non-SEC providers (or becomes “best-effort”):
- Live price / market cap / EV (needs prices + share count + balance sheet data).
- Institutional ownership % and short interest % (usually sourced from exchanges/third-party datasets).
- “Float” (public float) is inconsistently reported; may need specialized datasets or deep parsing.
