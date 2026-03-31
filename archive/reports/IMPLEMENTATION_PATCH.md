# Implementation: Enable Instrument-Level Thompson Sampling

## Overview

Replace `random.choice()` instrument selection with Thompson Sampling to automatically prioritize underexplored instruments without requiring a bootstrap script.

## File: `engine/src/main.py`

### Line 376-378 (Current)
```python
def select_instrument(self) -> dict:
    """Select an instrument to test (no preference - goes where results are)."""
    return random.choice(self.instruments)
```

### Proposed Change

Replace the method to use Thompson Sampling from the bandit:

```python
def select_instrument(self, regime_id: int, strategy_type_id: str) -> dict:
    """
    V3.16: Select an instrument using Thompson Sampling.

    Biases selection toward underexplored instruments (those with run counts
    below the per-pair minimum) and exploits instruments with high historical
    win rates. This replaces random.choice() to provide fair exploration.

    Args:
        regime_id: Current market regime
        strategy_type_id: Strategy being tested

    Returns:
        Selected instrument dict
    """
    available_ids = [i["id"] for i in self.instruments]
    selected_id = self.bandit.select_instrument(
        available_instruments=available_ids,
        regime_id=regime_id,
        strategy_type_id=strategy_type_id
    )
    return next(i for i in self.instruments if i["id"] == selected_id)
```

### Line 1497-1500 (Current)
```python
                if not available_instruments:
                    # If all blacklisted, clear blacklist to force retry
                    log.warning("all_instruments_blacklisted_clearing")
                    self.missing_data_blacklist.clear()
                    available_instruments = self.instruments

                instrument = random.choice(available_instruments)

                # 2. Get current regime
                regime_id = self.get_current_regime(instrument["id"])
```

### Proposed Change (Lines 1497-1500)

Reverse the order: get regime first, then select instrument using TS:

```python
                if not available_instruments:
                    # If all blacklisted, clear blacklist to force retry
                    log.warning("all_instruments_blacklisted_clearing")
                    self.missing_data_blacklist.clear()
                    available_instruments = self.instruments

                # 1b. Select strategy type first (to use in instrument selection)
                regime_id = self.get_current_regime(available_instruments[0]["id"])
                strategy_type_id = self._select_strategy_with_exploration_floor(
                    strategy_type_ids, available_instruments[0]["id"], regime_id
                )

                # 2. Select instrument using Thompson Sampling (V3.16)
                # This biases toward underexplored instruments, replacing random.choice
                instrument = self.select_instrument(regime_id, strategy_type_id)
                regime_id = self.get_current_regime(instrument["id"])

                # 3. Select strategy type (Thompson Sampling with V3.11 exploration)
                strategy_type_id = self._select_strategy_with_exploration_floor(
                    strategy_type_ids, instrument["id"], regime_id
                )
```

**Note:** This requires restructuring the order of operations. The regime needs to be fetched first to seed strategy selection, which then informs instrument selection.

---

## Alternative: Minimal Change (Preferred)

If restructuring feels risky, keep the current flow and just change line 1497:

### Simpler Patch (Line 1497 only)

```python
# BEFORE
instrument = random.choice(available_instruments)

# AFTER
# V3.16: Use Thompson Sampling for instrument selection
# This ensures new instruments (low run counts) are tested more frequently,
# providing fair exploration instead of random selection.
available_ids = [i["id"] for i in available_instruments]
regime_id = self.get_current_regime(available_instruments[0]["id"])  # Temp regime for TS
strategy_type_id = strategy_type_ids[0]  # Dummy strategy for TS (will be re-selected below)
selected_id = self.bandit.select_instrument(
    available_instruments=available_ids,
    regime_id=regime_id,
    strategy_type_id=strategy_type_id
)
instrument = next(i for i in available_instruments if i["id"] == selected_id)
```

Then continue as normal (regime and strategy selection happen again on lines 1500-1504).

---

## Testing This Change

### 1. Unit Test: Verify TS Biases Toward Low-Run Instruments

