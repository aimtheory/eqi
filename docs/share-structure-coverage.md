# Share-structure coverage measurement

`python -m eqi.share_coverage` measures, read-only, how often the pure share-structure derivation in [share_derivation.py](../src/eqi/share_derivation.py) can produce a twelve-month issuance ratio from SEC companyconcept facts. It is the first gate of the share-structure work (Kata `ptns`): the store and ingestion tasks start only after the owner accepts this report.

No production measurement is recorded here. The owner runs the commands below and attaches both reports; the tests in [test_share_coverage.py](../tests/test_share_coverage.py) run only on recorded synthetic responses.

## What is measured

The source must be a standalone, rollback-journal SQLite copy of the EQI store. The CLI rejects a WAL-format header or any adjacent `-wal`, `-shm`, or `-journal` before opening SQLite or starting capture. It opens accepted copies with `mode=ro` and `PRAGMA query_only=1`. Keep the copy unchanged, with no writers, through capture and replay. Under that precondition, `source.sha256` identifies the entire measured snapshot: all its database state is in the hashed file.

- **Universe.** Every CIK in `filing_events`. `--symbols-file` narrows it to CIKs whose stored ticker is in the file (tickers are stripped and upper-cased; an empty file is rejected). No universe is generated.
- **Buckets.** `all`; `recent_reporters`, the CIKs with a 10-K, 10-Q, 10-K/A or 10-Q/A filed in the twelve calendar months up to and including `--as-of` (a leap day clamps to the 28th); and `other_issuers`, everyone else. Each CIK sits in `all` and in exactly one of the other two.
- **Facts per CIK.** Three base tags are read: cover shares (`dei:EntityCommonStockSharesOutstanding`), balance-sheet shares (`us-gaap:CommonStockSharesOutstanding`) and authorized shares (`us-gaap:CommonStockSharesAuthorized`). The source tag is the cover tag when the issuer has any cover fact, else the balance-sheet tag. When a first derivation shows any observation moving more than 20% against its previous baseline, the three split tags are read too: forward (`us-gaap:StockholdersEquityNoteStockSplitConversionRatio1`), reverse (`us-gaap:StockholdersEquityNoteStockSplitConversionRatio1Reverse`) and second ratio (`us-gaap:StockholdersEquityNoteStockSplitConversionRatio2`). The second ratio feeds the shape counts only and is never passed to the derivation.

| Metric | Counts a CIK when |
|---|---|
| `cover` | a cover fact was filed inside the recent window |
| `fallback` | the source tag is the balance-sheet tag and the derivation yields an observation on or before `--as-of` |
| `authorized` | an authorized-shares fact was filed on or before `--as-of` |
| `computable` | the latest observation on or before `--as-of` has a twelve-month ratio; a doubt chain does not count |
| `failed` | the CIK was not ten ASCII digits, or a request failed for a reason other than absence |

Each bucket reports `ciks`, the five counts and `<metric>_fraction` for the first four metrics. A fraction is `count / ciks`, or `null` when the bucket is empty. A failed CIK stays in the denominators of its buckets and appears in `errors` with its error type.

## Recording and replaying

`--capture DIR` reads only `EQI_SEC_USER_AGENT` and `EQI_SEC_TIMEOUT_SECONDS` from EQI settings. The timeout defaults to 20 seconds and must be finite and positive. New requests use the SEC headers and a local limiter of 8 requests per second.

- Capture saves only HTTP 200 and 404 responses, before decoding. A 404 means absence. A transport failure or another status is not saved; rerunning capture retries that URL. A malformed 200 is saved and will still fail decoding on rerun.
- Resume with the same `DIR`. Capture reuses valid 200 and 404 recordings, and requests URLs again if their bodies are missing, unreadable, oversized, or hash-mismatched, or if an older capture saved a non-final status. A malformed index stops the run; it is not silently reset.
- Use a directory you control, with one capture process at a time. The process holds an exclusive lock on `capture.lock`; the lock is released on exit even though the file remains. Do not remove it to start a second capture.
- The format is unchanged: `index.json` maps each URL to `{status, body_file, sha256}`, and bodies are named `<sha256>.body`. Capture atomically replaces the body first, then atomically replaces the index. An interruption can leave an unreferenced body or temporary file. The index is limited to 256 MiB; capture leaves the old index intact if an update would exceed the limit. Each new answer still rewrites the whole index, so total index-write volume grows quadratically as new URLs are added.

`--recordings DIR` reads only and takes no capture lock. It never touches the network or repairs recordings. An unrecorded URL or an unusable body fails that CIK. Bodies must be regular files (not symlinks), at most 64 MiB, and match their recorded digest. Replay the completed capture to compare report contents; `command`, `acquisition` and `cover_ciks.path` can differ.

## Owner run

Start from a consistent backup exported by the normal store backup procedure. If that backup is in WAL mode, use SQLite's backup API on the **exported backup**, including its matching WAL if present, to create a new local file. On the new file only, run `PRAGMA journal_mode=DELETE`, verify it returns `delete`, and close the connection. Use the resulting file as `$SOURCE_COPY` once no sidecars remain. Do not copy just the main file from a live WAL database, delete sidecars to pass the check, or change the live store's journal mode.

Stop other SEC consumers for the capture: the limiter is per process, and SEC fair access is per IP.

For capture, place the source database (`--db`) and any `--symbols-file` outside the writable `--capture` directory. Keep both the supplied input entries and their symlink targets outside that tree. Read-only replay with `--recordings` does not impose this input-placement rule.

Keep `--cover-ciks` outside the recording directory and separate from the source database, its sidecars, and the symbols file. Use a separate path for each redirected JSON report as well: the shell opens `>` destinations before the CLI can check its arguments.

