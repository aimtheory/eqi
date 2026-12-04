# LLM extraction (two-tier) and scoring recompute design

Two-tier LLM extraction replaces the regex-only pipeline's no-op fallback. It is off by default; with it off, extraction is unchanged.

- **Tier 1** (`meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo`) reads an offering-type filing and returns the seven known fields.
- **Tier 2** (`deepseek-ai/DeepSeek-V3.2`) checks `gross_proceeds` once, because Tier 1 sometimes reports the net figure.

Both run on DeepInfra through the OpenAI-compatible chat-completions endpoint in [ai_openai.py](../src/eqi/ai_openai.py). Environment variables are listed in the [README](README.md#configuration).

## Configuration

| Variable | Default | Notes |
|---|---|---|
| `EQI_EXTRACTION_LLM_ENABLED` | `false` | |
| `EQI_EXTRACTION_LLM_API_KEY` | empty | required when enabled |
| `EQI_EXTRACTION_LLM_BASE_URL` | `https://api.deepinfra.com/v1/openai` | |
| `EQI_EXTRACTION_LLM_MODEL` | `meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo` | Tier 1 |
| `EQI_EXTRACTION_LLM_VERIFY_MODEL` | `deepseek-ai/DeepSeek-V3.2` | Tier 2; empty disables it |
| `EQI_EXTRACTION_LLM_TIMEOUT_SECONDS` | `30` | per HTTP attempt |
| `EQI_EXTRACTION_LLM_MAX_ATTEMPTS` | `3` | Tier 1 attempts |
| `EQI_EXTRACTION_LLM_MAX_INPUT_CHARS` | `12000` | source characters sent to Tier 1 |

Enabling the LLM requires `EQI_ENABLE_EXTRACTION=true`, a key and a model. `load_settings` raises `ValueError` naming the missing variable, so a pod without the secret fails at startup instead of running silently without the model.

The doc worker only extracts when `EQI_ENABLE_EXTRACTION` is true. The backfill extraction step runs regardless. No staging manifest sets that flag today.

## Data flow

1. `fetch_and_cache_filing_document` and the backfill extraction step build the pipeline with `extraction_pipeline_for_settings`.
2. With the LLM off: regex, then the legacy no-op fallback. Nothing changes.
3. With the LLM on: the regex result is built, then `LLMExtractor` is always consulted. The regex confidence short-circuit is bypassed because the regex can be confidently wrong. Two consistent-looking false facts, a $1.00 par value read as the offering price and a $1,000 note denomination read as principal, score 0.80, above the 0.7 threshold.
4. The extractor returns the regex result untouched when the form is not `S-1*`, `S-3*`, `424B*` or `8-K*`, or when the text mentions no offering term (`has_extraction_anchor`).
5. Tier 1 input is the first 3,000 characters plus neighborhoods of offering terms: 500 characters either side, at most two hits per term, in document order, whole windows only, within the character budget.
6. Tier 1 replies in JSON mode. Only the seven known fields are read. Numbers must be finite and positive, and `warrant_expiration` must be a non-empty string. A model value replaces the regex fact for that field. A model null keeps the regex fact.
7. `ValidationLayer` cross-checks shares × price against gross proceeds. If the model broke a triple the regex found consistent, the regex triple is restored.
8. Tier 2 runs once, only when Tier 1 produced `gross_proceeds`. It reads a narrower window of 6,000 characters around proceeds terms. A number replaces the Tier 1 value (`llm_verified`, confidence 0.9). Nothing found halves the confidence (0.5). A failed check leaves the value alone.
9. The result is persisted with `update_filing_event_extracted_facts`, which writes a new `filing_events` version only when the JSON differs. The state machines and the dilution-score recompute then run as before.

## Method labels

`extraction_method` in `extracted_facts_json`:

| Label | Meaning |
|---|---|
| `deterministic` | No model was consulted: LLM off and regex confidence at or above the threshold, or LLM on and the filing gated out. |
| `llm_fallback` | LLM off and regex confidence below the threshold. Legacy label; no model was called. |
| `llm` | Tier 1 succeeded, whether or not it found anything. |
| `llm_verified` | Tier 2 confirmed `gross_proceeds`. |
| `llm_error` | Tier 1 failed after its attempts or returned unusable output. Regex facts kept. |

## Failure semantics

- Retry: HTTP 429, 5xx and transport failures, backing off 1, 2, 4, then 8 seconds. HTTP 400, 401, 403, 404 and malformed output fail on the first attempt.
- `LLMExtractor.extract` never raises. A failure keeps the regex facts, stamps `llm_error` and logs one warning with the HTTP status. The key is never logged.
- Tier 2 is a single attempt.
- The worst case per filing with defaults is about 123 s (3 × 30 s + 3 s, then 30 s), below the 900 s stale-job requeue threshold.
- Calls are sequential inside the single doc worker. DeepInfra documents a limit of 200 concurrent requests per model, so there is no rate limiter.

## Cost and latency

Measured 2026-12-03 with the production prompts and windows on seven real filings (see below):

| Tier | Prompt tokens per call | Completion tokens | Cost per call | Latency |
|---|---|---|---|---|
| Tier 1 | 1,228–3,416 | 57–76 | $0.000027–$0.000071 | 0.95–1.4 s |
| Tier 2 | 1,161–1,707 | 15 | $0.00031–$0.00045 | 0.65–0.74 s |

Estimate for a 65,000-filing backfill: Tier 1 about 65,000 × 2,000 tokens × $0.02 per million, so about $2.6. Tier 2 runs where Tier 1 finds gross proceeds, 12 of 20 filings in the earlier six-model benchmark, so about 39,000 × 1,400 tokens × $0.26 per million, about $14. At about 1.5 s per filing that is roughly 27 hours sequentially.

## Live check (2026-12-03)

Seven filings from the 2026-12-02 EDGAR daily index, run through the production extractor (real prompts, windows, parser and merge) with Tier 1 only: two prompt versions × three input budgets × two repeats. Results were identical across repeats.

With the current prompt at the default budget:

| Filing | Kind | What the text says | Model fields |
|---|---|---|---|
| Reed's 424B3 | resale prospectus | 17,421,602 shares at $0.574 in an earlier private placement, about $10.0M gross | shares ✓, gross proceeds ✓; price missed |
| Crescent Biopharma 424B5 | preliminary supplement, pricing blank | pre-funded warrants at $0.001 | warrant exercise price ✓; no price, no gross |
| Fairmount Biotech S-1 | SPAC IPO | 7,500,000 shares at $10.00, $75.0M gross, no warrants | shares ✓, price ✓, gross proceeds ✓ |
| Callan JMB S-1 | ELOC resale | up to 8,000,000 shares at a variable price | shares ✓ |
| Nordicus 8-K | Reg FD, no offering | | abstained |
| Big Sky 8-K | Reg FD, no offering | | no model call |
| Marex 424B2 | structured note | $1,000 per note | abstained |

Tier 2 confirmed the Reed's and Fairmount gross-proceeds values. End to end through the shipped transport, both tiers took 3.0 s and 2.5 s.

Input budget: at 8,000 characters Fairmount's share count was lost; at 16,000 Callan's was lost, and Tier 1 tokens rose by 14–33% on the two filings whose windows grew.

Prompt: the earlier prompt reported Crescent's last reported sale price as the offering price, read Fairmount's "$75 million" as 75.0, reported a director option grant as a warrant, and returned a non-date warrant expiration. Rules for those four errors were added; none recurred. The only other change is that Callan's share count is now found at the default budget.

Limits of this check: seven convenience-selected filings from one day. Known gaps:

- A model null keeps the regex fact, including regex false positives: Fairmount's `warrant_exercise_price` 10.0 (a director's option) and Marex's `convertible_principal` 1000 (a note denomination).
- "purchase price of $0.574 per share" is not read as the offering price. Accepting "purchase price" was not added because it would invite merger-consideration false positives.
- A resale prospectus yields the terms of the placement it resells. Whether a resale counts as a dilution event is an owner decision.
- Only the primary document is read. 8-K exhibits such as press releases are not.

