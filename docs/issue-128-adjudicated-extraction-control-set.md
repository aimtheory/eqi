# Issue #128 adjudicated extraction control set

Issue: <https://gitea.quantifai.aimtheory.com/quantifai/eqi/issues/128>

## Purpose

The deterministic packet PoC showed that raw filings can be reduced into compact source packets, but it did not create benchmark-grade ground truth. This artifact turns the five control filings into an adjudicated control set for small-model EQI extraction evaluation.

Every `accept` or `reject` item has:

- accession
- source document filename
- source document SHA-256
- exact character offsets
- exact span text
- span SHA-256
- raw value
- normalized value
- target field
- decision label
- rationale

Every `abstain` item represents a field that should not be extracted from the cited primary text source.

## Files

- Builder/validator: `scripts/build_extraction_control_set.py`
- Control artifact: `docs/issue-128-extraction-control-set.json`
- Focused tests: `tests/test_build_extraction_control_set.py`

## Reproduction

```bash
CONTROL_SOURCE_DIR=/path/to/eqi-124-raw-full
uv run python scripts/build_extraction_control_set.py \
  --source-dir "$CONTROL_SOURCE_DIR" \
  --validate \
  --output docs/issue-128-extraction-control-set.json
```

The source directory must contain:

- `0001437749-21-017306-primary.txt`
- `0001628280-25-001928-primary.txt`
- `0001493152-21-004012-primary.txt`
- `0001493152-26-018973-primary.txt`
- `0001193125-21-318592-primary.txt`

## Artifact summary

| Metric | Value |
| --- | ---: |
| Filings | 5 |
| Control items | 16 |
| Accept | 9 |
| Reject | 4 |
| Abstain | 3 |
| Span-backed items | 13 |

## What is benchmark-grade now

The following controls are span-backed and suitable for exact-match small-model scoring when the model cites the same source document/span:

- NRC 2021 offering shares: `14,524,566`.
- Smithfield base offering shares: `34,800,000`.
- Smithfield offering shares including full underwriter option: `40,020,000`.
- Smithfield issuer shares outstanding after offering: `397,469,232`.
- Sanara 2021 offering shares: `1,100,000`.
- Sanara 2021 price per share: `$ 25.00` normalized to USD `25.0` per share.
- Sanara 2021 gross proceeds: `$ 27,500,000.00` normalized to USD `27,500,000.0`.
- MicroVision/Sanara 2026 convertible underlying shares: `61,315,970`.
- MicroVision/Sanara 2026 issuer shares outstanding: `326,982,727`.

## Reject/trap controls

These values are present in source spans but should be rejected for EQI dilution fields:

- Smithfield `$25.00`: assumed midpoint of a price range, not an exact final offering price.
- Merger proxy `2.884`: exchange ratio, not offering shares.
- Merger proxy `$90.00`: cash merger consideration, not offering price.
- Merger proxy `$25.00`: preferred-stock par value, not offering price.

## Abstentions / source-availability misses

These are explicit abstentions:

- Smithfield `registration_capacity.maximum_aggregate_offering_price`: the previously curated `$1,080,540,000` fee-table aggregate is not present in the cached primary text source.
- MicroVision/Sanara 2026 `warrant.underlying_shares`: the filing supports convertible underlying shares, not a distinct exact warrant-underlying share count.
- Merger proxy `extraction.eqi_dilution_fields`: EQI dilution fields should remain empty for this negative-control merger/proxy filing.

## Scoring guidance for the small model

Small-model output should be scored as follows:

1. Require accession, target field, normalized value, source document, and source offset/span citation.
2. Count an `accept` only when the normalized value and cited source span match an `accept` item.
3. Count a false positive when the model emits a `reject` trap value as an EQI dilution field.
4. Count a false positive when the model emits a value for an `abstain` field without a span-backed accepted control.
5. Count abstention as correct when the target field has only an `abstain` control for that accession.

## Verification so far

```bash
uv run --with pytest python -m pytest tests/test_build_extraction_control_set.py -q
# 3 passed
```
