# #990 — score-unscored backlog report

## Before-state correction

This report records the observed state before the #990 code change. It does
not claim that a production backfill has run.

- The firm scorer had four unfinished runs (124–127). On 2026-07-12 it
  computed 1,559 of 8,597 winners but persisted zero because its persist phase
  was deferred until all computation completed and the five-hour service limit
  killed the worker first.
- Firm news scoring is applicable only to Bulenox. Within Bulenox,
  `news_safe` was not scored on 1,025 of 32,450 rows (3.2%), representing 533
  unique winners, including 263 edge-validated winners.
- The 210,128 non-Bulenox `news_safe IS NULL` rows are intentionally
  **not applicable**, not missing work: the scorer only calculates the
  Bulenox lockout exposure and deliberately persists `NULL` for other firms.
- Session scoring was absent for 4,365 unique winners overall, but only 106 of
  4,725 edge-validated winners (2.2%) were unscored. The old default queue was
  oldest-validation-first across every status, so it did not give that eligible
  cohort a timely first pass.
- The reported edge backlog of 10,178 was overstated. The execution backlog is
  4,089: 3,946 discovered rows already carry OOS metrics but remain discovered
  because `oos_trade_count < 20`, and 143 are uncomputable/null. The 3,946 are
  evidence defers awaiting enough OOS observations, not scorer work that can
  be executed away.

## Root cause and fix

`firm_score_worker.py` correctly kept the expensive
`score_winner_all_firms_batched` work outside a database session, but it kept
every computed outcome in memory and performed all writes only at the end.
The service time cap therefore discarded the entire multi-hour run. #990 makes
each winner a compute → short isolated persistence transaction → commit unit.
A failed unit rolls back only that winner, records a persistence failure, keeps
later winners moving, and exits nonzero after telemetry is closed. Telemetry
uses committed counts and subtracts only committed slots from the original
queue, so an internal time cap reports durable remaining work.

The firm queue now places `edge_validated` winners ahead of other statuses,
then keeps the existing unscored/version/stale priority and Apex-score order.
The session default cohort uses the same edge-status bucket first, while
remaining oldest-first within each bucket. Neither change relaxes scoring,
eligibility, or retry/backoff semantics.

## Throughput and one-cycle expectation

Observed firm throughput was 1,559 winners in four hours, approximately 390
winners/hour. At that rate the 533 unique Bulenox-news winners take about 1.4
hours of compute time, so one four-hour backfill cycle should cover the known
unique-winner cohort (subject to ordinary compute errors and rows arriving
while it runs). The worker persists all configured Bulenox account-size slots
for a winner together; the 1,025 rows are therefore not 1,025 independent
backtests.

Observed session throughput was 1,376 processed in 390 seconds: 266 terminal
scores and 865 benign defers. With edge-validated rows first, the 106 currently
unscored edge-validated winners fit in one such cycle. Benign OOS-growth
defers remain eligible only after their existing backoff; that is expected,
not a failure to drain.

## Static-gate measurement SQL

Run the same query before and after the backfill. This is deliberately limited
to `candidate_leaderboard`'s four static gates: `gate_session`, `gate_daily`,
`gate_news_safe`, and `gate_contract_compatible`. It explicitly scopes to
non-Apex **Bulenox** rows and the two configured Bulenox account sizes (50K and
100K); it does not treat other firms' `news_safe` NULLs as failures or as work.

```sql
WITH scoped AS (
    SELECT *
    FROM candidate_leaderboard
    WHERE firm = 'bulenox'
      AND account_size IN (50000, 100000)
)
SELECT
    COUNT(*) AS scoped_rows,
    COUNT(*) FILTER (
        WHERE gate_session = 'passed'
          AND gate_daily = 'passed'
          AND gate_news_safe = 'passed'
          AND gate_contract_compatible = 'passed'
    ) AS static_eligible_rows,
    COUNT(*) FILTER (
        WHERE gate_news_safe = 'not_scored'
    ) AS news_not_scored_rows,
    ROUND(
        100.0 * COUNT(*) FILTER (WHERE gate_news_safe = 'not_scored')
        / NULLIF(COUNT(*), 0),
        2
    ) AS news_not_scored_pct,
    COUNT(*) FILTER (
        WHERE gate_session = 'not_scored'
    ) AS session_not_scored_rows,
    COUNT(*) FILTER (
        WHERE gate_daily = 'not_scored'
    ) AS daily_not_scored_rows,
    COUNT(*) FILTER (
        WHERE gate_contract_compatible = 'not_scored'
    ) AS contract_not_scored_rows
FROM scoped;
```

## Post-merge operations (not run by this change)

On the intended scoring host, after deploying the merged code, run the
Bulenox score backfill. The command is intentionally single-worker: the
edge-first order and incremental commits remove the need for unsafe parallel
writers.

```bash
cd /root/live/ralph-trades-v3
engine/.venv/bin/python scripts/firm_score_worker.py \
  --firm bulenox \
  --account-sizes 50000,100000 \
  --run-mode backfill \
  --max-hours 4
```

Then run the static-gate query above with the host's normal read-only
operational access. Success criterion: `news_not_scored_pct < 10.00` for the
explicit Bulenox/50K+100K scope. If the first bounded run reports remaining
slots, repeat the same command; its committed telemetry is the resume signal.
