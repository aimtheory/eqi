# Issue #116 registration table-section promotion review

## Evidence source

- Input artifact: `/app/.eqi-data/scoring-readiness/20260521-114200/real-cohort-extraction-benchmark-issue114-hybrid-decision-20260521-114200.json`
- Artifact SHA256: `e724d55a184c4b92a7d651a056b2f51595ef3b3d1a9fcfdaf69f80407deb2a82`
- Payload SHA256: `d465d6c233d44fceaf8ceb8a521d0b7a9178d20e1019a4b6a298cb07e207722a`
- Cohort: 51 benchmarked cases; `registration_capacity_missing=26`,
  `offering_terms_missing=25`.

The #114 `hybrid_decision` correctly marked `registration_capacity_missing` as a
`table_section` review candidate, not an automatic production-hydration change.
Manual source-table review shows the six accepted registration-capacity family
fields are not six safe parser wins.

## Candidate classification

| Accession | Form | Benchmark field | Benchmark value | Classification | Reason |
| --- | --- | --- | ---: | --- | --- |
| `0001628280-25-001928` | `S-1/A` | `registration.total_dollar_registered` | `27.0` | parser-bug candidate, not promotion-ready | The source fee table row contains `Amount Registered=40,020,000`, `Proposed Maximum Offering Price Per Unit=$27.00`, and `Maximum Aggregate Offering Price=$1,080,540,000`. The benchmark captured the per-unit price as dollar capacity. |
| `0001193125-24-252926` | `S-3ASR` | `registration.total_dollar_registered` | `0.75` | reject / merger-proxy review-only | Source table is a merger-related registration for assumed Noble Energy awards. The value `0.75` is common-stock par value, not aggregate registration capacity; the same row contains `Maximum Aggregate Offering Price=$61,007,112.51`. |
| `0001193125-24-218925` | `S-3ASR` | `registration.total_dollar_registered` | `2.0833` | reject / merger-proxy review-only | Source table is a merger-related registration. The value `2.0833` is par value per share, not aggregate capacity; the same row contains `Maximum Aggregate Offering Price=$216,654,567.12`. |
| `0001493152-24-020901` | `S-3` | `registration.total_dollar_registered` | `0.001` | reject / merger-proxy review-only | Source table contains `Common Stock, $0.001 par value per share`; the benchmark captured par value, not `Maximum Aggregate Offering Price=$7,952,427.82`. |
| `0000102752-21-000015` | `424B2` | `registration.total_shares_registered` | `709,845` | reject | Source table states `Common stock offered by us=1,428,600 shares`; the captured phrase is a footnote saying the amount excludes `709,845 shares`, so it is not total registered capacity. |
| `0000102752-21-000008` | `424B5` | `registration.total_shares_registered` | `709,845` | reject | Source table is a preliminary/pro forma table with blank share values; the captured phrase is again an exclusion footnote, not registered capacity. |

## Decision

Do **not** promote the #114 table-section accepted fields into canonical
hydration in this issue.

The only potentially useful production change is narrower than the benchmark
claim: fix structured fee-table parsing so it does not confuse par value or
proposed maximum offering price per unit with maximum aggregate offering price.
That should be handled as a dedicated parser-correction issue with explicit
positive fixtures for true fee-table aggregate capacity and negative controls for
merger/proxy review-only rows and `excludes ... shares` footnotes.

## Guardrails preserved

- No canonical table writes.
- No production rescoring.
- No `dilution_scores` mutation.
- No `FilingsWatcher.recompute_dilution_score` call.
- No `EQI_ENABLE_EXTRACTION` change.
- No offering-terms table-section promotion.
- No full-text-only value promotion without exact source-span provenance.
