# Issue #130 small-model control-set extraction eval

Issue: <https://gitea.quantifai.aimtheory.com/quantifai/eqi/issues/130>

## Purpose

This issue adds the offline evaluation harness for the next EQI dilution-scoring
research step: feed deterministic issue #126 filing packets to a small model,
collect structured source-cited candidate facts, and score those candidates
against the adjudicated issue #128 control set.

This is **not** production scoring. Model output remains candidate-only; the
deterministic evaluator and later human validation decide acceptance.

## Files

- Evaluator/prompt builder: `scripts/evaluate_small_model_extraction.py`
- Focused tests: `tests/test_evaluate_small_model_extraction.py`
- Report: `docs/issue-130-small-model-control-set-eval.md`

## Candidate output contract

The scorer expects JSON with schema `eqi.small_model_extraction_candidates.v1`:

```json
{
  "schema": "eqi.small_model_extraction_candidates.v1",
  "model": "openai/gpt-5.4-mini-fast",
  "usage": {
    "input_tokens": 0,
    "output_tokens": 0,
    "runtime_ms": 0,
    "cost_usd": 0
  },
  "candidates": [
    {
      "accession": "0000000000-00-000000",
      "target_field": "offering.shares_offered",
      "decision": "propose",
      "raw_value": "1,000,000",
      "normalized": {"kind": "integer", "value": 1000000, "unit": "shares"},
      "citation": {
        "packet_id": "0000000000-00-000000-p001",
        "start": 123,
        "end": 132,
        "text": "1,000,000",
        "source_document": "0000000000-00-000000-primary.txt"
      },
      "confidence": 0.9,
      "rationale": "exact packet span"
    }
  ]
}
```

Abstentions are explicit candidate rows with `decision: "abstain"`, accession,
target field, confidence, and rationale. Omission also preserves abstention for
fields where the control set has no accepted source-backed fact.

## Scoring categories

The evaluator reports these categories separately:

- `correct_accepts`: accepted controls matched by accession, target field,
  normalized value, and exact packet/source span.
- `missed_accepts`: accepted controls not matched by a valid candidate.
- `false_positives_on_reject_traps`: model proposals that match adjudicated
  reject/trap values such as merger exchange ratios or assumed midpoint prices.
- `failure_to_abstain_on_abstain_controls`: proposals for fields that the
  control set says must abstain for the cited primary text.
- `unsupported_values`: proposals that do not match any accept/reject/abstain
  control surface.
- `valid_citations` and `unsupported_citations`: source-grounding checks against
  deterministic packet IDs and absolute source offsets.

The report renderer groups these into extraction quality, citation/source
grounding quality, abstention discipline, and suitability for dilution scoring
inputs.

## Reproduction

Build a ground-truth-free prompt payload from committed packet/control artifacts:

```bash
uv run python scripts/evaluate_small_model_extraction.py \
  --prompt-output /path/to/eqi-130-small-model-prompt.json
```

Score a saved small-model candidate JSON artifact:

```bash
uv run python scripts/evaluate_small_model_extraction.py \
  --model-output /path/to/small-model-candidates.json \
  --output docs/issue-130-small-model-control-set-eval.json \
  --report docs/issue-130-small-model-control-set-eval.md
```

The script intentionally errors if no `--model-output` and no `--prompt-output`
are supplied. It also errors on malformed packet, control, or candidate JSON.

## Small-model invocation status

The prompt payload was generated successfully from the committed artifacts:

```bash
uv run python scripts/evaluate_small_model_extraction.py \
  --prompt-output /var/folders/1f/r5bjcbkj3yg2dp6m86wm0kf40000gn/T/opencode/eqi-130-small-model-prompt.json
# success; prompt payload size: 477,099 bytes
```

Automated `opencode run` invocation of `openai/gpt-5.4-mini-fast` is currently
blocked in this environment with the same failure mode recorded during issue
#122:

```bash
opencode run "Read the attached eqi.small_model_extraction_prompt.v1 JSON ..." \
  --model openai/gpt-5.4-mini-fast \
  --dir /Users/ianrossi/quantifai_workspaces/worktrees/eqi-130-small-model-control-set-eval \
  -f /var/folders/1f/r5bjcbkj3yg2dp6m86wm0kf40000gn/T/opencode/eqi-130-small-model-prompt.json
# Error: Session not found
```

No fallback model output was fabricated. The next run should use an invocation
path that can reliably export the model response as JSON, then feed that JSON
to `scripts/evaluate_small_model_extraction.py --model-output`.

## Guardrails preserved

- No `dilution_scores` mutation.
- No production rescoring.
- No call to `FilingsWatcher.recompute_dilution_score`.
- No `EQI_ENABLE_EXTRACTION` enablement.
- No canonical field or score writes.
- No fallback/default facts invented when the model invocation failed.
- Model outputs, once available, remain proposed candidates only.

## Verification so far

```bash
uv run --with pytest python -m pytest tests/test_evaluate_small_model_extraction.py -q
# 8 passed

uv run --with pytest python -m pytest \
  tests/test_evaluate_small_model_extraction.py \
  tests/test_build_extraction_packets.py \
  tests/test_build_extraction_control_set.py -q
# 18 passed

qf verify
# state: verified
# verified_sha: 6524c096b4e2ac30b519fdf1b08b036d120b0a2d
```
