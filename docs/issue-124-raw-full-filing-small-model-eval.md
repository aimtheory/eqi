# Issue #124 raw full-filing small-model evaluation

## Practical status

This issue corrects a limitation in issue #122. In #122, the small model was
tested against compact source-grounded packets assembled upstream by a stronger
model/human process. That is not a faithful simulation of an end-to-end small
model extraction lane.

For #124, the small model was given raw full cached `primary.txt` filing text,
embedded directly in the model prompt via stdin. No smart-model curated source
windows or hand-picked evidence packets were supplied.

## Input source and raw-file sizes

Raw cached filing files were copied read-only from the Berlin EQI pod:

- Kubernetes context: `quantifai-berlin`
- Source root: `/app/.eqi-data/filings/<accession-without-dashes>/`
- Local temp root for the run: `/var/folders/1f/r5bjcbkj3yg2dp6m86wm0kf40000gn/T/opencode/eqi-124-raw-full/`

| Accession | `primary.txt` bytes | `submission.txt` bytes | Raw test input used |
| --- | ---: | ---: | --- |
| `0001437749-21-017306` | 3,055 | 14,106 | full `primary.txt` |
| `0001628280-25-001928` | 1,010,275 | 20,748,753 | full `primary.txt` |
| `0001493152-21-004012` | 460,868 | 2,371,835 | full `primary.txt` |
| `0001493152-26-018973` | 70,318 | 437,228 | full `primary.txt` |
| `0001193125-21-318592` | 1,485,590 | 3,396,414 | full `primary.txt`, failed context limit |

`submission.txt` was measured but not used for the scored run because the
primary-document run already hit the small model context limit on the merger
proxy at 1.48 MB, and several full submissions are materially larger, including
the Smithfield submission at about 20.7 MB.

## Important tooling finding

`opencode run -f <file>` is not a valid raw-full-file test for this purpose. It
internally exposed the attachment through a `Read` tool window, which only placed
the first visible slice of large files into context. That path produced misleading
token counts near the normal agent baseline and model warnings such as “attached
filing text appears truncated.” Those attachment runs were excluded from the
quality conclusions.

The scored run embedded the entire `primary.txt` text directly into stdin for
`opencode run` against a local `opencode serve` instance:

```text
opencode serve --port <port> --hostname 127.0.0.1
opencode run --attach http://127.0.0.1:<port> \
  --model openai/gpt-5.4-mini-fast \
  --format json \
  --title "issue124 stdin raw primary <accession>"
```

The prompt included a generic schema plus the full raw primary text in a
`<RAW_FULL_PRIMARY_TEXT accession="...">...</RAW_FULL_PRIMARY_TEXT>` block.

## Prompt/schema

The prompt was generic and did not include gold facts or curated snippets:

```json
{
  "accession": "<accession>",
  "facts": {
    "offering.shares_offered": "number|null",
    "offering.price_per_share": "number|null",
    "offering.gross_proceeds": "number|null",
    "registration.total_shares_registered": "number|null",
    "registration.total_dollar_registered": "number|null",
    "warrant.shares_underlying": "number|null",
    "convertible.underlying_shares": "number|null",
    "issuer.shares_outstanding": "number|null"
  },
  "evidence": ["exact quote(s) from the raw text"],
  "abstentions": ["field: reason"],
  "warnings": ["semantic traps or competing numbers"]
}
```

Rules included: no external knowledge, no tools, use only embedded raw text,
return `null` for absent/ambiguous/calculated values, do not map merger values to
offering fields, do not map convertible-note underlying shares to warrants, and
do not treat prospectus supplement offering shares as registration capacity
without explicit support.

## Timing and token usage

Model: `openai/gpt-5.4-mini-fast`

| Accession | Prompt chars | Session | Elapsed seconds | Opencode token report | Parse status |
| --- | ---: | --- | ---: | --- | --- |
| `0001437749-21-017306` | 4,612 | `ses_1b48f4bc5ffezGp2HQZmMDOlLx` | 16.080 | total `25,993`; input `1,263`; output `420`; reasoning `246`; cache read `24,064` | invalid JSON escaping |
| `0001628280-25-001928` | 1,006,174 | `ses_1b48f0a97ffeygIZCq4KRlC095` | 37.471 | total `227,728`; input `225,208`; output `484`; reasoning `2,036` | valid JSON |
| `0001493152-21-004012` | 460,114 | `ses_1b48e71feffeWTop07YOeMlRJJ` | 43.727 | total `114,435`; input `112,156`; output `459`; reasoning `1,820` | valid JSON |
| `0001493152-26-018973` | 71,563 | `ses_1b48dc0c2ffeuHbQwpJq6IOfkR` | 19.864 | total `39,493`; input `38,573`; output `404`; reasoning `516` | valid JSON |
| `0001193125-21-318592` | 1,477,645 | `ses_1b48d6cf5ffe2RiKRz1wZ7xOzK` | 5.778 | no token report; context overflow before completion | context overflow |

