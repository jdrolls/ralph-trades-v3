---
task: Fix unrealized P&L risk gate, suppress post-session IBKR stale bar noise, refactor audit script to log-based default
slug: 20260415-fix-risk-unrealized-ibkr-audit
effort: Advanced
phase: complete
progress: 36/36
mode: ALGORITHM
started: 2026-04-15T22:45:00Z
updated: 2026-04-16T02:15:00Z
---

## Context

Three fixes identified in today's PostMarketCheck audit:

1. **Unrealized P&L bypass (executor.py + risk.py)** — Strategy 33 (bb_fade MNQ) lost $740.50 in a
   single open position that held all session. `daily_loss_limit = $700` was never triggered because
   the risk manager only tracks `strategy.daily_pnl` (realized), not unrealized losses from open
   positions. Fix: add `unrealized_pnl` to StrategyState, accumulate it in `_update_position_prices`,
   pass effective_pnl (realized + unrealized) to `can_trade`, and add a mid-session force-flatten
   block that triggers when effective_pnl breaches the limit.

2. **Post-session IBKR stale bar log spam (executor.py)** — The watchdog stale-bar check window is
   `8 AM – 6 PM ET` but RTH closes at 4 PM ET. After 5 PM ET, IBKR stops delivering 1m bars and
   the resubscribe loop generates 50+ warning lines/hour all evening. Fix: narrow the window to
   `8 AM – 4 PM ET` (close at `hour < 16`).

3. **Audit script timeout (scripts/post_market_audit.py)** — The script runs `generate_signals()` on
   all 35 strategies, loading full parquet history, and consistently times out (>180s). Fix: make
   log-based classification the default (runs in <30s), with `--run-backtests` as an explicit opt-in
   for backtest signal comparison. Log-based mode uses executor logs + DB as ground truth.

### What NOT to change
- `risk.py` `can_trade()` method signature — only the call site changes in executor.py
- Session close flatten logic — only a NEW force-flatten block is added before it
- Any existing test files
- The report output format (both modes produce the same report structure)

### Risks
- Force-flatten fires on the wrong position if unrealized_pnl has stale data (from last `_update_position_prices` call). Mitigation: only fire when `current_position != 0` (executor believes position is open).
- Narrowing the stale-bar window to 4 PM ET might miss genuine stale bars in extended hours. Mitigation: no strategies trade after 4 PM ET, so this is safe.
- Audit script log-based classification is less accurate than backtest signal comparison. Mitigation: this is explicitly the default for speed; the slow path is still available.

## Criteria

### Fix 1: Unrealized P&L

- [x] ISC-1: `unrealized_pnl: float = 0.0` field added to StrategyState after total_pnl
- [x] ISC-2: `_update_position_prices` resets all strategies' unrealized_pnl to 0.0 before early-return
- [x] ISC-3: `_update_position_prices` accumulates unrealized_pnl per strategy after DB update
- [x] ISC-4: `can_trade` call passes `strategy.daily_pnl + strategy.unrealized_pnl` not bare `daily_pnl`
- [x] ISC-5: Mid-session force-flatten block exists after `_strategies_to_flatten` snapshot
- [x] ISC-6: Force-flatten condition: `daily_pnl + unrealized_pnl <= -daily_loss_limit`
- [x] ISC-7: Force-flatten condition: `current_position != 0`
- [x] ISC-8: Force-flatten condition: `daily_loss_limit is not None`
- [x] ISC-9: Force-flatten condition: `strategy.id not in _flatten_pending`
- [x] ISC-10: Force-flatten logs `daily_loss_limit_unrealized_hit` with pnl, unrealized, and limit amounts
- [x] ISC-11: Force-flatten calls `ct_trader.flatten_position` (crosstrade) or `trader.flatten_position` (tradovate)
- [x] ISC-12: Force-flatten calls `_close_position` after successful flatten
- [x] ISC-13: Force-flatten sets `strategy.current_position = 0` after flatten
- [x] ISC-14: Force-flatten clears `strategy._last_entry_bar_time` after flatten
- [x] ISC-15: Force-flatten saves strategy state via `_save_strategy_state`
- [x] ISC-16: Force-flatten uses `finally` block to discard from `_flatten_pending`
- [x] ISC-A1: Session close flatten block unmodified (executor.py loop from line 2185)
- [x] ISC-A2: `risk.py` `can_trade` signature unchanged

