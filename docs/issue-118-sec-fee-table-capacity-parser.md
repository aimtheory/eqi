# Issue #118 SEC fee-table aggregate capacity parser

## Evidence baseline

- Parent: https://gitea.quantifai.aimtheory.com/quantifai/eqi/issues/65
- Follows: https://gitea.quantifai.aimtheory.com/quantifai/eqi/issues/116
- #116 verified SHA: `1486077af89309c6329eb69525ca507dff485b3e`
- #116 deploy commit: `bf7dfa6883740a953732b9248c9d8f7ed71efaad`
- Post-#116 benchmark artifact:
  `/app/.eqi-data/scoring-readiness/20260521-122700/real-cohort-extraction-benchmark-issue116-no-promotion-20260521-122700.json`
- Post-#116 artifact SHA256:
  `a7a23cd6c38aa20f5978705d405fd3624bd1a7c06100daf971b479553392f156`

Issue #116 proved the prior table-section review candidates were not safe
canonical hydration wins: the table parser could capture a per-unit price, par
value, or excluded-share footnote instead of true registration capacity.

## Parser decision

Issue #118 narrows the parser to explicit Securities Act fee-table aggregate
capacity labels:

- `Maximum Aggregate Offering Price`
- `Proposed Maximum Aggregate Offering Price`
- `Maximum Aggregate Offering Amount`

When a reconstructed table exposes columns, the parser uses the value aligned to
the aggregate offering column. When only flattened text is available, it requires
the fee-table title and explicit aggregate label before considering dollar
values, then rejects unsafe component/offset rows.

The parser remains fail-closed for contexts that are not registration-capacity
evidence, including merger/proxy transaction valuation, par-value titles,
per-unit prices, fee-offset rows, and securities included as part of units with
no separate fee.

## Guardrails preserved

- No canonical table writes from the benchmark path.
- No production rescoring.
- No `dilution_scores` mutation.
- No `FilingsWatcher.recompute_dilution_score` call.
- No `EQI_ENABLE_EXTRACTION` change.
- No offering-terms table-section promotion.
- No model dependency added.

## Verification targets

- Focused parser fixtures for true aggregate capacity rows:
  - per-unit `$27.00` must not win over `$1,080,540,000` aggregate capacity.
  - par-value titles must not win over the aggregate offering column.
  - component rows included as part of units must not create duplicate capacity.
- Negative controls:
  - merger/proxy contexts stay review-only.
  - excluded-share footnotes remain rejected.
- Berlin read-only benchmark must report artifact path, SHA256, and
  `hybrid_decision` delta against the post-#116 no-promotion artifact.
