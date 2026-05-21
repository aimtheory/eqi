# EQI lightweight extraction research spike (#108)

## Context

The 250-CIK scoring-readiness work is currently at 91/250 score-ready after
issue #106. Remaining blockers are still dominated by missing canonical inputs:

- `registration_capacity_missing=117`
- `offering_terms_missing=53`
- `warrant_underlying_missing=11`
- `cash_need_inputs_missing=3`
- `shares_outstanding_missing=2`

The existing readiness-moving path is deterministic parsing in
`src/eqi/financing_terms_hydration.py`, followed by canonical input hydration
and non-mutating `src/eqi/scoring_shadow.py` checks. The key parser entry points
are:

- `FinancingTermsExtractor.extract_offering_terms()`
- `FinancingTermsExtractor.extract_registration_capacity()`
- `FinancingTermsExtractor.extract_warrant_underlying()`
- `run_financing_terms_hydration()`
- `_update_offerings()`, `_update_registrations()`, `_update_warrants()`

Recent successful changes have been highly specific regex/rule additions for
SEC filing phrasings such as pricing-supplement `Principal Amount` + `Issue
Price`, note-table `Public Offering Price` totals, fee-table `Maximum Aggregate
Offering Amount`, cover-page common-stock share counts, and explicit warrant
underlying share phrases.

## Technical shape of current parsing

The current parser is intentionally conservative:

1. Normalize invisible filing separators such as zero-width characters.
2. Search filing text using exact regex families per missing canonical field.
3. Convert captured values to floats with million/billion multipliers where
   allowed.
4. Return parsed dataclasses with confidence and matched snippets.
5. Hydrate only missing canonical fields and write provenance JSON.
6. Validate downstream with scoring-shadow, which must not mutate
   `dilution_scores`.

This is working because it is auditable and fails closed. The downside is that
long-tail SEC formatting requires repeated rule additions.

## Candidate techniques researched

The best candidate architecture is not “LLM as final extractor.” It is a hybrid
pipeline:

1. Preserve SEC HTML/DOM/table structure and source spans.
2. Retrieve likely sections or table regions.
3. Use deterministic rules and/or a small model to propose spans.
4. Normalize values only inside quoted spans.
5. Accept a value only if deterministic validators pass.
6. Reject conflicts or missing provenance.

Candidate tools/approaches:

- `sec-parser` / `sec2md`: SEC HTML structure and span/citation preservation.
- EdgarTools / Arelle: XBRL/iXBRL parsing and validation.
- Unstructured: difficult table extraction and cell reconstruction.
- Sentence Transformers: fast local candidate-section retrieval/reranking.
- GLiNER: small local zero-shot named-entity/span extraction.
- Constrained local LLMs via JSON schema/regex decoding: optional
  normalization step, not source of truth.
- TF-IDF / linear classifiers: cheap blocker/section classification baseline.

## Implemented offline experiment shell

This spike adds `src/eqi/lightweight_extraction_research.py` and
`tests/test_lightweight_extraction_research.py` as a non-production harness.

The module deliberately avoids new heavy dependencies. Instead, it implements
the auditable contract any small-model approach would need to satisfy:

- locate source windows around filing triggers;
- keep exact `start`, `end`, and `quote` spans;
- run extraction only inside those spans;
- return only non-conflicting accepted fields;
- compute precision/recall-like metrics over fixture cases.

This lets us test the integration shape before introducing GLiNER,
SentenceTransformers, or a constrained local LLM.

## Experiment result

Targeted command:

```bash
uv run --with pytest --with build python -m pytest tests/test_lightweight_extraction_research.py
```

Result:

```text
3 passed
```

Covered behavior:

- exact source-window preservation for offering-term extraction;
- fail-closed rejection when two independently retrieved warrant windows emit
  conflicting underlying-share counts;
- a four-case precision/recall-like fixture set with 3 true positives, 1 true
  negative, 0 false positives, and 0 false negatives.

## Interpretation

The test does not prove an AI model improves recall yet. It proves the safer
architecture we need before AI is introduced:

- model output must be span-first, not value-first;
- exact quotes must round-trip to source text;
- conflicts must abstain rather than choose;
- deterministic validators remain the final gate.

This argues for a staged path:

1. Add a table/section reconstruction layer first. This is likely to improve
   recall on registration capacity and offering terms without model risk.
2. Add candidate retrieval next, initially lexical as in this spike, then
   optionally SentenceTransformers if recall on blocker samples is poor.
3. Test GLiNER only as a span proposer over retrieved windows.
4. Use constrained local LLMs only for normalization when spans already exist.

## Recommended next implementation issue

Create a follow-up implementation issue for a read-only benchmark over the #106
remaining blocker taxonomy:

- sample remaining `registration_capacity_missing` and `offering_terms_missing`
  accessions from the #106 taxonomy/readiness artifacts;
- run current deterministic parser on full text;
- run span-window candidate extraction over the same text;
- add optional table-structure preprocessing for fee tables and cover pages;
- report field-level exact match, span exact match, validator pass rate,
  abstention rate, false positives, and p95 runtime;
- do not write canonical tables or `dilution_scores`.

Only after that benchmark should we decide whether to add a dev-only small model
dependency such as GLiNER or SentenceTransformers.

## Issue #110 table/section benchmark layer

The first follow-up implementation step adds deterministic table reconstruction
inside `src/eqi/lightweight_extraction_research.py` without changing production
hydration behavior. The benchmark layer is intentionally read-only:

- `reconstruct_tables(text)` locates SEC-style HTML tables, preserves original
  table and cell offsets, and exposes a normalized row/cell text view for
  extraction.
- `TableSectionSpanExtractor` runs the existing deterministic financing parser
  over reconstructed table text, but every emitted candidate still carries the
  original table source span so provenance can be validated against unmodified
  filing text.
- `evaluate_extraction_benchmark(..., variant=...)` compares `full_text`,
  `span_window`, and `table_section` variants and reports field-level precision,
  recall, abstention, validator pass count, provenance validation count, and p95
  runtime in milliseconds.

Targeted local benchmark/test command:

```bash
uv run --with pytest --with build python -m pytest tests/test_lightweight_extraction_research.py
```

This remains a benchmark scaffold, not a production extractor. It does not write
canonical tables, does not touch `dilution_scores`, does not enable
`EQI_ENABLE_EXTRACTION`, and does not add model dependencies.

## Issue #112 real-cohort benchmark runner

The next step adds `src/eqi/real_cohort_extraction_benchmark.py`, a read-only
`python -m` runner for the #106 blocker taxonomy. It opens the EQI SQLite cache
in read-only mode, loads cached filing paths from `filing_documents`, evaluates
`full_text`, `span_window`, and `table_section` variants, and writes only a JSON
evidence artifact when `--output-dir` is supplied.

Example Berlin command:

```bash
python -m eqi.real_cohort_extraction_benchmark \
  --taxonomy /app/.eqi-data/scoring-readiness/20260520-230200/issue106-remaining-blocker-taxonomy.json \
  --db /app/.eqi-data/eqi.sqlite \
  --data-root /app/.eqi-data \
  --output-dir /app/.eqi-data/scoring-readiness/<run-id> \
  --max-per-class 5
```

The output reports input artifact hashes, missing-document/text counts,
per-variant accepted expected fields, abstentions, candidate counts, provenance
validation counts, p95 runtime, and a recommendation. It is benchmark evidence
only: it does not hydrate canonical tables, does not rescore, does not call
`FilingsWatcher.recompute_dilution_score`, and does not mutate
`dilution_scores`.