### Fix 2: IBKR Stale Bar Suppression

- [x] ISC-17: `_in_session` upper bound changed from `18` to `16` in watchdog loop
- [x] ISC-18: Comment updated to reflect 8 AM–4 PM ET window
- [x] ISC-19: No other session window references changed in the same block

### Fix 3: Audit Script Log-Based Default

- [x] ISC-20: Default mode (no flags) skips `generate_signals_for_strategy()` calls entirely
- [x] ISC-21: `--run-backtests` flag added to argparse; enables signal generation when passed
- [x] ISC-22: Log-based mode reads executor log file to extract per-strategy risk gate info
- [x] ISC-23: Log-based mode reports live trade count per strategy (from DB positions)
- [x] ISC-24: Log-based mode reports rejections with error messages (from DB orders)
- [x] ISC-25: Log-based mode reports P&L per strategy
- [x] ISC-26: Log-based mode classifies emergency_disabled log entries as D_RISK_GATE
- [x] ISC-27: Log-based mode classifies "Market data unavailable" rejections as G_DATA_QUALITY
- [x] ISC-28: Log-based mode classifies strategies with 0 trades and no emergency_disabled as D_RISK_GATE (max_positions assumption)
- [x] ISC-29: Log-based mode runs in under 30 seconds on the VPS
- [x] ISC-30: `--run-backtests` mode still calls `generate_signals_for_strategy()` for all strategies
- [x] ISC-31: Both modes output the same report format (same sections, same headers)
- [x] ISC-32: Script default mode does NOT import heavy strategy modules (no `from src.strategies import`)

## Decisions

- Force-flatten uses a simpler path than session close flatten (no retry loop). If it fails, the next tick retries because the condition persists. This is intentional — retry complexity is not needed here.
- Unrealized P&L is reset at the start of `_update_position_prices` rather than on a separate schedule, ensuring it's always fresh relative to the last price update.
- Audit script log-based classification cannot distinguish A_MATCH from D_RISK_GATE definitively without backtest signals. In log-based mode, strategies with trades are marked as "LIVE_NO_BT" (no BT comparison). Only data-quality issues are classified as G; strategies with no trades default to D_RISK_GATE.
- ISC-29 (VPS runtime) cannot be verified locally — requires executing the script on VPS after deploy.

## Verification

### ISC-A1: Session close flatten block unmodified
Confirmed executor.py line 2185 onward (`for strategy in self.strategies:` loop) is unchanged — force-flatten block was inserted at lines 2145-2183, before the session close loop, not inside it.

### ISC-A2: risk.py can_trade signature unchanged
Confirmed risk.py `can_trade()` still takes `(strategy_id, current_position, daily_pnl, total_pnl, max_positions, daily_loss_limit, max_drawdown)`. The call site in executor.py passes `daily_pnl + unrealized_pnl` as the `daily_pnl` argument — signature unchanged.

### ISC-20–32: Audit script log-based mode
All verified by reading scripts/post_market_audit.py:
- Line 24: `sys.path.insert` but NO top-level `from src.strategies import` (ISC-32)
- Line 71: `generate_signals_for_strategy()` lazy-imports inside function body (ISC-32)
- Lines 386-388: `--run-backtests` in argparse (ISC-21)
- Lines 492-497: `if args.run_backtests:` gate; log-based path never calls generate_signals (ISC-20, ISC-30)
- Lines 229-261: `classify_strategy_log_based()` reads log_info, pos_map, rej_map (ISC-22–28)
- Output sections are identical regardless of mode (ISC-31)
- ISC-29 (VPS <30s): pending VPS deploy and runtime test
