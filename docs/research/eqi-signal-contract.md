# EQI deterministic signal contract and paper gate

## Contract

EQI emits `eqi_dilution_signal_v1`, a deterministic JSON contract for paper/shadow consumers. The contract is numeric and auditable: it references the PIT dataset manifest, validation evidence pack, required source tables, score fields, and a canonical JSON SHA-256 serialization.

## Execution boundary

- LLM logic is not allowed in the signal execution path.
- Agent logic is not allowed in the signal execution path.
- EQI does not generate orders; downstream paper/shadow systems must apply their own execution controls.

## Paper/shadow gate

The gate fails closed unless all of these are true:

1. The PIT dataset manifest quality snapshot has `stop_the_line=false`.
2. A non-empty validation evidence reference is supplied and matches the canonical evidence payload hash.
3. Validation evidence status is approved.
4. Paper-trading eligibility is explicitly approved or eligible.
5. The signal contract keeps LLM/agent logic out of execution.

As of this issue, the live validation pack still rejects paper trading, so the default live paper/shadow gate must remain rejected.
