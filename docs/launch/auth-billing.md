# Auth + Billing (Launch Plan)

This document describes the recommended auth + pricing approach for EQI.

## Pricing model

We want two levers:
1) **UI subscription** (monthly) – access to the human dashboard.
2) **API add-on** (monthly) – access to programmatic endpoints + higher quotas.

Recommended initial tiers (example; final numbers are a product decision):
- **UI Basic**: dashboard access, limited watchlists/alerts.
- **UI Pro**: dashboard + higher limits, export, faster refresh.
- **API Add-on**: API keys, higher request limits, streaming access, bulk endpoints.

## Entitlements model (what to enforce)

Account-level entitlements (deterministic and auditable):
- `ui_access`: boolean
- `api_access`: boolean
- `api_rps_limit`: numeric (per account)
- `api_monthly_quota`: numeric (per account)
- `watchlist_limit`: numeric
- `alert_channels`: {email, webhook, sms}

Principle: **Entitlements are data**, not code paths.

## Auth providers to integrate (recommendation)

Target customers (day traders + prop traders + quant/dev users) typically have:
- Google accounts
- Apple devices (iOS)
- Some portion are in Discord communities
- Some dev/pro teams use GitHub

Recommended staged rollout:
1) **Email/password** (baseline; required even if OAuth exists for account recovery).
2) **Google OAuth** (highest adoption, lowest friction).
3) **Apple Sign In** (strong for mobile-first users; required if we ship iOS later).
4) Optional later:
   - **Discord** (community-first)
   - **GitHub** (developer-first API users)
   - **Microsoft/Azure AD / Okta** (B2B / enterprise)

## Implementation options

### Option A: Managed identity provider (fastest)
Use a managed provider (e.g., Auth0/Clerk/WorkOS) + OIDC.
- Pros: fastest time-to-launch, fewer security footguns, good OAuth UX.
- Cons: vendor cost, dependency, less control.

### Option B: Self-hosted identity (most control)
Self-host (Keycloak / Authentik / Ory).
- Pros: full control, single platform bill.
- Cons: more ops, more moving parts, harder to get right quickly.

Recommended: **Start with managed IdP**, keep interfaces abstract so we can migrate later.

## Billing provider (recommendation)

Use **Stripe** subscriptions:
- Checkout session → customer + subscription created
- Webhooks → update entitlements state (authoritative)
- “UI subscription” and “API add-on” as separate products/prices

## Enforcement points

- **UI**: require a logged-in session; redirect to `/login` when auth enabled.
- **API**:
  - require `X-EQI-API-Key` (or `Authorization: Bearer`) when API auth enabled,
  - enforce per-account RPS/quota,
  - keep a “public mode” flag for internal development environments.

## Rollout strategy

1) Ship auth scaffolding disabled by default.
2) Enable on staging with a single test account (manual entitlements).
3) Add Stripe in test mode; validate webhook-driven entitlements.
4) Launch: enable in production + migrate early users.

