# SEC fact content and change-history storage

## Change class

Change class: architectural

Kata `v1hj`, parent `5z9r`. The owner approved the architecture recorded in core ADR 0181 and Kata `pjqf` on 2026-12-07. This slice implements the local storage boundary only.

## Goal

Persist canonical structured fact content once while retaining every meaningful source-scoped state or evidence transition. Provide verifiable checkpoints for later historical projection without using timestamps as insertion cursors.

## Scope

In scope: canonical source coordinates/content, decimal-preserving serialization, content reuse, present/absent/evidence events, transactional history digests, checkpoint verification, and isolated SQLite tests.

Out of scope: production connections, SEC acquisition, API changes, public-time inference, live ingestion activation, Parquet runs, scoring removal, deployment and deletion. Those remain later slices. This is not completion of the full service restructure.

Owner amendment, 2026-12-07: "We should remove those tests then, proceed." Retire the obsolete LLM extractor, model-window and LLM-wiring test suites, plus the two positive LLM-routing cases in the mixed extraction suite. Preserve deterministic/structured-data coverage. Relocate API-key redaction and default-disabled factory controls into configuration tests; existing configuration validation and generic client coverage remain while that code is present. This test-only cleanup does not claim the dormant production extraction code has been removed.

## Context

The existing filing-event hash guard is already deployed. It is not replaced here. The new boundary supports the approved generic fact history, where `A -> B -> A` reuses content but retains three transitions, and strengthened evidence does not rewrite first observation.

## Design

`sec_facts.py` owns immutable coordinates/content, observation/evidence values and canonical serialization. `sec_fact_history.py` owns persistence on an injected SQLite connection.

The history owns transactions only while no caller transaction is active. It does not close the caller's connection or create a production writer loop. Immutable content and committed events are stored separately from the mutable current-state index. A write atomically inserts any new content, appends the event and advances that index.

Each event binds the source generation, its sequence, prior history digest and canonical event content. Checkpoints compare the digest at the committed sequence, including when a restored source reuses its generation and advances beyond the checkpoint.

Publication evidence is stored without inferring historical eligibility. Response digests are provenance, outside content identity. An incomplete source response cannot establish absence.

`None` represents unavailable publication evidence. An explicitly empty or whitespace-only reference is invalid, with or without a publication timestamp, and is rejected before it can enter history. Content IDs and coordinate IDs have distinct static types while retaining their existing serialized string representation.

An observation without new publication evidence does not revoke previously observed evidence. Evidence can arrive for content that is now absent or superseded: recording that proof appends an evidence event without changing the current presence/value, copying the content or moving its first observation. Repeating the same proof is idempotent.

Source generations must be nonempty. Change pages contain between 1 and 1,000 requested events; nonpositive or larger limits are rejected, never interpreted as an unbounded query. A caller-owned transaction is rejected without committing or rolling it back.

## Alternatives considered

- Deduplicating every previously seen value: rejected because it loses reappearance and A-to-B-to-A transitions.
- Timestamp-only checkpoints: rejected because ties, late observations and restored histories can silently skip data.
- A second database or ingestion loop: rejected; the existing service will bind this boundary in a later slice.

## Risks

The injected connection must have a single transaction owner during a write. Canonical serialization must not round decimals or collapse different units, accessions or contexts. This slice does not reconstruct missing old history or prove the production database's contents.

## Test plan

Use real isolated SQLite databases, fixed observation times and independent fixture values. Start with failing tests. Verify normalization, unchanged refreshes, transitions, complete/partial absence, scope isolation, evidence strengthening, rollback, reopening and divergent restore detection. Preserve existing immutable-store and filing-event dedup tests unchanged.

## Acceptance criteria

- [ ] Equivalent normalized content has one identity; different source coordinates remain distinct.
- [ ] Decimal values survive serialization without float rounding.
- [ ] Repeated unchanged observations do not add events.
- [ ] A-to-B-to-A and confirmed absence/reappearance preserve every transition without copying content.
- [ ] Partial response omissions do not create absence.
- [ ] Later evidence appends an event without changing first observation.
- [ ] Failed writes leave no partial content or history.
- [ ] Reopening preserves history and checkpoints.
- [ ] A divergent restored history fails checkpoint verification after advancing beyond the old sequence.
- [ ] Existing store tests remain unchanged and passing.
