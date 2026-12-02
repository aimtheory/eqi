# Filing-events soak gate runbook (wave 1)

Kata: apzx (EQI restructure), wave 1 evidence. Spec:
`docs/specs/eqi-restructure-proposal.md` (quantifai-core), Gate section.

Purpose: mechanically verify that, after the dedup deploy, the
`filing_events` rowid frontier moves only with genuinely new
filings/corrections, and that scoring tables keep advancing. Run these
queries **read-only** against the live EQI SQLite store once per day
during the 7-day soak.

All queries are SELECT-only. Open the database read-only:

```sh
sqlite3 "file:/data/ssd_raid0/market-data/eqi/eqi.sqlite?mode=ro&query_only=1"
```

Timestamp columns (`discovered_at`, `created_at`, `effective_from`) are
INTEGER epoch values; the SQL below assumes epoch **seconds**. If the
store stores milliseconds, replace `'unixepoch'` with
`'unixepoch', '/1000'` in the `strftime` calls.

## 1. Daily MAX(rowid) delta on filing_events

```sql
WITH days AS (
    SELECT strftime('%Y-%m-%d', discovered_at, 'unixepoch') AS day,
           MAX(id) AS max_rowid
    FROM filing_events
    GROUP BY day
)
SELECT a.day,
       a.max_rowid,
       a.max_rowid - COALESCE(b.max_rowid, 0) AS rowid_delta
FROM days a
LEFT JOIN days b ON b.day = date(a.day, '-1 day')
ORDER BY a.day;
```

Expected during soak: `rowid_delta` in the hundreds per day, trending
down from the deploy-day burst (see section 3).

## 2. Distinct new accession values per day

```sql
SELECT strftime('%Y-%m-%d', discovered_at, 'unixepoch') AS day,
       COUNT(DISTINCT accession) AS distinct_new_accessions
FROM filing_events
GROUP BY day
ORDER BY day;
```

Expected during soak: hundreds of distinct new accessions per day.
A day where `rowid_delta` is large but `distinct_new_accessions` is
near zero means version churn (re-extracts opening new version rows
without new filings) — that is a soak failure signal.

## 3. Burst exclusion — two one-time windows, NOT soak failures

Exclude exactly two one-time burst windows from the soak verdict; both
are expected consequences of the deployment, not soak failures:

1. **Dedup-deploy first-touch burst.** The first post-deploy re-extract
   of each existing pair inserts once (empty stored `content_hash`
   backfilled lazily at next touch, plus the ticker fix changing
   content identity) — a bounded one-time burst of at most ~646k
   version rows on/around the deploy day.
2. **Resolved-ticker replacement burst.** A second one-time burst when
   real resolved tickers replace the interim CIK-derived hash inputs,
   changing content identity for every affected row once.

Both bursts are one-time per deployment. A burst-shaped day inside
either window is expected; the same shape on any later day is a soak
failure. Record the deploy date and the resolved-ticker cutover date
in the soak log so both windows can be excluded mechanically.

## 4. Scoring tables advance (spec Gate, second clause)

Daily `dilution_scores.created_at` advance:

```sql
SELECT strftime('%Y-%m-%d', created_at, 'unixepoch') AS day,
       COUNT(*) AS scores_created
FROM dilution_scores
GROUP BY day
ORDER BY day;
```

Non-null ticker coverage on recent scores:

```sql
SELECT COUNT(*) AS recent_scores,
       SUM(CASE WHEN ticker IS NOT NULL AND ticker != '' THEN 1 ELSE 0 END)
           AS with_ticker
FROM dilution_scores
WHERE created_at >= strftime('%s', 'now', '-7 days');
```

Expected: `scores_created` advances every soak day, and
`with_ticker` equals `recent_scores` (no NULL/empty tickers on new
rows).

## 5. Step 3 preconditions (owner-gated; quoted from the spec)

Step 3 (prune superseded PIT version history) is **owner-gated** and
must not be started by this runbook or any agent. Its preconditions,
quoted from the spec:

> After steps 1 and 2 are verifiably done (soak gate + durable,
> manifested export proven re-runnable):
>
> 1. Owner lifts `DO_NOT_DELETE_SOURCE_UNTIL_EQI_BACKBEAST_SIGNOFF.txt`
>    on `/data/ssd_raid0/market-data/eqi/` (human action; a new marker /
>    sign-off file records the approval).
> 2. EQI `retention.py` executes the step-1 policy: delete
>    `filing_events` rows where `effective_until IS NOT NULL AND
>    effective_until < now - N days` (order by rowid batches; journal
>    mode unchecked for a 12.79 B-row delete — the runbook holds the
>    batch-sized plan). **N defaults to 90 days** of PIT chain.
> 3. Reclaim physical space: `VACUUM` runs **only with the EQI service
>    stopped and only after the batched deletes**.

This runbook contains no delete or VACUUM instructions. The batched
delete plan and VACUUM strategy live in the step-3 runbook, written
only after the owner lifts the marker file
`DO_NOT_DELETE_SOURCE_UNTIL_EQI_BACKBEAST_SIGNOFF.txt`.
