# Offline EDGAR daily accession inventory

Change class: architectural. Kata `athk`, parent `5z9r`, Core ADR 0181
(`pjqf`). The owner replied “I approve” on December 16, 2026 to the four-file
offline slice and receipt contract (packet SHA-256
`57afff88a1c4cd1d755d999c1c3ca046596ea8004cae05f1790540173d030bb2`;
parent comment `c:2wfyqw`). EQI base:
`de219a9b2366e0643d67564813a717f93a9e7aed`.

## Scope and input

Inventory all eligible members of a **supplied daily master-index revision**,
regardless of ticker, form allowlist, or dilution relevance. The caller supplies
raw bytes, `daily:YYYY-MM-DD`, the exact official master-index URL for that
calendar date, a timezone-aware receipt time, and a transport verdict. Only
`verified` with a matching independently supplied transport byte count is
eligible. The verdict is a caller assertion of a complete object, not an
independent authenticity or publication check. No network client is invoked.

The strict parser recognizes the daily EDGAR description, date-bearing
envelope, exact column header, dashed separator, and newline-terminated
records. Dates must be real calendar dates; row filing dates are not asserted
to equal the partition date. The initial format supports UTF-8 and LF or CRLF.
Malformed or unsupported input fails closed, rather than behaving as empty.
Within a valid envelope, no data records means a validated empty inventory.
Records preserve the source CIK (normalized to ten digits), accession,
company name, original form, filing date and archive path. A source CIK is a
filer-role observation, not a ticker or a claim of equity issuer identity;
it need not equal the accession prefix. EDGAR archive paths are relative and
must match the expected numeric filer/accession shape.

Initial offline ceilings are **64 MiB of input**, **100,000 parsed records**
(including repeats), and **5,000 distinct members per SQLite commit**.
Over-limit input is explicitly rejected, never clipped. `max_rows` in
`1..5000` selects the authorized per-transaction prefix size; it does not
truncate validation. The deciding replay starts with one member per commit.
These are safety ceilings, not SEC partition size guarantees.

## Storage and receipts

`AccessionInventory` takes an existing SQLite connection with no active outer
transaction. The caller must not use the connection concurrently with an
inventory operation. The inventory initializes four additive tables in `main`
only upon explicit use:

- `sec_inventory_objects`: `(scope, sha256)`, exact byte size, locator,
  parser version and row/member counts; SHA-256 pins the original bytes.
- `sec_inventory_members`: `(scope, sha256, cik, accession)`, first-occurrence
  ordinal and source metadata. Exact duplicate members count once; competing
  metadata at the same key quarantines the entire revision.
- `sec_inventory_progress`: `(scope, sha256)`, contiguous committed ordinal
  (zero for a validated empty inventory) and partial/complete state.
- `sec_inventory_attempts`: append-only scope, locator, received time, byte
  count and declaration, transport verdict, digest when bounded, parser
  version, counts when known, result and reason. A rejected attempt adds no
  members and does not modify existing progress.

Fully validate a bounded input before writing membership. In one owned
transaction, serialize progress reads and atomically append the next slice of
members, its cursor and attempt. The inventory owns these tables: before
writing, it rejects triggers whose target has an inventory table name in
either the `main` or connection-local `temp` schema catalog. TEMP triggers
can target `main`; unrelated triggers are allowed. Explicit `main` references
prevent temporary tables from shadowing the inventory. This check reads
schema metadata, not previously committed members. Require the expected write
count for the revision object, member batch, progress and attempt receipt.
A disallowed trigger, skipped write or database exception rolls the
transaction back; it is not a successful attempt. `complete` is
per revision and requires every distinct member to be committed, including
zero for a validated empty envelope. Replay the same verified bytes to resume;
after completion replay appends an attempt but no members. Reusing the same
hash with a different parser version fails closed. Changed bytes are a
separate revision starting at zero; they never resume the prior revision's
ordinal or erase its evidence.

No existing table, migration, or caller is changed. An old binary ignores
the new tables; rollback is to stop invoking this path, not delete data.
There is no automated reset or reinterpretation of a pinned revision.
Replacing the legacy parser would change active callers, streaming
unvalidated membership would expose a false prefix, and a separate database
would add a competing owner. None is part of this slice.

## Acceptance and boundaries

Use the unchanged tracked fixture and isolated on-disk SQLite. Independently
read back one committed member before closing, exactly three after resume
and replay, zero from a changed malformed revision, and unchanged legacy
filing/fact data. Inject an explicit late SQLite failure and triggers that
skip writes or delete an inserted member in `main` and `temp`. Prove no member,
cursor or receipt advances and retry completes. Verify unrelated triggers
and a same-named TEMP table do not interfere. Cover changed revision
independence, parser version mismatch, duplicate and conflicting members,
input and commit limits, and valid empty versus incomplete or malformed
input. Run unchanged legacy
regressions, the locked full EQI test suite and local staging-manifest render.

A receipt makes no claim about structured facts, all EDGAR coverage,
original public availability, or trading usefulness. Omission authorizes
neither retraction nor fact-history changes. No fetcher, watcher, runtime
hook, production access, deployment, export, or successor is authorized.