## Rollout

1. Resolve the blockers below.
2. Create secret `eqi-extraction-llm` with key `EQI_EXTRACTION_LLM_API_KEY` in namespace `eqi`.
3. Add `patches/enable-extraction-llm.yaml` to `k8s/overlays/staging/kustomization.yaml`. It sets both `EQI_ENABLE_EXTRACTION` and `EQI_EXTRACTION_LLM_ENABLED` and reads the key from the secret.

## Blockers before enabling in staging

1. `score_dilution_pct` filters offerings on the row's `created_at`, not the filing date. Historical repair creates rows now, so backfilled 2021–2025 offerings count as issued in the last 24 months as soon as `shares_offered` is populated. In the earlier 20-filing benchmark the regex populated it in 0 of 20 filings and Tier 1 in 11 of 20.
2. A model outage leaves rows stamped `llm_error`. Nothing re-extracts them until the recompute job below exists.
3. A resale filing can describe a placement already recorded from its own filing, so the same shares may be counted twice.

## Scoring recompute trigger (design, not implemented)

Owner requirement: once extraction improves, existing dilution scores are recomputed, not carried as-is.

What blocks it today:

- The backfill extraction step only runs when `extracted_facts_json` is empty, and every processed filing already has a non-empty blob. Nothing is ever re-extracted.
- Changed facts create a new `filing_events` version; identical facts create none.
- `OfferingStateMachine.process_filing` and its registration counterpart write the numeric columns only on insert. Reprocessing a known accession updates the audit JSON and the status, so better facts never reach the tables scoring reads.
- `compute_dilution_rating` always appends a score version; there is no "already scored" check. Scoring never reads fact confidence.
- `tests/test_scoring_detangled.py` pins that scoring must not write filing-event versions.

Design:

1. **Staleness key.** A filing is stale when its form passes the LLM gate and its method is not one the current pipeline would produce: today `llm_fallback` and `llm_error`. Gated-out filings are stamped `deterministic`, the same label a high-confidence regex result gets with the LLM off, so the job cannot tell them apart. Before the job is built, give gated-out filings their own stamp or give the job a durable checkpoint.
2. **Bounded Job.** Model it on the historical-repair Job. It iterates stale filings that have a ready cached document, re-extracts through `extraction_pipeline_for_settings`, and persists through `update_filing_event_extracted_facts`. Unchanged facts create no version. `llm_error` rows are retried on the next run.
3. **State refresh.** The state machines need a re-extraction path that updates the numeric columns of the existing offering and registration rows for that accession, or supersedes them with corrected rows. This does not exist; without it a recompute changes only the audit JSON.
4. **Score only what changed.** Call `compute_dilution_rating` for the issuers whose facts changed and no others, because each call appends a version.
