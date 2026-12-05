# Share-structure coverage measurement

`python -m eqi.share_coverage` measures, read-only, how often the pure share-structure derivation in [share_derivation.py](../src/eqi/share_derivation.py) can produce a twelve-month issuance ratio from SEC companyconcept facts. It is the first gate of the share-structure work (Kata `ptns`): the store and ingestion tasks start only after the owner accepts this report.

No production measurement is recorded here. The owner runs the commands below and attaches both reports; the tests in [test_share_coverage.py](../tests/test_share_coverage.py) run only on recorded synthetic responses.

## What is measured

The source is a consistent copy of the EQI store. The command opens it read-only with `PRAGMA query_only=1`, never constructs a `CacheStore`, and writes only its recording directory, the cover-CIK list and the report.

- **Universe.** Every CIK in `filing_events`. `--symbols-file` narrows it to CIKs whose stored ticker is in the file (tickers are stripped and upper-cased; an empty file is rejected). No universe is generated.
- **Buckets.** `all`; `recent_reporters`, the CIKs with a 10-K, 10-Q, 10-K/A or 10-Q/A filed in the twelve calendar months up to and including `--as-of` (a leap day clamps to the 28th); and `other_issuers`, everyone else. Each CIK sits in `all` and in exactly one of the other two.
- **Facts per CIK.** Three base tags are read: cover shares (`dei:EntityCommonStockSharesOutstanding`), balance-sheet shares (`us-gaap:CommonStockSharesOutstanding`) and authorized shares (`us-gaap:CommonStockSharesAuthorized`). The source tag is the cover tag when the issuer has any cover fact, else the balance-sheet tag. When a first derivation shows any observation moving more than 20% against its previous baseline, the three split tags are read too: forward (`us-gaap:StockholdersEquityNoteStockSplitConversionRatio1`), reverse (`us-gaap:StockholdersEquityNoteStockSplitConversionRatio1Reverse`) and second ratio (`us-gaap:StockholdersEquityNoteStockSplitConversionRatio2`). The second ratio feeds the shape counts only and is never passed to the derivation.

| Metric | Counts a CIK when |
|---|---|
| `cover` | a cover fact was filed inside the recent window |
| `fallback` | the source tag is the balance-sheet tag and the derivation yields an observation on or before `--as-of` |
| `authorized` | an authorized-shares fact was filed on or before `--as-of` |
| `computable` | the latest observation on or before `--as-of` has a twelve-month ratio; a doubt chain does not count |
| `failed` | a request failed for a reason other than absence |

Each bucket reports `ciks`, the five counts and `<metric>_fraction` for the first four metrics. A fraction is `count / ciks`, or `null` when the bucket is empty. A failed CIK stays in the denominators of its buckets and appears in `errors` with its error type.

## Recording and replaying

`--capture DIR` requests each URL once, with the headers and timeout of `SecClient.fetch_json` (`EQI_SEC_USER_AGENT`, `EQI_SEC_TIMEOUT_SECONDS`), at 8 requests per second through a limiter that is local to this process. It stores the raw response before anything is decoded: `DIR/index.json` maps each URL to `{status, body_file, sha256}`, and the body files sit beside it.

- An HTTP 200 is decoded as a companyconcept document.
- A 404 is absence: the CIK has no facts for that tag, which is not a failure.
- Anything else raises `CoverageFetchError`: a transport error, another status, a 200 that is not a valid document for the requested CIK and tag, or a body that no longer matches its recorded hash.

`--recordings DIR` answers every URL from such a directory and never touches the network. A URL that is not recorded fails that CIK, so a replay of a complete capture should differ from the capture only in `command`, `acquisition` and `cover_ciks.path`.

## Owner run

Take a consistent copy of the source store first, and stop other SEC consumers for the capture: the limiter is per process, and SEC fair access is per IP.

```sh
uv run python -m eqi.share_coverage --db "$SOURCE_COPY" --as-of "$MEASUREMENT_DATE" --capture "$NEW_RECORDINGS" --cover-ciks "$COVER_CIKS" > "$COVERAGE_REPORT"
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
| `multi_period_tag_issuers` | issuers whose forward tags name more than one period |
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
