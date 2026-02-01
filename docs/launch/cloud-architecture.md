# Cloud Architecture (Kubernetes + ArgoCD)

This is the recommended target architecture to scale EQI in the cloud at reasonable cost.

## Principles

- **API-first**: UI is a consumer of the same API.
- **Deterministic core**: filing ingestion + scoring must be deterministic and auditable.
- **AI is optional and off the critical path**: never block deterministic trade execution on an LLM.
- **Polyglot persistence**: tables for truth (events, users), object storage for large text blobs, vectors for retrieval.
- **GitOps**: ArgoCD is the deployment source of truth.

## Proposed components

### 1) eqi-api (FastAPI)
Responsibilities:
- API endpoints (companies, filings, hotlist, streaming).
- Auth middleware (UI session + API keys) when enabled.
- Read paths should be fast and cache-friendly.

Scaling:
- Horizontally scalable stateless pods.
- Reads from shared DB/cache.

### 2) eqi-ingest (poller / worker)
Responsibilities:
- EDGAR watcher loop(s) and backfill jobs.
- Writes events to shared DB.
- Optionally writes normalized “filing text” blobs to object storage.

Scaling:
- Single active leader (to respect SEC fair access) with optional sharding if multiple egress IPs are used.

### 3) Database (shared truth)
Recommended:
- Managed Postgres (RDS / CloudSQL / AlloyDB) for:
  - filing events
  - user accounts + entitlements
  - API keys + usage counters

SQLite-on-PVC is fine for local/staging but not a cloud-scale target.

### 4) Cache / rate-limiting
Recommended:
- Redis (managed if available) for:
  - hotlist caching
  - shared rate limiting counters (per account)
  - ephemeral job state

### 5) Object storage (filing text)
Recommended:
- S3-compatible storage for:
  - raw filing text (from SEC)
  - extracted/cleaned text
  - embeddings datasets (if AI)

### 6) AI (optional; preview-first)
Two viable options:
- External API (OpenAI/Anthropic) behind strict cost controls.
- Self-hosted model on RunPod (on-demand):
  - start on first question
  - return “starting” + retry
  - shutdown on inactivity

In either case, the AI service is not required for core ingestion or alerts.

## Kubernetes / ArgoCD layout

Recommended Argo apps:
- `eqi-staging` (tracks `main` or `staging` branch)
- `eqi-prod` (tracks `release/*` tags or a protected `prod` branch)
- `eqi-pr-previews` ApplicationSet (already used)

Namespaces:
- `eqi-staging`
- `eqi-prod`
- `eqi-pr*` (generated)

## Networking

- Ingress (Traefik) terminates TLS.
- UI served from the same service as API initially (simple).
- Later: split UI static assets to a CDN if needed.

## Observability

Minimum viable:
- structured JSON logs
- request/latency metrics
- ingest loop metrics: poll latency, inserted count, error rate

Cloud target:
- Prometheus + Grafana (or managed equivalents)
- Alerting for ingest failures and abnormal API error rates

## Security

- No secrets in git; use External Secrets or sealed secrets.
- Lock down admin endpoints.
- Prefer managed auth early to avoid auth implementation mistakes.

