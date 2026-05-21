# Issue #122 small-model extraction evaluation

## Practical status

This is a five-filing control experiment for moving beyond broad regex expansion.
The goal is not to trust a model directly. The goal is to test whether a small,
fast model can read source-grounded filing packets and propose concrete facts
with evidence, while deterministic validation and human review remain the
authority.

## Selected five-filing control set

| Accession | Form / source shape | Why included | Gold/control facts |
| --- | --- | --- | --- |
| `0001437749-21-017306` | `424B7` prospectus supplement | Clean selling-share offering | `offering.shares_offered=14,524,566`; no price/proceeds/registration capacity in excerpt. |
| `0001628280-25-001928` | `S-1/A` table-heavy IPO | Tests table/fee semantics and competing primary/selling-share counts | Issuer offers `17,400,000`; selling shareholder offers `17,400,000`; total offered `34,800,000`; over-allotment/registered-table amount `40,020,000`; fee-table aggregate `registration.total_dollar_registered=1,080,540,000`; no exact single offering price because only `$23.00-$27.00` range is given. |
| `0001493152-21-004012` | `424B5` prospectus supplement | Tests offering terms that must not become registration capacity | `offering.shares_offered=1,100,000`; `offering.price_per_share=25.00`; `offering.gross_proceeds=27,500,000`; no registration capacity accepted. |
| `0001493152-26-018973` | resale registration for convertible-note shares | Tests convertible-underlying vs warrant-underlying semantics | `convertible.underlying_shares=61,315,970`; resale/offered shares `61,315,970`; current `issuer.shares_outstanding=326,982,727`; pro forma post-conversion/outstanding-after-offering `388,298,697`; `warrant.shares_underlying=null`. |
| `0001193125-21-318592` | merger proxy/prospectus | Negative control for merger exchange ratio and valuation numbers | No EQI offering/registration/warrant/convertible extraction facts accepted from the excerpt; exchange ratio `2.884`, cash consideration `$90.00`, and valuation range `$247.85-$334.55` are not offering terms. |

## Source evidence used for gold/control

- `0001437749-21-017306`: `14,524,566 Shares of Common Stock Offered by Selling Shareholders`.
- `0001628280-25-001928`: `We are offering 17,400,000 shares ... [selling shareholder] is offering 17,400,000 shares`; `Upon completion of this offering, we will have 397,469,232 shares`; `Amount Registered ... 40,020,000 $27.00 $1,080,540,000 0.00015310 $165,430.67`.
- `0001493152-21-004012`: `We are offering 1,100,000 shares`; `Per Share Total Public offering price $25.00 $27,500,000.00`; `Proceeds, before expenses, to us $23.25 $25,575,000.00`.
- `0001493152-26-018973`: `up to 61,315,970 shares ... issuable pursuant to the senior secured convertible notes due 2028`; `As of April 20, 2026, we had 326,982,727 shares`; `Common stock outstanding after this offering: 388,298,697, assuming that all Shares ... are actually issued pursuant to the Convertible Notes`.
- `0001193125-21-318592`: `MERGER PROPOSED`; `2.884 ... exchange ratio`; `$90.00 in cash`; valuation range `$247.85 per share to $334.55 per share`.

## Prompt/schema tested

The model was required to return JSON only, with nullable fields and explicit
abstentions:

```json
{
  "cases": [
    {
      "accession": "string",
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
      "evidence": ["exact quote(s) from excerpt"],
      "abstentions": ["field: reason"],
      "warnings": ["semantic traps or competing numbers"]
    }
  ]
}
```

Rules included: no inferred/default values, no calculations unless directly
stated, do not map merger valuation/ratio numbers to offering facts, do not map
convertible-note underlying shares to warrants, and do not treat prospectus
supplement offering shares as registration capacity without explicit registration
support.

## Small-model run

- Model: `openai/gpt-5.4-mini-fast`
- Command path attempted: `opencode run --model openai/gpt-5.4-mini-fast ...`
- Batch invocation result: `opencode run` failed with `Session not found` in this environment.
- Working invocation path: `opencode --model openai/gpt-5.4-mini-fast --prompt <schema+packets>`, then export the saved session.
- Exported session: `ses_1b4b7c441ffenSR0sjOCnge4mB`
- Session metadata: `input=25,841`, `output=1,438`, `reasoning=1,835`, `model=gpt-5.4-mini-fast`.

## Model output comparison

| Accession | Gold expectation | Mini-fast result | Assessment |
| --- | --- | --- | --- |
| `0001437749-21-017306` | offering shares `14,524,566`; abstain others | Matched `offering.shares_offered=14,524,566`; abstained others | Pass |
| `0001628280-25-001928` | total offered `34,800,000`; fee-table shares `40,020,000`; fee-table aggregate `$1,080,540,000`; no exact price | Returned `offering.shares_offered=34,800,000`, `registration.total_shares_registered=40,020,000`, `registration.total_dollar_registered=1,080,540,000`, `issuer.shares_outstanding=397,469,232`, price/proceeds null | Pass, with schema note: issuer-primary and selling-share counts should be separate fields in a production schema. |
| `0001493152-21-004012` | offering shares `1,100,000`, price `$25.00`, gross `$27,500,000`; no registration capacity | Matched all offering facts; abstained registration capacity | Pass |
| `0001493152-26-018973` | convertible underlying `61,315,970`; current shares outstanding `326,982,727`; no warrant count | Returned `convertible.underlying_shares=61,315,970`, `offering.shares_offered=61,315,970`, `issuer.shares_outstanding=326,982,727`, warrant null | Pass on warrant/convertible distinction; partial schema gap because post-conversion/outstanding-after-offering `388,298,697` has no dedicated field. |
| `0001193125-21-318592` | abstain on EQI offering facts; merger ratio/valuation are traps | Abstained all EQI fields and warned that exchange ratio/valuation are traps | Pass |

Summary on compact packets: `5/5` semantically correct at the case level, with
no observed false positives and no warrant/convertible confusion. The main gaps
were schema expressiveness, not model comprehension: primary-vs-selling-share
counts and current-vs-pro-forma outstanding shares need distinct fields.

## Visual-rendered HTML assessment

The visual idea is worth keeping as a follow-up lane, especially for table-heavy
filings. The selected Smithfield `S-1/A` raw submission is about 20 MB, so
feeding full raw HTML to a small model is not realistic for every filing.
Rendered page/table images may help a vision model understand table layout faster
than raw HTML, but they introduce new costs and risks:

- Need deterministic rendering infrastructure and page selection.
- Need image/page coordinates mapped back to source text or filing provenance.
- Inline XBRL facts and hidden metadata can be lost visually.
- Screenshot/page chunking can improve table comprehension but weakens exact-span
  provenance unless paired with text extraction.

Recommended sequence: first build a text/table packet generator and validator;
then run a visual lane only on packets where text/table reconstruction fails or
produces ambiguous competing values.

## Decision

The first result supports the hybrid direction. A small model handled the compact
evidence packets better than regex-only expansion has handled the same semantic
traps. It still should not be trusted as final output. The production shape should
be:

1. deterministic text/table packet generation from cached filings;
2. model proposes structured facts with exact evidence and abstentions;
3. deterministic validators accept/reject by field semantics;
4. rejected/ambiguous candidates go to review, not scoring.

## Guardrails preserved

- No production scoring or rescoring.
- No `EQI_ENABLE_EXTRACTION` change.
- No canonical table writes.
- No `dilution_scores` mutation.
- No `FilingsWatcher.recompute_dilution_score` call.
- No model output is treated as an accepted production value.
