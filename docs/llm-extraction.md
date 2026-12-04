# LLM extraction (two-tier) and scoring recompute design

Two-tier LLM extraction replaces the regex-only pipeline's no-op fallback. It is off by default; with it off, extraction is unchanged.

- **Tier 1** (`meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo`) reads an offering-type filing and returns the seven known fields.
- **Tier 2** (`deepseek-ai/DeepSeek-V3.2`) checks `gross_proceeds` once, because Tier 1 sometimes reports the net figure.

Both run on DeepInfra through the OpenAI-compatible chat-completions endpoint in [ai_openai.py](../src/eqi/ai_openai.py). Environment variables are listed in the [README](README.md#configuration).

This covers the extraction wiring. The scoring recompute is a design only (last section), so the issuing Kata is not complete.

## Configuration

| Variable | Default | Notes |
|---|---|---|
| `EQI_EXTRACTION_LLM_ENABLED` | `false` | |
| `EQI_EXTRACTION_LLM_API_KEY` | empty | required when enabled |
| `EQI_EXTRACTION_LLM_BASE_URL` | `https://api.deepinfra.com/v1/openai` | |
| `EQI_EXTRACTION_LLM_MODEL` | `meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo` | Tier 1 |
| `EQI_EXTRACTION_LLM_VERIFY_MODEL` | `deepseek-ai/DeepSeek-V3.2` | Tier 2; empty disables it |
| `EQI_EXTRACTION_LLM_TIMEOUT_SECONDS` | `30` | per HTTP phase; must be a finite number above 0 |
| `EQI_EXTRACTION_LLM_MAX_ATTEMPTS` | `3` | Tier 1 attempts; must be at least 1 |
| `EQI_EXTRACTION_LLM_MAX_INPUT_CHARS` | `12000` | source characters sent to Tier 1; must be above 0 |

Enabling the LLM requires `EQI_ENABLE_EXTRACTION=true`, a key of non-empty printable ASCII without spaces, a model, and in-range numbers. `load_settings` raises `ValueError` naming the offending variable, so a pod with a missing secret or a bad limit fails at startup instead of running silently or without the model.

The doc worker only extracts when `EQI_ENABLE_EXTRACTION` is true. The backfill extraction step runs regardless. No staging manifest sets that flag: the overlay applied `patches/enable-extraction-llm.yaml` on 2026-12-04 and the owner had it removed the same day, pending a review of dilution scoring.

## Data flow

1. `fetch_and_cache_filing_document` and the backfill extraction step build the pipeline with `extraction_pipeline_for_settings`.
2. With the LLM off: regex, then the legacy no-op fallback. Nothing changes.
3. With the LLM on: the regex result is built, then `LLMExtractor` is always consulted. The regex confidence short-circuit is bypassed because the regex can be confidently wrong. Two consistent-looking false facts, a $1.00 par value read as the offering price and a $1,000 note denomination read as principal, score 0.80, above the 0.7 threshold.
4. The extractor returns the regex result untouched when the form is not `S-1*`, `S-3*`, `424B*`, `8-K*`, `F-1*` or `F-3*`, or when the text mentions no offering term (`has_extraction_anchor`).
5. Tier 1 input is the first 3,000 characters plus neighborhoods of offering terms: 500 characters either side, at most two hits per term, in document order, whole windows only, within the character budget. A hit that overlaps an existing window is dropped, not merged, so the 500 characters after a window are not read unless a later window covers them.
6. Tier 1 replies in JSON mode. Only the seven known fields are read. Numbers must be finite and positive, and `warrant_expiration` must be a non-empty string. A reply that is not a JSON object, cannot be decoded, is nested too deeply, or carries an unusable value is treated as unusable, field by field where possible.
7. Merge. A model value replaces the regex fact for that field. A model null keeps the regex fact, with one exception: when Tier 1 returns none of shares, price and gross proceeds (a priced field whose value cannot be used counts as not returned), the regex facts for those three are dropped. On a filing that states no price the model correctly returns nothing, and the regex's par value or shelf capacity would otherwise survive.
8. Tier 2 runs once, only when Tier 1 produced `gross_proceeds`. It reads a narrower window of 6,000 characters around proceeds terms. A number replaces the Tier 1 value (`llm_verified`, confidence 0.9). Nothing found sets the confidence to 0.5. A failed check leaves the value alone.
9. `ValidationLayer` cross-checks shares × price against gross proceeds. If the model broke a triple the regex found consistent, the regex triple is restored. This also keeps a consistent regex triple when the model abstains on all three.
10. The result is persisted with `update_filing_event_extracted_facts`, which writes a new `filing_events` version only when the JSON differs. The state machines and the dilution-score recompute then run as before.

## Method labels

`extraction_method` in `extracted_facts_json`:

| Label | Meaning |
|---|---|
| `deterministic` | No model was consulted: LLM off and regex confidence at or above the threshold, or LLM on and the filing gated out. |
| `llm_fallback` | LLM off and regex confidence below the threshold. Legacy label; no model was called. |
| `llm` | Tier 1 succeeded, whether or not it found anything. Also used when a model value was discarded to restore a consistent regex triple. |
| `llm_verified` | Tier 2 confirmed `gross_proceeds`, and that value is the one kept. |
| `llm_error` | Tier 1 failed after its attempts or returned an unusable reply. Regex facts kept. |

## Failure semantics

- Retry: HTTP 408, 429, 5xx and transport failures, backing off 1, 2, 4, then 8 seconds. Other 4xx responses and unusable replies fail on the first attempt.
- `LLMExtractor.extract` never raises on a model reply, a provider response or a configured setting. A failure keeps the regex facts, stamps `llm_error` and logs one warning with the HTTP status and the cause's type. The key is never logged and is excluded from the `repr` of both objects that hold it.
- Tier 2 is a single attempt.
- The timeout is per HTTP phase, not per request. With defaults a slow response can take longer than the roughly 123 s a filing needs in the worst case (3 × 30 s + 3 s, then 30 s). That is still below the 900 s stale-job requeue threshold. The retry loop does not watch the worker's stop event, so shutdown can wait that long.
- Calls are sequential inside the single doc worker. DeepInfra documents a limit of 200 concurrent requests per model, so there is no rate limiter.

## Cost and latency

Measured 2026-12-03 with the production prompts and windows on seven real filings:

| Tier | Prompt tokens per call | Completion tokens | Cost per call | Latency |
|---|---|---|---|---|
| Tier 1 | 1,228–3,416 | 57–76 | $0.000027–$0.000071 | 0.95–1.4 s |
| Tier 2 | 1,161–1,707 | 15 | $0.00031–$0.00045 | 0.65–0.74 s |

Estimate for a 65,000-filing backfill: Tier 1 about 65,000 × 2,000 tokens × $0.02 per million, so about $2.6. Tier 2 runs where Tier 1 finds gross proceeds. Treating that as 60% of filings gives about 39,000 × 1,400 tokens × $0.26 per million, about $14. The 60% figure comes from a benchmark of 20 bank structured-note filings, not equity offerings, so treat it as a placeholder. At about 1.5 s per filing that is roughly 27 hours sequentially.

## Window and prompt check (2026-12-03)

Seven filings from the 2026-12-02 EDGAR daily index, run through the production extractor with Tier 1 only: two prompts × three input budgets × two repeats. Results were identical across repeats.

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

Input budget: at 8,000 characters Fairmount's share count was lost; at 16,000 Callan's was lost, and Tier 1 tokens rose by 14–33% on the two filings whose windows grew.

Prompt: the earlier prompt reported Crescent's last reported sale price as the offering price, read Fairmount's "$75 million" as 75.0, reported a director option grant as a warrant, and returned a non-date warrant expiration. Rules for those four errors were added; none recurred. The only other change is that Callan's share count is now found at the default budget.

Limits: seven convenience-selected filings from one day.

## Gold-set check (2026-12-04)

A separate adjudicated set of 39 filings, with gold labels and texts kept outside this repository, was run through the production pipeline with both tiers. Strata: 7 priced equity offerings, 3 ATM or SEPA maximum-only filings, 7 filings with no priced terms, 1 straight-debt offering, 1 unscorable, 20 bank structured notes.

| | Priced gross / shares / price (of 7) | ATM maximum (of 3) | False price / gross on 7 no-terms filings | Model calls on the 20 notes |
|---|---|---|---|---|
| Before the priced-abstention rule | 7 / 7 / 7 | 1 | 2 / 2 | 19 |
| As shipped | 7 / 7 / 7 | 0 | 0 / 0 | 19 |
| Dropping the Tier 1 value when Tier 2 finds nothing | 6 / 6 / 6 | 0 | 0 / 0 | 19 |

What this showed:

- All four false prices and gross values that remained were regex facts surviving a correct model abstention. The rule in step 7 removes them with no loss on priced filings. Its cost is the ATM maximum on one filing, which the regex had found.
- Dropping the Tier 1 value when Tier 2 finds nothing was proposed from an earlier run. On this branch it loses a true positive on a priced filing and removes nothing, because Tier 2 was not silent where the false values were.
- The straight-debt gross and the ATM maximums are not reported: the model abstains on them.
- Two notes keep a regex `convertible_principal` of 1000, a note denomination. The model abstains, and the override covers priced fields only, because on one ATM filing the regex's convertible terms look right where the model abstains.
- 19 model calls are spent on the 20 notes. A deterministic instrument gate would have skipped all 20 with no false gate on the 39 filings. It is not implemented here; it needs its own decision.

## Rollout

1. Resolve the blockers below.
2. Create secret `eqi-extraction-llm` with key `EQI_EXTRACTION_LLM_API_KEY` in namespace `eqi`.
3. Add `patches/enable-extraction-llm.yaml` to `k8s/overlays/staging/kustomization.yaml`. It sets both `EQI_ENABLE_EXTRACTION` and `EQI_EXTRACTION_LLM_ENABLED`, reads the key from the secret, and pins the two models.

## Blockers before enabling in staging

Items 1 and 2 were resolved on 2026-12-04: both windows key on the filing date, and the patch can be applied. It was applied and then removed the same day at the owner's direction while the scoring design is reviewed, so staging extracts nothing. Items 3 and 4 remain.

1. `score_dilution_pct` filters offerings on the row's `created_at`, not the filing date. Historical repair creates rows now, so backfilled 2021–2025 offerings count as issued in the last 24 months as soon as `shares_offered` is populated.
2. No staging manifest sets `EQI_ENABLE_EXTRACTION`, which the doc worker needs. The patch sets it. Opting in also sends model calls from the backfill step, which extracts regardless.
3. A model outage leaves rows stamped `llm_error`. Nothing re-extracts them until the recompute job below exists.
4. A resale prospectus yields the terms of the placement it resells, so the same shares may be counted twice.

## Known limits

- A model null keeps the regex fact for the four non-priced fields, including regex false positives: Fairmount's `warrant_exercise_price` 10.0 (a director's option) and Marex's `convertible_principal` 1000 (a note denomination).
- "purchase price of $0.574 per share" is not read as the offering price. Accepting "purchase price" was not added because it would invite merger-consideration false positives.
- A resale prospectus yields the terms of the placement it resells. Whether a resale counts as a dilution event is an owner decision.
- Only the primary document is read. 8-K exhibits such as press releases are not.
- The doc worker passes an offering to its offering state machine only for `S-1`, `S-1/A`, `RW`, `424B1`, `424B3`, `424B4`, `424B5` and `8-K`. Facts it extracts from any other form, including `F-1`, `F-3` and `424B2`, never create or update an offering row. Warrant and convertible facts still reach those state machines, which have no form gate.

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
2. **Bounded Job.** Model it on the historical-repair Job. It iterates stale filings that have a ready cached document, re-extracts through `extraction_pipeline_for_settings`, and persists through `update_filing_event_extracted_facts`. Unchanged facts create no version. `llm_error` rows are retried on the next run. The job needs a per-run cap and a spend guard: the admin endpoints are reachable without authentication while `EQI_API_AUTH_ENABLED` is unset.
3. **State refresh.** The state machines need a re-extraction path that updates the numeric columns of the existing offering and registration rows for that accession, or supersedes them with corrected rows. This does not exist; without it a recompute changes only the audit JSON.
4. **Score only what changed.** Call `compute_dilution_rating` for the issuers whose facts changed and no others, because each call appends a version.
