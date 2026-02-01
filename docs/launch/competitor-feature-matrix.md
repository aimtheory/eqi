# Competitor Feature Matrix (DilutionTracker + AskEdgar)

This document is a clean-room feature comparison to guide EQI launch scope.

## Sources used (public pages)
- DilutionTracker knowledge base: `https://knowledge.dilutiontracker.com/`
- AskEdgar marketing site: `https://askedgar.io/`

## Summary

- **DilutionTracker** is a purpose-built dilution workstation: curated *equity* dilution signals, historical O/S, offering mechanics, reverse split awareness, and notifications.
- **AskEdgar** is an AI-first SEC assistant: Q&A + summaries over filings, plus alerts and a general “explain this filing” experience.
- **EQI** today is an API-first, deterministic filings/event store + company snapshot. To launch, EQI needs:
  - stable persistence,
  - a richer human view (still API-driven),
  - account/login + entitlements,
  - API keys and rate limits,
  - and (optionally) an AI “Ask” surface in a preview branch.

## Feature matrix

Legend for “EQI Plan”:
- **Staging**: safe to ship to staging/main (deterministic + non-AI)
- **Preview**: ship via PR preview first (AI features)

| Area | Feature | DilutionTracker | AskEdgar | EQI Today | EQI Plan | Notes |
|---|---|---:|---:|---:|---|---|
| Discovery | New filings feed | Yes | Yes | Yes (recent + stream) | Staging | EQI focuses on dilution-relevant forms; add optional wider forms later if needed. |
| Discovery | Hotlist / “symbols to watch” | Yes | Yes (screening) | Yes | Staging | Improve “interestingness” scoring using established trading heuristics; keep deterministic. |
| Data durability | Persistent history | Yes | Yes | **No (was pod-local)** | Staging | Implemented via PVC for now; cloud target should be Postgres. |
| Backfill | Seed data for new envs | Yes | Yes | Limited | Staging | Implemented: EDGAR daily-index backfill when store empty. |
| Company page | Company snapshot (name, ticker, HQ) | Yes | Yes | Yes | Staging | Already via submissions. |
| Capital structure | Shares outstanding + authorized | Yes | Yes | Yes | Staging | Already via companyfacts latest; filings list/headroom still needs enrichment for backfilled history. |
| Capital structure | Historical O/S chart | Yes | Sometimes | Partial | Staging | Add deterministic time-series extraction from companyfacts. |
| Offerings | Shelf / ATM / ELOC tracking | Yes | Sometimes | No | Staging (incremental) | Requires additional parsing and rules; start with detecting presence of common offering forms. |
| Offerings | “Completed offerings” | Yes | ? | No | Backlog | Needs state machine over S-1/S-3/EFFECT/424B* and pricing assumptions. |
| Corporate actions | Reverse split tracking | Yes | ? | No | Backlog | Often derived from 8-K / corporate actions data; likely needs additional sources. |
| Alerts | Email/SMS alerts | Yes | Yes | No | Staging (phased) | Add watchlists + webhook/email first; SMS later. |
| UX | Simple, human-first dashboard | Yes | Yes | Improving | Staging | Keep API console view, but default should “just work.” |
| AI | Filing summarization | No | Yes | No | Preview | Deterministic summarization is brittle; LLM helpful. Must not block trading execution. |
| AI | Q&A over filings (“Ask”) | No | Yes | No | Preview | Implement as optional on-demand model startup (RunPod) with “please wait” + retries. |
| Auth | Accounts/login | Yes | Yes | No | Staging | Required for launch pricing. |
| Billing | Subscription + entitlements | Yes | Yes | No | Staging | Implement scaffold first; integrate Stripe next. |
| API | Paid API access | Yes (enterprise) | Yes | No auth | Staging | Implement API keys + per-plan quotas; keep safe defaults. |

## Gap-driven launch roadmap (recommended)

Launch (deterministic, staging/main):
1) Persistence + backfill (done).
2) Shares enrichment for backfilled events (so Hotlist has headroom, not N/A).
3) Account/login + entitlements + API keys (scaffold, then Stripe).
4) Watchlists + alerts (email/webhook first).
5) “Company page” expansion: O/S history chart + key dilution signals.

Preview (AI features):
1) Ask tab (Q&A) with mocked answers.
2) Optional on-demand model startup flow (RunPod) with “starting” status and retries.
3) Retrieval of filing text + citations (index links) for auditability.

