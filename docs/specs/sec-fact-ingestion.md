# Structured companyfacts ingestion into fact history

## Change class

Change class: architectural.

Kata `ayan`, parent `5z9r`, program `ptns`. This slice implements the acquisition-to-storage boundary approved by Core ADR 0181 and the follow-on boundary in `sec-fact-history.md`.

## Goal

Retain every structured fact in an existing SEC companyfacts response through the canonical fact-history store. Reuse the existing EQI watcher and SQLite owner without introducing another source client, database, writer loop, ticker filter or public-time inference.

## Scope

In scope: companyfacts transport number parsing, complete-response parsing before persistence, response provenance, atomic source-scope refresh diffs, watcher wiring and isolated recorded/synthetic fixtures.

Out of scope: an all-issuer scheduling sweep, submissions-file pagination, new transport retry policy, production connections or backfill, live fact API, Parquet projection, scoring retirement, deployment and deletion. Companyfacts itself is one issuer response and has no pagination in this path. Existing HTTP failure handling remains responsible for retries; a failed fetch is not a complete observation.

The ingestion boundary accepts any CIK and every namespace, concept, unit and value supplied by companyfacts. It does not inspect ticker, preferred-universe, scanner, form or dilution membership. Existing watcher discovery still has its own coverage limitations and is not represented as all-issuer completeness.

## Design

`SecClient.fetch_companyfacts` preserves JSON numbers as decimals at the response boundary and accepts only a complete, non-ranged HTTP 200 response. `sec_fact_ingestion.py` validates the requested/returned CIK and converts the full response into immutable `StructuredFact` values before any write. A missing value member is malformed; explicit source null remains a value. Accession, namespace, concept, unit and source period form coordinates; other fact-entry fields remain in canonical attributes. The response digest is provenance only.

Companyfacts `filed` and `accn` fields do not prove that the currently returned value appeared publicly in that filing. Ingestion therefore supplies no `PublicationEvidence`; observed-time history remains available and later value-bound proof can use the existing evidence-event boundary.

`FactHistory.observe_refresh` owns one transaction for the parsed response. Incomplete refreshes do not change fact presence or alternative-set state. Complete refreshes group distinct simultaneous contents by coordinate, store their deterministic alternative-set digest and count, and reconcile coordinates and alternatives in stable order. Repeating or reordering the same conflict adds no event; resolving it records a transition without discarding either historical value. Every present event persists its full deterministic alternative membership, so a resolved conflict remains distinguishable from sequential values during replay. Complete responses mark previously present coordinates omitted from that response absent. A failed parse writes nothing.

`CacheStore.fact_history` binds the store to its existing SQLite connection. Existing watcher companyfacts calls invoke ingestion before their legacy summary enrichment; this slice does not migrate or remove those summary readers/writers.

## Test plan

Tests use isolated SQLite and decoded fixtures only, with no SEC calls. They verify exact stored content and event streams for unchanged refreshes, correction and amendment replay, partial versus complete omissions, reappearance, malformed responses, source precision and unknown publication evidence. One watcher wiring test proves an existing fetch reaches the same store.

## Acceptance criteria

- [x] Identical fact content does not append content or events when response metadata changes.
- [x] Corrections and distinct accessions produce ordered, reproducible events.
- [x] Partial omissions never establish absence; complete omissions and reappearance do.
- [x] Invalid later entries cannot leave earlier entries partially ingested.
- [x] Source decimals are not float-round-tripped and all supplied concepts are eligible.
- [x] Filing date/accession alone leaves public availability unknown.
- [x] Existing watcher acquisition writes through the existing cache connection.
