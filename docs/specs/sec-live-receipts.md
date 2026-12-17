# SEC live receipts — C0/C1a fixture-only dispatch policy

**Kata d1xk (parent 5z9r), December 17, 2026.** Owner decision: Yes to
implementing and testing C0/C1a only. The approved design packet
`sec-live-receipts-design.md` has SHA-256
`b28f57c408dde1bf2d2392d454e90da4d3aea9efde8d4509fdff4cecebf8aeab`.
The EQI base is `0130c6239e8fc358e60ffeee2fb7355bab526b43`.

## Decision seam

One in-memory fixture policy instance consumes explicit integer elapsed
nanoseconds, fixture operations and outcome values. It opens nothing and
reads no clock, environment or randomness. A selection denotes a **modeled
start**, not authorization to send. Reject backwards, negative, non-integer
or unrepresentable elapsed readings; equal readings do not advance time.

- Keep ordered modeled starts in `(now − 1 s, now]`, with at most eight.
  Starts at the left edge are excluded exactly. One attempt may be in flight
  and the next start is no earlier than completion plus 130 ms, including
  failed or uncertain outcomes. Time spent idle does not accumulate credits.
- Visit four live, two demand, and one recovery turn cyclically. Skip turns
  that have no eligible head, lend the slot, and resume after the turn
  actually spent. Blocked, expired or rejected work does not consume a turn.
  Within live, alternate eligible Atom and suspensions principals without
  reordering either principal's FIFO. A head is eligible from its ready time
  until (but not including) its deadline.
- Recognize four fixture principals only: Atom and suspensions (live),
  demand and recovery. Reject class escalation. Live has four outstanding
  slots per principal (eight total); demand has 16 and recovery 32. The
  active attempt still occupies its slot. On full capacity, defer without
  taking the key; callers may resubmit. Expired queued work releases its slot.
- An accepted attempt ID is immutable for this fixture instance. An exact
  duplicate reads its current queued, active, expired, finished or uncertain
  state; conflicting reuse is denied and cannot alter the original. Unaccepted
  input does not claim a key. Only the matching active ID completes, and its
  first completion fixes the receipt and pacing; replays cannot move either.
  This finite-fixture readback is not durable retention, operation lineage
  or a retry engine. No automatic retry.
- 429 and 503 with a supplied Retry-After share a hold across all classes.
  Use the greater of the header delay and injected local delay (floor 5 s).
  Missing 429 or malformed values use the local delay. Convert a valid date
  once using supplied trusted UTC, with no wall-clock reads or recomputation;
  missing/untrusted UTC for a valid date or an unrepresentable deadline
  stops selection fail-closed, as does 403. No fixture operator reset.
  A headerless 503 is not this overload rule. Server Date reconciliation,
  jitter calculation, other failure-breaker logic and cooldown/reset
  procedures are outside this fixture decision seam.

## Verification and exclusions

Red then green: `uv run --locked --offline --extra dev pytest -s
tests/test_sec_dispatch_policy.py`. Capture `dispatch-policy.json` from the
tested model: exact window and pacing observations, eligible turns, hold
deadlines and refusal/replay results. Run unchanged A/B tests, the full
offline suite, baseline diagnostics, build and unchanged local staging/preview
renders. Keep both new Python files at or below 250 pure lines.

Only this spec, `src/eqi/sec_dispatch_policy.py` and
`tests/test_sec_dispatch_policy.py` may change. No transport, sockets,
process launch, journal, database, configuration, ADR, flags, legacy wiring
or runtime installation. A local commit is for exact-head review only.
No wire-rate, fleet-wide egress, recovery coverage, restart safety or
activation claim follows from passing these fixtures.
