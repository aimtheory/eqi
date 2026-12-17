# Offline SEC source reconciliation v1

Class: architectural. Kata `v9ry`, parent `5z9r`, prerequisite `athk`; Core ADR 0181. Base EQI `c4810bdf4fb3a29ab2f4a42399c6288f9f4f7947`. Owner approval of the amended scope is recorded on `v9ry` (comment 2669) and `5z9r` (2668). The approved contract packet is `sec-source-reconciliation-design.md`, SHA-256 `f7d29344a53cf2f14d0791f1293b7a9a8af900f9c49cf33ce625c70faad45dc8`; its 20-path scope amendment is `sec-source-reconciliation-scope-amendment.md`, SHA-256 `50eba9d2ce9364e8aa5c6bd791c371b0e04ccb712d43a227ff8358e08acdd2aa`. The amendment changes file ownership and local proof order only.

The policy `sec-source-reconciliation-v1` reconciles supplied, bounded source revisions and stages accession-discovery work in the existing EQI SQLite file. Nothing fetches an endpoint. No runtime wiring, deployment, production data access, backfill, external image/PR, new dependency or second store. Stop invoking the internal entry point to roll back exposure; preserve the additive evidence.

## Input and receipt contract

- Daily consumes an explicit complete A revision and successful receipt, reusing original ordinals, role, metadata and observed time; no reparse or new daily data. Standalone A's four-table footprint, API, receipt/replay and parse behavior remain unchanged.
- Quarterly uses `edgar-quarterly-master-v1`, exact closed-quarter locator and explicit New York as-of date, strict whole envelope/rows, original metadata, 128 MiB and 1,000,000 raw-row caps.
- Submissions uses `edgar-submissions-v1`, strict root, recent column arrays, exact same-CIK historical descriptors and top-level historical page columns validated against raw count/date range before dedup. Max 16 MiB/100,000 raw records per object, 256 descriptors and 1,000,000 raw records per sweep. Closure requires every pinned child projection, a later distinct equal-byte root reread even for zero pages, and a sorted page-SHA manifest with a conflict-free union. Missing or invalid unbound pages can be retried with real new observations; changed bound bytes/reread require a new sweep. Child evidence remains valid while root closure is blocked.
- Atom uses `edgar-atom-window-v1`, exact unfiltered locator, role-specific evidence, complete strict feed without DTD/entities, a 2 MiB cap and requested entry count `1..100`. Empty or saturated feeds are only verified windows; omissions convey nothing.
- Supplied outcomes attest whole HTTP 200, no range/redirect or length ambiguity, and independently declared decoded count. Check caps before hashing/decoding and validate all records before staging any. Missing/invalid delivery records failure, not zero or completion. The trust boundary is the supplied attestation, not proof of SEC identity, receipt authenticity, dissemination or freshness.

## SQLite and comparison

Use A's single `BEGIN IMMEDIATE` transaction owner on the explicitly supplied connection. Reject active outer transactions and main/TEMP triggers on the owned/touched tables, qualify `main`, enforce exact writes and reference integrity independently of FK settings, and never update A data, PRAGMAs, legacy filings or fact history. B DDL is opt-in: `sec_recon_objects`, `sec_recon_members`, `sec_recon_observations`, `sec_recon_runs`, `sec_recon_pages`, `sec_recon_work`, `sec_recon_quarter_head`, `sec_recon_quarter_delta`, `sec_recon_receipts`.

Pin immutable observation and intent separately from processing attempts, use stable ordered batches of at most 5,000 keys, and verify durable contiguous frontier and pins before resuming. Same attempt and request returns the immutable original receipt (including its clock); changed reuse fails. Final projection persists members/work/progress, then a final receipt, then the attempt receipt in one transaction. Publication requires an exact member, projection run and observation matching that immutable final receipt; staged rows, attempts, root/PAC receipts and mutable flags cannot witness work. Dedup by accession without losing source-role edges. `first_observed` comes from the first eligible final receipt in commit order, not a staged row or a processing timestamp. Distinguish parsed, distinct, duplicate, accepted/committed, overlap, staged and newly visible counts; keep unknown coverage denominators unknown.

PAC compares explicit verified revisions of the same quarter. Staged deltas are readable only through a successful final comparison; verify old/new row accounting and publish receipt and baseline CAS atomically. Preserve both pins on nonempty-to-empty refusal, and never repoint head on stale, older or repeated inputs. Omission from the named replacement is not public absence, withdrawal, deletion or a discovery-work mutation.

## Exact path and evidence checkpoints

1. This spec; `src/eqi/sec_recon_inputs.py`, `src/eqi/sec_recon_quarter_index.py`, `src/eqi/sec_recon_atom.py`, `src/eqi/sec_submissions_inventory.py`, `tests/test_sec_recon_inputs.py`, `tests/test_sec_recon_submissions_decode.py`, `tests/fixtures/sec_submissions_old_page.json`.
2. `src/eqi/sec_accession_inventory.py` (owner seam only), `src/eqi/sec_source_reconciliation.py`, `src/eqi/sec_recon_daily.py`, `src/eqi/sec_recon_receipts.py`, `src/eqi/sec_recon_projection.py`, `tests/sec_recon_support.py`, `tests/test_sec_recon_projection.py`.
3. `src/eqi/sec_recon_sweep.py`, `tests/test_sec_recon_sweep.py`, `tests/test_sec_source_reconciliation.py`, with stage-3 integration only in the already listed facade, receipt, projection, support and projection-test files.
4. `src/eqi/sec_recon_pac.py`, `tests/test_sec_recon_pac.py`, with stage-4 integration only in the already listed facade, receipt, support and two-node acceptance files.

No other paths. Cap changed/new Python at 250 pure lines per file without exemptions. Red-first suites follow each stage's behavior tests; run the unchanged compatibility set at every checkpoint. From EQI root:

```sh
uv run --locked --offline --extra dev pytest tests/test_sec_recon_inputs.py tests/test_sec_recon_submissions_decode.py
uv run --locked --offline --extra dev pytest tests/test_sec_recon_projection.py
uv run --locked --offline --extra dev pytest tests/test_sec_recon_sweep.py tests/test_sec_recon_projection.py
uv run --locked --offline --extra dev pytest tests/test_sec_recon_pac.py
uv run --locked --offline --extra dev pytest -s tests/test_sec_source_reconciliation.py::test_partial_page_projection_stays_invisible_across_receipt_fault_and_reopen
uv run --locked --offline --extra dev pytest -s tests/test_sec_source_reconciliation.py::test_root_page_gap_then_pac_reconcile
uv run --locked --offline --extra dev pytest tests/test_sec_accession_inventory.py tests/test_daily_index.py tests/test_filings_watcher.py tests/test_filing_event_dedup.py tests/test_sec_fact_history.py tests/test_sec_fact_ingestion_wire_batch.py
uv run --locked --offline --extra dev pytest
uv build --offline
kubectl kustomize k8s/overlays/staging
git diff --check
```

Use isolated real SQLite and independent readers, injected clock, fixture-only delivery and HTTP/socket/DNS guards. Reopen after authorizer-denied page receipt and quarter finalization, then replay exact requests. Run changed-file diagnostics, same-tool base/head comparison for known whole-tree failures, exact committed path and call-path audits and cleanup readback. Save commands, exits and readback evidence outside EQI; seed owns independent exact-head review and forge/registry publication checks.