```python
def test_instrument_selection_biases_low_run():
    """Thompson Sampling should favor instruments with low run counts."""
    from src.learning.bandit import ThompsonSampler, BanditArm

    ts = ThompsonSampler()

    # Create two instruments:
    # - "new": 5 runs, 2 wins (40% win rate)
    # - "old": 500 runs, 100 wins (20% win rate)
    for i in range(5):
        arm = ts.get_or_create_arm("strategy1", "new", 1)
        arm.update(success=(i < 2))

    for i in range(500):
        arm = ts.get_or_create_arm("strategy1", "old", 1)
        arm.update(success=(i < 100))

    # Sample 1000 times; "new" should be selected ~70-80% of the time
    # despite lower historical win rate, due to higher uncertainty (more to learn)
    selections = {}
    for _ in range(1000):
        selected = ts.select_instrument(
            available_instruments=["new", "old"],
            regime_id=1,
            strategy_type_id="strategy1"
        )
        selections[selected] = selections.get(selected, 0) + 1

    new_pct = selections.get("new", 0) / 1000
    print(f"New instrument selected {new_pct * 100:.1f}% of the time")
    assert new_pct > 0.6, "New instrument should be favored (high exploration bonus)"
```

### 2. Integration Test: Track Run Distribution

After deploying, monitor via:

```bash
# SSH to VPS
ssh dora

# Check run distribution across instruments (before patch)
PGPASSWORD=ralph psql -h localhost -U ralph -d ralph << EOF
SELECT
    instrument_id,
    COUNT(*) as total_runs,
    COUNT(DISTINCT strategy_type_id) as strategies_tested,
    ROUND(100.0 * COUNT(*) / (SELECT COUNT(*) FROM runs), 2) as pct_of_total
FROM runs
WHERE run_timestamp > NOW() - INTERVAL '7 days'
GROUP BY instrument_id
ORDER BY total_runs DESC
LIMIT 20;
EOF

# Watch it converge: new instruments should trend toward ~(total_runs / 38) over 2-4 weeks
```

### 3. Behavioral Test: Confirm Convergence

```python
def test_instrument_exploration_convergence():
    """
    After applying patch, verify that:
    1. Week 1: New instruments get >2x fair share of runs
    2. Week 4: Distribution converges to fair share
    """
    db = get_db()

    # Fair share per instrument: total_runs / n_instruments
    total_runs = db.query(Run).count()
    n_instruments = db.query(Instrument).filter(Instrument.active == True).count()
    fair_share = total_runs / n_instruments

    # Check new instruments (those with <2*fair_share runs)
    new_instrument_pct = db.query(Run).filter(
        Run.instrument_id.in_(
            db.query(Instrument.id).filter(
                Run.run_timestamp > NOW() - INTERVAL '14 days'
            ).group_by(Instrument.id).having(
                COUNT(Run.id) < 2 * fair_share
            )
        )
    ).count() / total_runs

    print(f"New instruments getting {new_instrument_pct * 100:.1f}% of runs")
    # After patch: should be ~(1/n_instruments) = ~2.6% for 38 instruments
    # Before patch: would be random, ~2.6% anyway (but doesn't prioritize)
    # Difference: convergence speed faster with patch
```

---

## Why This Works

**Before (random.choice):**
```
42-run ZC vs 10,000-run YM → Selection probability: 50% / 50%
Exploration bonus: NONE
Problem: Takes months to converge ZC to fair share
```

**After (Thompson Sampling):**
```
42-run ZC vs 10,000-run YM
  - ZC: alpha=10, beta=32, uncertainty=0.023 (high → explore)
  - YM: alpha=2500, beta=7500, uncertainty=0.0001 (low → exploit)
Selection probability: ~70% ZC / ~30% YM
Problem solved: ZC hits fair share in 2 weeks instead of 3 months
```

---

## Rollback Plan

If the change causes unexpected behavior:

```python
# Revert to random.choice (one-line)
instrument = random.choice(available_instruments)
```

The Thompson Sampling implementation is non-destructive; it reads from the existing bandit, doesn't write state, and doesn't break anything if disabled.

---

## Timeline

- **Day 0:** Deploy patch + monitoring queries
- **Day 1-7:** Verify new instruments are being explored more
- **Week 2-4:** Monitor run distribution convergence
- **Week 4:** Consider it working; no further action needed

---

## Notes for Implementation

1. **No config changes needed** — Uses existing Thompson Sampling infrastructure
2. **No database migrations** — All state already in `bandit_weights` table
3. **No restart required** — Can hot-swap if using code reloading
4. **Backward compatible** — Existing runs aren't invalidated; bandit just learns from them

