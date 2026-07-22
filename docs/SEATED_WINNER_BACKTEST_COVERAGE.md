# Seated-Winner Backtest-History Coverage

*Issue [#1186](https://github.com/jdrolls/ralph-trades-v3/issues/1186).*

The explorer page's **"Current backtest evidence"** panel (`/api/winners/:id/backtest-history`)
renders from a `winner_fresh_trades` payload. That payload is (re)computed by
`scripts/refresh_winner_scores.py`. This doc records **which winners are supposed to
carry a current payload**, how coverage is kept, and how a regression is caught.

## Population that should have current backtest history

**Every winner seated on a `live_strategies` row — regardless of `is_enabled` or
`role` — excluding `status = 'archived'`.** A seat's explorer page stays live (and its
historical P&L stays operationally relevant) even after the seat is disabled, so its
backtest evidence must not freeze. A winner stops being in-scope only when its
`live_strategies` row is deleted or the winner is archived.

Scope decision (issue #1186): **all seated winners**, not just `role='live'` and not an
`is_enabled`-plus-grace-window subset.

## The gap this fixed

`refresh_winner_scores.py --live` hard-filtered `WHERE ls.is_enabled = true`, so any
winner whose seat was disabled stopped refreshing forever. Measured 2026-07-22:

| Population | Count |
|---|---|
| Total winners | 24,602 |
| Winners with any `winner_fresh_trades` row | 168 |
| Seated winners (any `live_strategies` row) | 318 |
| Seated **and** not archived (the in-scope population) | 311 |
| Covered by the old `--live` scope (`is_enabled = true`) | 154 |
| Seated-but-missing a payload (all disabled seats: bench + live + test) | 150 |

The `is_enabled` split was *perfect*: all 154 enabled seats had payloads; all 150 missing
were disabled seats.

## Coverage mechanism

- **`refresh_winner_scores.py --seated`** — selects all seated, non-archived winners
  (superset of `--live`, no `is_enabled` filter) and recomputes each one's score +
  `winner_fresh_trades` payload.
- **`ralph-winner-refresh.timer`** fires **daily Mon–Fri 11:00 UTC** on ralph-discovery
  and runs the `--seated` scope (`ralph-winner-refresh.service`). ~311 winners ≈ a few
  minutes, well inside the 2h `TimeoutStartSec`. (The service description historically
  said "weekly"; the timer has been daily-Mon–Fri since #272 — cadence is already daily.)

## Regression guard

`scripts/health-check.sh` (daily 12:00 UTC) emits a Telegram alert when the count of
seated-and-not-archived winners (the same population `--seated` refreshes) missing a
payload exceeds a floor:

```
SEATED BACKTEST COVERAGE - <missing>/<total> seated winners missing fresh_trades (floor 5); ...
```

Floor = **5** (tolerates a handful of seats transiently in-flight between a fresh seating
and the next refresh; catches any systemic regression such as the scope silently
narrowing back to `is_enabled`-only). The alert logic is the pure `seated_coverage_alert`
helper, covered hermetically by `scripts/__tests__/health_check_seated_coverage.test.sh`.

## Related (split out)

The IBKR price-cache full re-baseline (`ralph-sunday-ibkr-backfill`) can die mid-run and
leave a *fresh-but-shallow* cache that winners then score against. Root-caused during this
investigation as a **systemd 4h `TimeoutStartSec` kill** of the `--days 365` run, invisible
to the freshness-only `ralph-backfill-silent-watchdog` (#223). Tracked separately — see the
follow-up issue linked from #1186.
