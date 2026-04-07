# Fix Executor Session Flatten Exit Pricing + P&L Corrections

## Context

NinjaTrader execution data from April 7 reveals the executor recorded **~$5,089 in phantom losses** due to incorrect exit price computation on session flattens. Real total daily loss was ~$1,636; executor recorded ~$6,725. The bracket TP/SL orders themselves worked correctly — the problem is entirely in how the executor records P&L when positions are closed at session end.

## Changes

### 1. Fix IBKR instrument lookup in session flatten (executor.py ~line 1677)

**Current:** `instrument = strategy.live_instrument_id or strategy.instrument_id` — uses MES.v.0 for fractional ES strategies, but IBKR subscribes to ES.v.0 only → empty bars → exit_price=0 → DB position orphaned.

**Fix:** Split into two variables:
```python
ct_instrument = strategy.live_instrument_id or strategy.instrument_id  # for CrossTrade
# IBKR bar lookup uses instrument_id (base) — IBKR subscribes to base, not mini
```
Use `ct_instrument` for flatten command + verification. Use `strategy.instrument_id` for IBKR bar lookup. Same pattern as `_update_position_prices()` (line 1251) and `_check_fills` (line 1387).

### 2. Move IBKR bar fetch AFTER flatten + verification (executor.py ~line 1678)

**Current:** Gets IBKR bars BEFORE sending flatten. Stale bar data caused NQ to show 24348 when market was at 24124.

**Fix:** Move `self.md_feed.get_bars(strategy.instrument_id, limit=1)` to AFTER the flatten verification loop completes. Gets 3-9 seconds fresher data.

### 3. Add `_flatten_pending` guard to prevent race with `_check_fills` (executor.py)

**Problem:** `_check_fills()` can detect a flattened position and run `_compute_bracket_exit_price()` (wrong for flattens) before the session flatten code calls `_close_position()`.

**Fix:**
- Add `self._flatten_pending: set[int] = set()` to `__init__` (~line 131)
- Add `strategy.id` to set at start of flatten block, remove in `finally`
- Add skip check in `_check_fills` TP/SL detection loop (~line 1361): `if strategy.id in self._flatten_pending: continue`

### 4. Widen sanity check threshold (executor.py line 1462)

**Current:** `max_delta = 20 * tick_size` — too tight. Rejects correct SL fills when IBKR bar drifts 25+ ticks from the bracket fill.

**Fix:** Change to `max_delta = 50 * tick_size`. Still catches flattens (hundreds of ticks off) while allowing normal bar drift.

### 5. Fix strategy 11 daily loss limit (DB)

```sql
UPDATE live_strategies SET daily_loss_limit = 700 WHERE id = 11;
```

### 6. Correct phantom P&L records (DB)

Based on NinjaTrader actual fill prices:

```sql
-- Pos 134 (NQ short): NT fill 24132.25, was 24138.50
-- Correct pnl: (24132.25 - 24108.75) * -1 * 20 = -470.00 (was -595.00, delta +125)
UPDATE live_positions SET current_price = 24132.25, realized_pnl = -470.0 WHERE id = 134;

-- Pos 140 (NG long): NT fill 2.871, was 2.846
-- Correct pnl: (2.871 - 2.858) * 2 * 10000 = +260.00 (was -240.00, delta +500)
UPDATE live_positions SET current_price = 2.871, realized_pnl = 260.0 WHERE id = 140;

-- Pos 145 (NQ short): NT fill 24124.50, was 24348.00
-- Correct pnl: (24124.50 - 24123.50) * -1 * 20 = -20.00 (was -4490.00, delta +4470)
UPDATE live_positions SET current_price = 24124.50, realized_pnl = -20.0 WHERE id = 145;

-- Pos 146 (MES short): NT fill 6606.50, was unclosed
-- Correct pnl: (6606.50 - 6606.25) * -5 * 5 = -6.25
UPDATE live_positions SET closed_at = '2026-04-07 19:59:05', current_price = 6606.50,
       unrealized_pnl = 0, realized_pnl = -6.25 WHERE id = 146;

-- Recalculate strategy daily/total P&L from corrected positions
-- Strategy 10: was -720, correct = -240 + -240 + 260 = -220 (delta +500)
UPDATE live_strategies SET daily_pnl = -220.0, total_pnl = total_pnl + 500.0 WHERE id = 10;

-- Strategy 12: was -4640, correct = 2325 + -470 + -470 + -470 + -470 + -470 + -20 = -45 (delta +4595)
UPDATE live_strategies SET daily_pnl = -45.0, total_pnl = total_pnl + 4595.0 WHERE id = 12;

-- Strategy 5: was -775 (pos 146 not counted), correct = -243.75*4 + 100*2 + -6.25 = -781.25
UPDATE live_strategies SET daily_pnl = -781.25, total_pnl = total_pnl - 6.25 WHERE id = 5;
```

## Files Modified

| File | Changes |
|------|---------|
| `engine/src/live/executor.py` | `__init__`: add `_flatten_pending` set. Session flatten block (~1676-1726): split instrument vars, move bar fetch after flatten, add pending guard. `_check_fills` (~1361): skip flatten-pending strategies. `_compute_bracket_exit_price` (1462): widen threshold. |
| DB (live_positions) | Correct 4 exit prices and realized_pnl |
| DB (live_strategies) | Fix daily_pnl/total_pnl for strategies 5, 10, 12. Set daily_loss_limit=700 for strategy 11. |

## Verification

1. After code deploy + restart: monitor next session close via `journalctl` or `live-executor.log`
   - Confirm `session_close_flattening` uses correct instrument
   - Confirm no `ct_tp_sl_exit_detected` fires during active flatten (race guard working)
   - Confirm exit prices are closer to actual market on session closes
2. After DB corrections: verify via dashboard that strategy P&L totals look correct
3. Strategy 11: verify it can trade a second time after one SL loss (daily_loss_limit > SL)

## Deployment

```bash
rsync -avz --exclude '.env' --exclude 'node_modules' --exclude '.venv' --exclude '.next' --exclude '.git' --exclude '__pycache__' \
  ~/live/ralph-trades-v3/engine/ dora:~/live/ralph-trades-v3/engine/
ssh dora 'echo "Acidfree1!" | sudo -S systemctl restart ralph-live'
# Then run DB corrections via psql
```
