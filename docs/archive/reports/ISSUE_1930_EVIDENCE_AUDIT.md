# Issue 1930 evidence audit

Audit date: 2026-09-15. This report records read-only production checks and
does not backfill provenance or claim a historical holdout.

## Current eligible universe

The `evaluation_publisher.inventory_query()` join was applied to `winners` and
`runs`, with matching `optimization_mode`, excluding archived rows and requiring
valid mode, parameters, instrument, strategy, and current edge validation.

| Field/check | Count |
| --- | ---: |
| Inventory rows | 46,921 |
| Eligible rows | 423 |
| Eligible with `created_at` | 423 |
| Eligible with `edge_validated_at` | 423 |
| Eligible with `backtest_start` | 423 |
| Eligible with `backtest_end` | 423 |
| Eligible with `runs.dataset_hash` | 0 |
| Eligible with `runs.dataset_manifest` | 0 |
| Eligible with `runs.provenance` | 0 |
| Eligible with `provenance.dataset.end` | 0 |
| Eligible with `provenance.dataset.start` | 0 |

The eligible population spans `created_at` 2026-03-15 through 2026-09-05,
`edge_validated_at` 2026-07-03 through 2026-09-15, and `backtest_start` dates
2025-03-15 through 2026-09-05. All 423 have `created_at > backtest_end` when
compared as timestamps/dates; this is expected for a run's historical data
cutoff, but does not prove when the source files became available.

## Archived artifact recovery

Discovery still has `/root/1926-evaluation-publication/review.json`. It contains
231 replay rows, inventory count 46,919, source revision
`54367bbbc31ee25554713dbbc5d74436a37996ad`, and an inventory manifest hash.
Every replay has a dataset hash plus file names, sizes, and SHA-256 values in
its nested `dataset_provenance`; every replay also reports
`historical_run_provenance_available: false`. Its sampling policy explicitly
uses complete starts only and excludes recent censored starts.

This artifact proves the exact source snapshot used for that attended replay,
but its dataset end is generally 2026-09-14. It does not record a source-file
receipt/availability time at each historical decision date. Replaying an older
cutoff from these files can therefore be a reproducible posthoc simulation,
but cannot be represented as a no-lookahead historical holdout.

The only current data manifest found on discovery is
`engine/data/nt_exports/manifest.json`, version 1.1, generated 2026-01-29. It
lists source format, timezone, contracts, and instruments, but no per-file
receipt timestamps or historical versions. No dataset/provenance tables exist
in the production public schema; relevant table names are `runs`,
`run_trade_artifacts`, and `evidence_velocity_rollback_manifests`.

## Release gate — under reassessment

The earlier conclusion that historical evidence could not be recovered was
premature: this audit initially missed the local Jarvis source tree and its
73 GB engine-data backup. The missing production provenance fields above remain
confirmed, but they do not establish that a historical experiment is impossible.

Historical source availability, candidate availability, and rule availability
must still be established for each decision date. Filesystem modification times
alone are not immutable receipt records. Corrected equity paths can be recomputed
from suitable archived inputs; absence of stored corrected paths does not itself
rule out reconstruction. No historical holdout has yet been validated.

## Reproduction and archive search

The dated counts above came from this read-only query on `ralph-live` (the
connection wrapper is intentionally omitted):

