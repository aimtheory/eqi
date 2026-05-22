# Issue #132 small-model candidate-number classification eval

Issue: <https://gitea.quantifai.aimtheory.com/quantifai/eqi/issues/132>

## Purpose

Issue #130 proved the infrastructure path works but showed that free-form small
model extraction is too loose: the model invented target fields, sometimes cited
too much text, and triggered semantic traps. This issue changes the task shape.
The model now classifies deterministic source-number `candidate_id` values only;
the evaluator owns source spans, normalized values, and control-set scoring.

This remains research-only. Classifications are candidates for evaluation, not
canonical EQI facts and not dilution scores.

## Files

- Evaluator/prompt builder: `scripts/evaluate_small_model_candidate_classification.py`
- Focused tests: `tests/test_evaluate_small_model_candidate_classification.py`
- Report: `docs/issue-132-small-model-candidate-classification-eval.md`

## Method

The evaluator reads `docs/issue-126-extraction-packets.json` and turns each
packet `candidate_numbers` entry into a stable deterministic candidate ID:

```text
{packet_id}:n{start}-{end}:{kind}
```

Example:

```json
{
  "candidate_id": "0001437749-21-017306-p001:n176-186:number",
  "accession": "0001437749-21-017306",
  "packet_id": "0001437749-21-017306-p001",
  "raw": "14,524,566",
  "normalized": 14524566,
  "kind": "number",
  "start": 176,
  "end": 186,
  "source_document": "0001437749-21-017306-primary.txt"
}
```

The model output contract is classification-only:

```json
{
  "schema": "eqi.small_model_candidate_classifications.v1",
  "model": "openai/gpt-5.4-mini-fast",
  "classifications": [
    {
      "candidate_id": "0001437749-21-017306-p001:n176-186:number",
      "decision": "propose",
      "target_field": "offering.shares_offered",
      "confidence": 0.98,
      "rationale": "Share count in the offering headline."
    }
  ]
}
```

The model must not return raw values, normalized values, offsets, spans, or
canonical facts.

## Allowed target fields

- `offering.shares_offered`
- `offering.shares_offered_including_underwriter_option`
- `issuer.shares_outstanding_after_offering`
- `issuer.shares_outstanding`
- `offering.price_per_share`
- `offering.gross_proceeds`
- `convertible.underlying_shares`
- `registration_capacity.maximum_aggregate_offering_price`
- `warrant.underlying_shares`

Negative-control fields are intentionally not valid model targets. The model
should reject or omit merger/proxy traps rather than classify them into EQI
dilution fields.

## Reproduction

Build the prompt payload:

```bash
uv run python scripts/evaluate_small_model_candidate_classification.py \
  --prompt-output /path/to/eqi-132-candidate-classification-prompt.json
```

Score a saved classification artifact:

```bash
uv run python scripts/evaluate_small_model_candidate_classification.py \
  --model-output /path/to/model-classifications.json \
  --output /path/to/eval.json \
  --report /path/to/eval.md
```

## Small-model run

Prompt payload generated from committed issue #126 packets:

| Metric | Value |
| --- | ---: |
| Candidate universe | 1,291 |
| Prompt payload bytes | 1,006,156 |

Clean-env invocation was required so `opencode run` does not inherit Desktop
session variables:

```bash
env -u OPENCODE -u OPENCODE_PID -u OPENCODE_CLIENT \
  -u OPENCODE_SERVER_PASSWORD -u OPENCODE_SERVER_USERNAME \
  -u XDG_STATE_HOME -u __CFBundleIdentifier \
  opencode run 'Read the attached eqi.small_model_candidate_classification_prompt.v1 JSON ...' \
  --model openai/gpt-5.4-mini-fast \
  --dir /Users/ianrossi/quantifai_workspaces/worktrees/eqi-132-candidate-classification-eval \
  -f /var/folders/1f/r5bjcbkj3yg2dp6m86wm0kf40000gn/T/opencode/eqi-132-candidate-classification-prompt.json \
  --format json
```

The first run omitted the required top-level `schema`; the evaluator rejected it
with `unexpected classification schema None`, which is the intended fail-visible
behavior. A stricter rerun included the schema and was scored.

## Scored run summary

Artifacts are stored outside the repo under
`/var/folders/1f/r5bjcbkj3yg2dp6m86wm0kf40000gn/T/opencode/`:

- Model JSON: `eqi-132-mini-fast-classifications-run2.json`
- Eval JSON: `eqi-132-mini-fast-classification-eval-run2.json`
- Eval report: `eqi-132-mini-fast-classification-eval-run2.md`

| Metric | Value |
| --- | ---: |
| Model | `openai/gpt-5.4-mini-fast` |
| Input tokens | 40,474 |
| Output tokens | 258 |
| Candidate universe | 1,291 |
| Classification rows | 4 |
| Correct accepts | 1 / 9 |
| Missed accepts | 8 / 9 |
| Unknown candidate IDs | 1 |
| Invalid target fields | 0 |
| False positives on reject traps | 0 |
| Abstain-control failures | 0 |
| Unsupported classifications | 2 |
| Classification precision | 0.2500 |
| Accept recall | 0.1111 |
| Source grounding rate | 0.7500 |
| Abstention discipline | 1.0000 |
| Reject-trap discipline | 1.0000 |

The one correct accept was NRC `14,524,566` classified as
`offering.shares_offered`. The model also emitted one unknown candidate ID for
Smithfield and two unsupported Smithfield price-range classifications.

## Interpretation

Candidate-ID classification improved the failure mode: the model no longer
invented raw values or source spans, and reject/abstain discipline was clean in
the valid scored run. However, recall stayed low because the prompt exposed a
large 1,291-candidate universe and the model only classified four rows.

Next research should reduce the candidate universe before model classification,
for example by deterministic candidate prefilters per target family or by
per-accession/per-target micro-prompts. The small model should not receive a
thousand mostly irrelevant numbers at once.

## Guardrails preserved

- No `dilution_scores` mutation.
- No production rescoring.
- No call to `FilingsWatcher.recompute_dilution_score`.
- No `EQI_ENABLE_EXTRACTION` enablement.
- No canonical field or score writes.
- No fallback/default facts invented.
- Model outputs remain candidate classifications only.

## Verification so far

```bash
uv run --with pytest python -m pytest tests/test_evaluate_small_model_candidate_classification.py -q
# 10 passed

uv run --with pytest python -m pytest \
  tests/test_evaluate_small_model_candidate_classification.py \
  tests/test_evaluate_small_model_extraction.py \
  tests/test_build_extraction_packets.py \
  tests/test_build_extraction_control_set.py -q
# 28 passed

uv run python -m py_compile scripts/evaluate_small_model_candidate_classification.py
# passed

qf verify
# state: verified
# verified SHA recorded by qf receipts
```