```sh
uv run python -m eqi.share_coverage --db "$SOURCE_COPY" --as-of "$MEASUREMENT_DATE" --capture "$NEW_RECORDINGS" --cover-ciks "$COVER_CIKS" > "$COVERAGE_REPORT"
```

Check `all.failed` and `errors` even when the command exits 0. After an interruption or a transient failure, rerun with the same source, date, symbol selection and capture directory. Replay only once `all.failed` is zero. If a saved 200 consistently fails decoding, investigate before accepting the report; rerunning alone will reuse the same bytes.

```sh
uv run python -m eqi.share_coverage --db "$SOURCE_COPY" --as-of "$MEASUREMENT_DATE" --recordings "$NEW_RECORDINGS" --cover-ciks "$REPLAY_CIKS" > "$REPLAY_REPORT"
```

The report is JSON on stdout with exit 0. A bad argument, an unreadable source, an empty symbols file or an unwritable output prints one line to stderr and exits non-zero.

| Field | Content |
|---|---|
| `as_of`, `recent_since`, `symbols`, `command`, `code_commit` | the run's inputs; `code_commit` is the checkout the package ran from, or `unknown` |
| `source` | resolved path and SHA-256 of the source store |
| `all`, `recent_reporters`, `other_issuers` | the buckets |
| `bars` | the two bars below, on `recent_reporters` |
| `shapes` | the assumption counts below |
| `shape_breakdowns` | per-issuer split periods and counts of each first/second ratio combination |
| `issuers` | per measured CIK: `cik`, `source_tag`, the number of `observations` filed on or before `--as-of`, and the `latest` of those rows, or `null` when there are none |
| `errors` | `cik` and `error_type` of each failed CIK |
| `cover_ciks` | `count`, `sha256` and `path` of the cover-CIK list |
| `acquisition` | `started_at` and `finished_at` in UTC, and the `requests` count |

Dates are ISO text and decimals are exact strings, so two reports compare field by field.

The cover-CIK list holds every CIK with any cover fact, one ten-digit CIK per line, sorted. The counting sweep takes it as its CIK file, and the read-contract cutover waits for a non-null observation for at least 80% of the CIKs on it.

## The two bars

Both are evaluated on `recent_reporters`. `pass` is `null` when that bucket is empty.

| Bar | Minimum | Holds when |
|---|---|---|
| `cover` | 0.9 | at least 90% of recent reporters filed a cover share count in the window |
| `computable` | 0.8 | at least 80% of recent reporters get a twelve-month ratio |

Below either bar, only the owner can rule to continue.

## Assumption shapes

`shapes` counts the facts that stress the split-corroboration assumptions. Interval counts come from each observation's own previous interval, on the chain as known at that observation's filing date. Every interval count is evaluated at that filing date, so a tag first filed after an interval's later observation is not counted at interval level and the interval counts are lower bounds.

`shape_breakdowns.split_periods` lists each observed forward or reverse tag value by `cik`, `tag`, then numeric `value`. Each row gives `distinct_periods` (unique start/end pairs) and `non_overlapping_groups` (connected groups of overlapping intervals; touching endpoints overlap and a missing start is treated as the end for grouping).

`shape_breakdowns.second_ratio_pairs` lists `first_ratio`, `second_ratio`, and `occurrences`, sorted numerically by first and then second ratio. Each occurrence is one issuer, filing accession, and period end where both values appear. Repeated copies of the same value in that group count once; if multiple values appear on either side, each matching combination counts once. The existing `shapes.second_ratio_pairs` still counts groups, so it can be smaller than the sum of combination occurrences. Values and ratios are exact decimal strings.

Five groups need an owner ruling before the recomputation tasks start whenever they are above zero:

| Count | The data shows |
|---|---|
| `disjoint_period_issuers` | one forward split value reported over periods that do not overlap; two different values over disjoint periods do not count |
| `forward_fraction_facts`, `forward_fraction_intervals` | a fraction on the forward tag |
| `inverted_remainder_intervals`, `remainder_rows` | an inverted tag with a remainder of 0.25 or more |
| `first_one_second_other_pairs` | a first ratio of exactly 1 beside a second ratio other than 1 |
| `reverse_tag_facts` | any fact on the reverse tag |

A ruling that changes the interval derivation needs this measurement rerun on the amended module, with the bars reapplied. The second ratio is measurement-only and is never an input to the derivation.

The other counts describe the data without a ruling attached:

| Count | The data shows |
|---|---|
| `duration_tag_facts` | forward- or reverse-tag facts that carry a period start |
| `multi_period_tag_issuers` | issuers with at least one forward tag value reported for more than one distinct period, even if those periods overlap |
| `multi_value_tag_issuers` | issuers whose forward tags carry more than one value |
| `second_ratio_pairs` | filings and periods with both a first and a second ratio |
| `reverse_tag_issuers` | issuers with any reverse-tag fact |
| `forward_fraction_in_band` | fraction-tag intervals whose residual lies within 1% of 1 |
| `forward_tag_on_fall_intervals` | intervals a forward whole-number tag drives although the count fell |
| `inverted_intervals`, `inverted_rows` | intervals and observations flagged `split_tag_inverted` |
| `flat_after_tagged_move_pairs` | tag events sitting on an interval whose count stayed within 1% of flat while the previous interval moved within 1% of the event's value or of its reciprocal: a split tagged over a later period |
| `withheld_reverse_candidates` | distinct CIK, accession and period keys withheld as reverse-split candidates |
| `implausible_series_facts`, `latest_implausible_issuers` | series facts of one or below, and issuers whose latest series fact is one or below |
| `unresolved_large_moves` | observations moving more than 20% against the previous baseline with no previous-baseline ratio |
