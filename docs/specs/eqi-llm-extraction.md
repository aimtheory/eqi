# Two-tier filing extraction (Kata msvs)

## Scope and evidence

Add an opt-in DeepInfra extraction fallback, independent of the chat provider.
Owner-approved design: Kata msvs comment 2117. Benchmark inputs are the 20 real
424B excerpts in `/tmp/eqi-model-benchmark.json`; the six-model summary is
`/tmp/eqi-model-benchmark-summary.txt`. Llama found gross proceeds in 12/20
filings versus zero for regex, but sometimes confused net with gross.
DeepSeek supplies the verification pass. These are measured coverage counts,
not precision/recall or a guarantee of correctness. The pair investigation in
`/tmp/eqi-wave-d-pair-analysis.txt` does not authorize store mutation or cutover.

No scoring changes, historical rescore, store writes, deployment, retention,
Parquet changes, or marker operations are part of this slice.

## Configuration

| Environment variable | Default |
| --- | --- |
| `EQI_LLM_EXTRACTION_ENABLED` | `false` |
| `EQI_DEEPINFRA_API_KEY` | empty |
| `EQI_LLM_TIER1_MODEL` | `meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo` |
| `EQI_LLM_TIER2_MODEL` | `deepseek-ai/DeepSeek-V3.2` |
| `EQI_LLM_MAX_TEXT_CHARS` | `5000` |

The enable flag uses the existing settings boolean convention. A blank key
disables requests. Chat settings (`EQI_AI_PROVIDER`, `EQI_OPENAI_MODEL`) do not
select extraction models or credentials. Enabling this flag does not enable
the filing-document extraction worker: existing `EQI_ENABLE_EXTRACTION` and
confidence routing still apply. High-confidence regex results remain unchanged.

## Processing contract

1. The pipeline runs deterministic extraction and validation as before. On low
   confidence, the default fallback receives the original filing text. Injected
   extractors keep their existing method contract.
2. Disabled extraction, a missing key, or empty text returns the existing
   regex result labeled `llm_fallback`, without network I/O.
3. Tier 1 sends at most the configured character count (non-positive means no
   request) to `https://api.deepinfra.com/v1/openai/chat/completions` with Bearer
   authentication, temperature zero, 512 output tokens, and a 30-second HTTP
   timeout. No automatic retries: a rate limit must not create a retry storm.
4. Parse only the seven benchmark fields. Require positive finite JSON numbers,
   integer shares, and a nonblank expiration string. Null means absent; unknown
   fields are ignored. Invalid JSON or invalid typed fields discard the response.
   A surrounding code fence or introductory prose is tolerated by parsing the
   enclosed JSON object, as seen in the benchmark; never evaluate expressions.
5. If Tier 1 returns `gross_proceeds`, send the exact same messages to Tier 2.
   Its positive gross value replaces Tier 1's gross. Ignore other Tier 2 fields.
   A failed or inconclusive verification discards the LLM enrichment and returns
   regex-only output. Tier 1 without gross needs no second request.
6. Fill only fields regex missed. Preserve existing regex facts on conflicts,
   including gross if regex already found it. Mark added facts `llm_tier1` or
   `llm_tier2`, with confidence 0.85, then run the existing validation layer to
   recompute confidence and flag inconsistent shares/price/proceeds.
7. HTTP failures, malformed provider envelopes, or unusable model output return
   regex-only output silently. Programming errors are not swallowed. Credentials
   and filing text are not logged. No real API requests run in tests.

## Benchmark prompt

System:

> You are extracting structured data from SEC filing excerpts. Look for offering terms. Output ONLY a JSON object with these optional fields if found: offering_shares (integer), offering_price (float), gross_proceeds (float), warrant_exercise_price (float), warrant_expiration (string), convertible_principal (float), convertible_conversion_price (float). Omit fields not found. Output only valid JSON.

User: `Extract offering terms from this SEC filing excerpt (form_type: {form_type}):`
followed by two newlines and the bounded text. Both tiers use this prompt.
Prompt prose is reviewed, not pinned by string assertions in tests.

## Acceptance

Mock the HTTP boundary and exercise the real pipeline. Cover seven-field merge,
regex precedence, Tier 2 disagreement, verifier failure, invalid/empty JSON,
invalid numeric types, disabled/missing credentials, model overrides, text limits,
and unchanged OpenAI chat routing. Run:

```sh
uv run python -m pytest tests/test_llm_extraction.py -v
uv run python -m pytest tests/ -x -q
uv run python -m ruff check src/eqi/extraction.py src/eqi/ai_openai.py src/eqi/config.py
```

The benchmark's estimated ~$15 backfill and ~$0.50/month ongoing costs are not a
production billing guarantee. Live enablement and historical rescoring remain
separate owner-coordinated work after this code is reviewed.
