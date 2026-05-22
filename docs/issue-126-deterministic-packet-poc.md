# Issue #126 deterministic extraction packet generation PoC

Issue: <https://gitea.quantifai.aimtheory.com/quantifai/eqi/issues/126>

## Scope and guardrails

This PoC adds a read-only filing packet generator for EQI extraction experiments. It reads cached filing text files and emits provenance-preserving JSON packets with source offsets, trigger labels, candidate numbers, packet hashes, and reduction metrics.

The generator does not accept facts, write database rows, mutate `dilution_scores`, call `FilingsWatcher.recompute_dilution_score`, run rescoring, or enable `EQI_ENABLE_EXTRACTION`.

## Method

- Script: `scripts/build_extraction_packets.py`
- Focused tests: `tests/test_build_extraction_packets.py`
- Generated artifact: `docs/issue-126-extraction-packets.json`
- Input source: local read-only copies from the issue #124 raw-full filing eval cache:
  - `0001437749-21-017306-primary.txt`
  - `0001628280-25-001928-primary.txt`
  - `0001493152-21-004012-primary.txt`
  - `0001493152-26-018973-primary.txt`
  - `0001193125-21-318592-primary.txt`
- Generator command:

```bash
uv run python scripts/build_extraction_packets.py \
  --window-radius 900 \
  --max-packets 18 \
  --output docs/issue-126-extraction-packets.json \
  /var/folders/1f/r5bjcbkj3yg2dp6m86wm0kf40000gn/T/opencode/eqi-124-raw-full/0001437749-21-017306-primary.txt \
  /var/folders/1f/r5bjcbkj3yg2dp6m86wm0kf40000gn/T/opencode/eqi-124-raw-full/0001628280-25-001928-primary.txt \
  /var/folders/1f/r5bjcbkj3yg2dp6m86wm0kf40000gn/T/opencode/eqi-124-raw-full/0001493152-21-004012-primary.txt \
  /var/folders/1f/r5bjcbkj3yg2dp6m86wm0kf40000gn/T/opencode/eqi-124-raw-full/0001493152-26-018973-primary.txt \
  /var/folders/1f/r5bjcbkj3yg2dp6m86wm0kf40000gn/T/opencode/eqi-124-raw-full/0001193125-21-318592-primary.txt
```

## Artifact summary

| Metric | Value |
| --- | ---: |
| Filings | 5 |
| Source characters | 3,012,263 |
| Packet characters | 192,581 |
| Reduction ratio | 6.39% |
| Packets | 68 |

| Accession | Packets | Source chars | Packet chars | Ratio | Labels surfaced | Important #122/#124 evidence preserved |
| --- | ---: | ---: | ---: | ---: | --- | --- |
| `0001437749-21-017306` | 1 | 3,043 | 1,141 | 37.50% | `offering_terms` | `14,524,566` |
| `0001628280-25-001928` | 18 | 1,004,605 | 48,346 | 4.81% | `convertible_underlying`, `issuer_state`, `merger_trap`, `offering_terms`, `registration_capacity`, `warrant_underlying` | `34,800,000`, `40,020,000`, `397,469,232`, `$25.00`; fee-table `$1,080,540,000` was not present in the cached primary text packet source |
| `0001493152-21-004012` | 18 | 458,545 | 48,380 | 10.55% | `convertible_underlying`, `issuer_state`, `merger_trap`, `offering_terms`, `warrant_underlying` | `1,100,000`, `$25.00`, `$27,500,000.00` |
| `0001493152-26-018973` | 13 | 69,994 | 34,329 | 49.05% | `convertible_underlying`, `issuer_state`, `offering_terms`, `registration_capacity`, `warrant_underlying` | `61,315,970`, `326,982,727` |
| `0001193125-21-318592` | 18 | 1,476,076 | 60,385 | 4.09% | `issuer_state`, `merger_trap`, `offering_terms`, `warrant_underlying` | Merger trap numbers `2.884` and `$90.00` preserved as source candidates requiring abstention/negative-control handling |

## Coverage and misses

- The packet generator preserved key primary-filing candidate values for four of five positive/control cases while reducing aggregate input size to about one-sixteenth of raw source text.
- The Smithfield cached primary text contained offering size, over-allotment size, and issuer-state facts, but did not contain the #122 fee-table aggregate value `$1,080,540,000`; therefore the PoC correctly reveals a source-availability miss instead of fabricating fee-table coverage.
- The merger proxy produces `merger_trap` packets with `2.884` and `$90.00`, which is useful because downstream model/validator logic can see the tempting numbers and must abstain from treating them as EQI offering/registration facts.
- Some non-merger filings include incidental `merger_trap` labels because generic `merger` language appears in ordinary risk-factor/legal sections. This is acceptable for a conservative candidate packet generator, but downstream validation should require stronger negative-control context before forcing abstention.
- Sanara 2026 remains relatively high at 49.05% because many relevant anchors are densely clustered in a short filing; this is still smaller than raw input and keeps provenance intact.

## Recommendation

Proceed to a follow-up end-to-end extraction simulation where `openai/gpt-5.4-mini-fast` receives only deterministic packets plus a strict candidate-only schema. Acceptance should require the model to cite packet IDs and offsets, while deterministic validation accepts, rejects, or abstains. The production path should not wire this into scoring until source-availability gaps, negative-control filtering, and candidate validation rules are covered by tests.

## Verification so far

```bash
uv run --with pytest python -m pytest tests/test_build_extraction_packets.py -q
# 5 passed
```
