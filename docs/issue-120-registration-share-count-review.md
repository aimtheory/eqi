# Issue #120 registration share-count review

## Evidence source

- Baseline artifact: `/app/.eqi-data/scoring-readiness/20260521-130700/real-cohort-extraction-benchmark-issue118-final-20260521-130700.json`
- Artifact SHA256: `460a8aebc40bdf3259e9796e685c6c22a44577013833b831af3b5ad6052f3739`
- Payload SHA256: `d44f2a769a56e502ad075c8e2a4129fad7bea2bd517b01ea535fab5fb429ed7a`
- Candidate bucket: `registration_capacity_missing`
- Reviewed fields: final post-#118 `table_section` share-count accepted cases.

## Candidate classification

| Accession | Form | Benchmark field | Benchmark value | Classification | Source-backed reason |
| --- | --- | --- | ---: | --- | --- |
| `0000102752-21-000015` | `424B2` | `registration.total_shares_registered` | `1,428,600` | reject / offering-share cover count | The source is a prospectus supplement filed under Rule 424(b)(2), registration no. `333-248139`. The reviewed context says `We are offering 1,428,600 shares of our common stock`; nearby source text separately states the post-offering share count `excludes 709,845 shares`. This is offering size, not total registration capacity. |
| `0001493152-21-004012` | `424B5` | `registration.total_shares_registered` | `1,100,000` | reject / offering-share cover count | The source is a prospectus supplement filed under Rule 424(b)(5), registration no. `333-251652`. The reviewed context says `We are offering 1,100,000 shares of common stock of Sanara MedTech Inc.` No reviewed span establishes those shares as total registered capacity. |

## Decision

Do **not** promote these share-count cases into registration-capacity hydration.

The safe parser behavior is fail-closed: prospectus-supplement cover/offering
share counts may support offering-terms extraction, but they must not be counted
as `registration.total_shares_registered` unless the source span explicitly says
the shares are registered hereunder/hereby, registered for resale, or may be sold
pursuant to the registration statement.

## Guardrails preserved

- No canonical table writes.
- No production rescoring.
- No `dilution_scores` mutation.
- No `FilingsWatcher.recompute_dilution_score` call.
- No `EQI_ENABLE_EXTRACTION` change.
- No offering-terms table-section promotion.
- No full-text-only value promotion without exact source-span provenance.
