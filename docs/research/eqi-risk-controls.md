# EQI risk limits and kill-switch readiness controls

## Boundary

EQI exposes risk readiness metadata for downstream paper/live consumers. EQI does not size positions, generate orders, or place LLM/agent logic in an execution path.

## Disable state

`risk.eqi_signal.disabled` is an observable cache-backed kill switch. Missing state is treated as disabled/unknown, and all EQI signal consumption readiness gates reject until the state is explicitly present and clear.

## Kill criteria

- Operator disables EQI signal consumption.
- PIT dataset manifest is stop-the-line.
- Deterministic paper/shadow signal gate is not accepted.
- Validation evidence reference is missing or not bound.
- Capital-at-risk target lacks approved portfolio-risk sign-off evidence.
- Signal contract allows LLM, agent, or order-generation logic.

## Promotion rule

Paper/shadow readiness may pass only when the deterministic signal gate is accepted and the kill switch is clear. Live or capital-at-risk readiness additionally requires evidence-bound approval from the `portfolio-risk-manager` role, bound to the current signal contract and target stage.