```sql
WITH e AS (
  SELECT w.created_at, w.edge_validated_at, w.winner_mode,
       r.backtest_start, r.backtest_end, r.dataset_hash,
       r.dataset_manifest, r.provenance
    FROM winners w
    JOIN runs r ON r.id = w.run_id
              AND r.optimization_mode = w.winner_mode
   WHERE w.status <> 'archived'
     AND w.edge_status = 'edge_validated'
     AND w.edge_validated_at IS NOT NULL
     AND w.parameters IS NOT NULL
     AND w.instrument_id IS NOT NULL
     AND w.strategy_type_id IS NOT NULL
)
SELECT COUNT(*),
       COUNT(*) FILTER (WHERE dataset_hash IS NOT NULL),
       COUNT(*) FILTER (WHERE dataset_manifest IS NOT NULL),
       COUNT(*) FILTER (WHERE provenance IS NOT NULL),
       COUNT(*) FILTER (WHERE created_at IS NOT NULL),
       COUNT(*) FILTER (WHERE edge_validated_at IS NOT NULL),
       COUNT(*) FILTER (WHERE backtest_start IS NOT NULL),
       COUNT(*) FILTER (WHERE backtest_end IS NOT NULL)
  FROM e;
```

The `run_trade_artifacts` table has columns `run_id`, `schema_version`, `codec`,
`checksum_sha256`, `byte_size`, `trade_count`, `payload`, `source`, and
`published_at`; none of the 423 eligible run IDs has a matching artifact row.
The 423 eligible `runs.raw_results` values are populated, but none contains the
strings `provenance`, `dataset_manifest`, `dataset_hash`, or `receipt`. The
corresponding `runs.dataset_manifest` count is also zero. The implementation
does define these fields in `engine/src/main.py` and migration
`scripts/migrate_2026-09-08_research_provenance.sql`, confirming that this is
legacy population loss rather than an alternate persisted field name.

The apparent reconstruction alternatives were also checked. All 423 eligible
`runs.raw_results` rows contain a `trades` array (991,890 trade objects total),
but no equity-path field, execution contract, dataset cutoff, or provenance
field. The objects contain aggregate trade fields such as `EntryTime`,
`ExitTime`, and `Profit`; they cannot reproduce corrected intrabar drawdown or
verified transaction-cost/equity-path validation. `winner_fresh_trades` has one
row for each eligible winner and is only the current trailing-window payload
(420 payloads mention transaction costs; none contains MAE/equity paths), so it
cannot reconstruct historical full-window decisions. Historical score rows
can describe observations at their recorded compute times, but cannot supply
the missing corrected equity paths and execution contract required for this
pass/failure comparison. No inference is made from the absence of score rows
before a winner was created.

The read-only archive search checked discovery `/root` for evaluation/review,
manifest, and provenance artifacts; live `/home/ubuntu` for the same patterns;
and the production table catalog for names containing manifest, provenance,
dataset, or run. It found the 231-row review artifact, the current
`engine/data/nt_exports/manifest.json`, and operational money-path backup
manifests. The money-path manifests describe database backup files and do not
provide research dataset receipt history. This documents the checked locations
without claiming an unmounted or off-host backup cannot exist.

## Correction: Jarvis archives recovered

The execution host is Jarvis. An earlier SSH timeout to `jarvis` did not establish
that its archives were inaccessible. The previous statement that the local tree
contained no historical NT dataset copy was incorrect: the data is under
`/home/jdrolls/live/ralph-trades-v3/engine/data`.

Direct inspection also found the 73 GB backup at
`/media/backups/server-first/ralph-trades-engine/data`. The adjacent
`BACKUP_SCOPE.md`, dated 2026-09-05, identifies it as a protection copy of the
Jarvis engine tree. It includes `daily_bars`, `nt_exports`, and `results`.
The archive's NT manifest is version 1.1, generated 2026-01-29. Inspected MNQ and
NQ stitched parquet snapshots cover 2023-12-07 through 2026-04-17 and have
filesystem modification dates of 2026-04-18. Those timestamps are recovery leads,
not proof of decision-time receipt.

A production comparison found 135 of 423 currently eligible rows with
`backtest_end <= 2026-04-17` and `created_at <= 2026-04-18`. This is a possible
reconstruction cohort, not a validated historical candidate universe: historical
edge-validation availability and survivorship must also be checked. Source
identity, backup provenance, and feasible decision/holdout dates remain under
investigation. The broad archive-absence conclusion is withdrawn.