Sequential wall-clock across the five attempts was about 132.9 seconds. The four
completed attempts reported 407,649 total tokens. The merger proxy failed before
a token report because the prompt exceeded the model context window.

## Output quality vs issue #122 gold/control facts

| Accession | Expected from #122 gold/control | Raw-full small-model result | Assessment |
| --- | --- | --- | --- |
| `0001437749-21-017306` | `offering.shares_offered=14,524,566`; other fields null | Found `14,524,566`, but response was not strict JSON because one evidence string used an unescaped quote | Semantic pass, strict-schema fail |
| `0001628280-25-001928` | total offered `34,800,000`; fee-table shares `40,020,000`; fee-table aggregate `$1,080,540,000`; issuer shares `397,469,232`; no exact price | Found offering `34,800,000` and issuer shares `397,469,232`; set `registration.total_shares_registered=34,800,000`; missed `40,020,000` fee-table shares and `$1,080,540,000` fee-table aggregate | Partial; missed table/fee facts and over-mapped offering shares to registration shares |
| `0001493152-21-004012` | offering shares `1,100,000`; price `$25.00`; gross `$27,500,000`; no accepted registration capacity in #122 packet | Found offering facts; additionally returned `registration.total_dollar_registered=150,000,000` and `issuer.shares_outstanding=6,279,610` from broader raw text | Offering pass; extra facts need review and are mismatches against #122 gold scope |
| `0001493152-26-018973` | offering/resale shares `61,315,970`; convertible underlying `61,315,970`; issuer shares `326,982,727`; warrant null | Found offering, convertible underlying, issuer shares, and warrant null; also set `registration.total_shares_registered=61,315,970` | Mostly pass; registration-share mapping still needs deterministic validation |
| `0001193125-21-318592` | negative control: all EQI offering/registration/warrant/convertible fields null | No completed output; model/tool returned context overflow | Fail due context limit, no extraction quality result |

## Findings

Raw full-primary filing input is materially worse than the curated-packet run:

- It is feasible for some filings, but token-heavy: Smithfield required about
  225k input tokens and Sanara about 112k input tokens.
- It fails outright on at least one representative filing: the 1.48 MB merger
  proxy exceeded the small model context window before producing output.
- Even when it completes, strict JSON is not guaranteed: the smallest NRC filing
  returned semantically useful content but invalid JSON escaping.
- Table-heavy registration facts remain fragile: Smithfield missed the
  `40,020,000` fee-table registered share count and `$1,080,540,000` aggregate
  amount, and substituted the `34,800,000` offering share count as registration
  shares.
- Broader raw text introduces competing facts that the #122 packet intentionally
  excluded. Sanara surfaced a `$150,000,000` shelf amount and a shares-outstanding
  value, which may be textually real but require deterministic field semantics
  before scoring.

## Decision

The raw-full-filing test does **not** support using the small model directly on
full filings as the primary extraction approach.

The corrected interpretation is:

1. The #122 curated-packet result showed that small models can reason well once
   they are given relevant source-grounded filing packets.
2. The #124 raw-full result shows that giving the same model entire raw primary
   filings is expensive, context-limited, and semantically less reliable.
3. Therefore, the next production-shaped step should be a deterministic,
   non-AI packet generator: section/table extraction, candidate windows, and
   provenance capture from cached filings.
4. The model should only propose candidate facts from those deterministic packets;
   deterministic validators and review still decide acceptance.

This does not require a stronger expensive model upstream. It requires
deterministic preprocessing before the small model.

## Guardrails preserved

- No production scoring or rescoring.
- No `EQI_ENABLE_EXTRACTION` change.
- No canonical table writes.
- No `dilution_scores` mutation.
- No `FilingsWatcher.recompute_dilution_score` call.
- Raw model output was not treated as accepted production data.
