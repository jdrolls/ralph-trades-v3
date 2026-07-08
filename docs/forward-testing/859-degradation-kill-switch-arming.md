# Issue #859 — Degradation Kill-Switch Arming Record

Date: 2026-07-07
Host: `ralph-live`

## Decision

Armed the degradation auto-disable flag on `ralph-live`:

```env
RALPH_DEGRADATION_AUTO_DISABLE=true
```

No service restart was performed. `ralph-winner-reeval.service` was inactive after the 2026-07-07 nightly fire, and `ralph-winner-reeval.timer` will load the updated environment on its next scheduled run.

## Observe-soak evidence

The observe-only re-eval path fired cleanly across multiple daily runs before arming:

| Eval date | Total | Evaluated | Eval errors | Degraded | Insufficient comparable data | Transitions | Armed |
|---|---:|---:|---:|---:|---:|---:|---|
| 2026-07-03 | 44 | 44 | 0 | 0 | 44 | 0 | false |
| 2026-07-04 | 43 | 43 | 0 | 7 | 36 | 7 | false |
| 2026-07-05 | 44 | 44 | 0 | 14 | 30 | 7 | false |
| 2026-07-06 | 45 | 45 | 0 | 14 | 31 | 0 | false |
| 2026-07-07 | 44 | 44 | 0 | 10 | 34 | 0 | false |

The later fires were stable enough to arm:

- no `winner_reeval_ALL_FAILED` events;
- no eval errors in the daily summaries;
- thin-window winners were suppressed as `insufficient_comparable_data`, not falsely transitioned;
- transition count dropped to zero after the initial candidates were already flagged;
- the latest hard-persistent live candidates had zero open positions at arming time.

## Expected next-fire effect

If the next re-eval produces the same latest hard-persistent verdicts, four currently live seats are eligible for orphan-safe demotion:

| Live strategy ID | Name | Strategy | Instrument | Execution status | Open positions | Latest hard evidence |
|---:|---|---|---|---|---:|---|
| 210 | Golden Eagle-0b12 | trend_mtf | ES.v.0 | execution_verified | 0 | profit ratio -0.244, Sharpe -7.26 |
| 278 | Scarlet Monk-f2cd | donchian | CL.v.0 | grandfathered | 0 | profit ratio -0.021, Sharpe -4.67, Apex ratio 0.053 |
| 341 | Thunder Tiger-86ba | orb | MCL.v.0 | grandfathered | 0 | profit ratio -0.035, Sharpe -6.61, Apex ratio 0.000 |
| 363 | Cosmic Dragon-7b25 | orb | MCL.v.0 | grandfathered | 0 | profit ratio -0.006, Sharpe -0.73, Apex ratio 0.017 |

The demotion path remains guarded by `demote_live_strategy()`, including the open-position orphan guard.

## Verification commands used

- `journalctl --user -u ralph-winner-reeval.service --since "2026-07-02 00:00"`
- `SELECT eval_date::date, COUNT(*), COUNT(*) FILTER (WHERE degradation_flag) FROM winner_performance ...`
- latest hard-candidate query joining `winner_performance`, `winners`, `live_strategies`, and `live_positions`
- `grep -E "^RALPH_DEGRADATION_AUTO_DISABLE=" engine/.env`
- `systemctl --user list-timers ralph-winner-reeval.timer --no-pager`

Closes #859.
