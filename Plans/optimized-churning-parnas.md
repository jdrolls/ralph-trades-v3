# Plan: Fix Missing Instruments in ApexPhaseSimulator.INSTRUMENT_CONFIG

## Context

The backtesting engine logs `unknown_instrument_using_defaults` for 6A (Australian Dollar) — and investigation reveals **6J (Japanese Yen) and MBT (Micro Bitcoin) are also missing**. When instruments aren't in `INSTRUMENT_CONFIG`, the Apex simulator falls back to ES defaults (tick_size=0.25, point_value=50.0). For 6A this means point_value of 50 instead of 100,000 — a **2,000x error** in P&L calculation. All backtest results for these instruments are garbage.

**Damage scope:**
- 6A: 2,537 runs with wrong config (no winners discovered — likely because scores were nonsensical)
- 6J: 3,734 runs with wrong config
- MBT: 0 runs yet (but active, would hit same issue)

**Secondary finding:** `engine/src/apex.py` is dead code — nothing imports it. Only `engine/src/core/apex.py` is used (imported by `main.py` and `winner_reeval.py`).

## Changes

### 1. Add missing instruments to `engine/src/core/apex.py` INSTRUMENT_CONFIG

Add 6A, 6J, and MBT with values matching the `instruments` DB table:

```python
# Currencies (after M6A entry, ~line 832)
"6A": {
    "tick_value": 10.0,
    "point_value": 100000.0,
    "fee": 1.77,
    "slippage_ticks": 2,
    "micro_equivalent": "M6A",
},
"6J": {
    "tick_value": 6.25,
    "point_value": 12500000.0,
    "fee": 1.77,
    "slippage_ticks": 2,
},
# Crypto
"MBT": {
    "tick_value": 0.5,
    "point_value": 0.1,
    "fee": 2.50,
    "slippage_ticks": 2,
},
```

### 2. Archive invalid 6A/6J runs and purge optimizer state

Since all 6A and 6J backtest runs used ES defaults, their scores are meaningless. The Bayesian optimizers trained on this corrupted data need to be reset.

```sql
-- Purge optimizer state for 6A and 6J (forces clean re-exploration)
DELETE FROM optimizer_state WHERE instrument_id IN ('6A.v.0', '6J.v.0');

-- No winners to archive (none discovered), but verify:
SELECT COUNT(*) FROM winners WHERE instrument_id IN ('6A.v.0', '6J.v.0') AND status = 'discovered';
```

### 3. Sync `engine/src/apex.py` (dead code cleanup — optional)

`engine/src/apex.py` is never imported. Two options:
- **A)** Delete it (clean, but changes scope)
- **B)** Leave it (it's harmless dead code)

Recommend **B** — minimal scope, not causing any issues.

### 4. Deploy

```bash
rsync -avz --exclude 'node_modules' --exclude '.venv' --exclude '.next' --exclude '.git' \
  --exclude '__pycache__' --exclude '.env' \
  ~/live/ralph-trades-v3/engine/ dora:~/live/ralph-trades-v3/engine/

# Run SQL on VPS
ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -c \"DELETE FROM optimizer_state WHERE instrument_id IN ('6A.v.0', '6J.v.0');\""

# Restart engine (separate commands per gotcha #4)
ssh dora "systemctl --user stop ralph-engine"
ssh dora "systemctl --user start ralph-engine"
```

## Verification

1. Watch logs for 6A/6J runs — should see `instrument_config_loaded` instead of `unknown_instrument_using_defaults`
2. Confirm no more unknown instrument warnings: `journalctl --user -u ralph-engine -f | grep unknown_instrument`
3. Verify new 6A runs have sensible scores (not ES-scale P&L)

## Files Modified

| File | Change |
|------|--------|
| `engine/src/core/apex.py` | Add 6A, 6J, MBT to INSTRUMENT_CONFIG |

## Out of Scope (noted for follow-up)

- 7 instruments (ZS, ZL, ZW, ZC, ZM, MET, 6S) are `active=true` in DB but have no data — should be `active=false` per CLAUDE.md gotcha #28. They're also missing from INSTRUMENT_CONFIG but it doesn't matter until they have data.
- `engine/src/apex.py` is dead code (never imported) — cleanup deferred.
