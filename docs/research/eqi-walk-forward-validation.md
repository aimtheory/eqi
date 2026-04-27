# EQI dilution walk-forward validation evidence pack

## Decision

Paper-trading eligibility is **rejected** for EQI dilution indicators until forward-return labels, negative controls, and cost-adjusted walk-forward results are available.

## Scope

This pack covers EQI point-in-time SEC/dilution indicators only. It does not harvest data into `quantifai-engine` and it does not create an execution path.

## Hypothesis

- Feature: point-in-time EQI dilution composite score and sub-scores from SEC filings.
- Label: forward risk-adjusted return after filing timestamp over fixed horizons.
- Expected direction: higher dilution risk underperforms lower dilution risk after costs.

## Required controls

- Baselines: equal-weight mapped filing universe, form-type-only classifier, ticker-history persistence.
- Negative controls: shuffled scores, backward-shifted labels, random ticker sample matched by form/date distribution.
- Leakage checks: use public filing timestamps only; read PIT score/state rows as of the fold; block labels that include pre-discovery information.
- Costs/slippage: fixed 50 bps round trip placeholder until execution analytics supplies measured microcap costs.

## Current result

EQI can enumerate temporal folds from PIT filing dates and report source quality through `/api/v1/research/walk-forward`, but it cannot compute predictive fold metrics because return labels and execution-cost observations are not stored in EQI.

## Next required evidence

1. Join PIT indicators to forward-return labels without lookahead.
2. Run baseline and negative-control evaluations for every fold.
3. Apply explicit cost/slippage assumptions to every simulated signal.
4. Publish fold metrics and a promotion recommendation before paper trading.
