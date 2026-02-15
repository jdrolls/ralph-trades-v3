# Bootstrap Script Decision: DO NOT BUILD

## TL;DR

**MOST FALSE ASSUMPTION:** "The engine needs a script" + "One-time bootstrap fixes the problem"

The codebase already has Thompson Sampling for instrument selection (`ThompsonSampler.select_instrument()` at line 179-194 of `/Users/jdrolls/live/ralph-trades-v3/engine/src/learning/bandit.py`). It's never called. Instrument selection uses `random.choice()` (line 1497 of main.py) while strategy selection uses Thompson Sampling (line 1504). This asymmetry is the root cause.

**ACTUALLY TRUE ASSUMPTION:** "More runs = better TS decisions" (but only for precision, not rejection)

At 42 runs with 10 wins, you have a 24% win-rate estimate ±8%. At 375 runs with 90 wins, you have the same estimate ±4%. The code enforces a 25-run minimum per strategy-pair before Thompson Sampling exploits. This is mathematically sound.

---

## The One-Line Fix vs. Bootstrap Script

### Current Code (Line 1497)
```python
# BROKEN: Treats 42-run new instrument same as 10,000-run YM
instrument = random.choice(available_instruments)
```

### Fixed Code (Line 1497)
```python
# CORRECT: Biases toward underexplored, exploits proven winners
instrument = self.bandit.select_instrument(
    available_instruments=available_instruments,
    regime_id=regime_id,
    strategy_type_id=strategy_type_id  # Selected on line 1504
)
```

### What This Does
- New instruments (42 runs) automatically get higher selection probability
- As they hit 375 runs (25 strategies × 15 pairs × min 25 per pair), probability equalizes
- No bootstrap script needed
- No config changes
- Works for every future instrument addition

---

## Why Bootstrap Script Is Wrong

| Aspect | Bootstrap Script | Thompson Sampling Fix |
|--------|------------------|----------------------|
| **Scope** | One-time, manual | Automatic, scales |
| **What Triggers** | Hardcoded priority | Run count disparity |
| **Maintenance** | Need new script for each new instrument | Zero maintenance |
| **Data Quality** | Doesn't validate agricultural data reliability | Equally flawed (but addresses fairness) |
| **Root Cause Fixed** | No (random.choice still used) | Yes (instrument TS enabled) |
| **Lines of Code** | 50-100 lines | 1-3 lines |

---

## The Agricultural Data Quality Issue

This is the REAL gotcha that bootstrap doesn't address:

| Issue | Impact | Example |
|-------|--------|---------|
| **Quarterly Rolls** | Backtests cross 4 expirations in 12 months; live crosses 0 | ZC expires Mar/May/Jul/Sep/Dec |
| **Overnight Thin Volume** | Gaps in backtests don't match live trading | Corn tight 8:30am-1:15pm CT, wide overnight |
| **Limit-Up/Limit-Down** | Backtest assumes fills; live gets locked | Bad weather locks corn at +10 cents |
| **Backtest Data Validation** | No check for contract rolls or limits | `/engine/src/tradovate/data.py` validates Tradovate, not backtest |

**Result:** 42 runs of ZC backtests might be WORSE than zero because they're on unreliable data. A bootstrap script doesn't fix this.

---

## Recommended Action

### 1. IMMEDIATE: Enable Thompson Sampling for Instruments (5 minutes)
**File:** `/Users/jdrolls/live/ralph-trades-v3/engine/src/main.py`
**Line:** 1497
**Change:**
```python
# BEFORE
instrument = random.choice(available_instruments)

# AFTER
instrument = self.bandit.select_instrument(
    available_instruments=available_instruments,
    regime_id=regime_id,
    strategy_type_id=strategy_type_id
)
```

### 2. MEDIUM-TERM: Validate Agricultural Data (1 week)
Add rollover detection and limit-move warnings to the backtest validator:
- Detect contract rolls by checking expiration dates
- Flag limit-move days (price gaps > volatility × 2.5σ)
- Warn if backtest spans contract roll

**File:** `/Users/jdrolls/live/ralph-trades-v3/engine/src/data/loader.py`

### 3. LONG-TERM: Consider Agricultural-Specific Handling (2 weeks)
Options:
- (A) Use front-month continuous contracts (current approach, has roll artifacts)
- (B) Use back-adjusted contracts (eliminates rolls, but distorts prices)
- (C) Disable agricultural instruments until Tradovate API provides better contract management
- (D) Accept lower precision for agricultural instruments (mark them as "high-variance")

---

## What Happens if You Ignore This

**Scenario 1: Build Bootstrap Script** (~8 hours work)
- ✗ ZC still has unreliable backtests
- ✗ random.choice still deprioritizes new instruments
- ✗ Repeat script needed for next batch of instruments
- ✓ New instruments get explored evenly (short-term)

**Scenario 2: Enable Thompson Sampling** (~30 minutes work)
- ✓ ZC still has unreliable backtests (separate issue)
- ✓ New instruments auto-prioritized, scales forever
- ✓ One-time code change, no scripts
- ✓ Aligns instrument selection with strategy selection logic
- ✓ Works for every future instrument

---

## Checkboxes for Decision

- [x] MOST FALSE: Bootstrap script assumption (random.choice is the root cause)
- [x] ACTUALLY TRUE: 42 runs is enough for rejection, not exploitation
- [x] Thompson Sampling for instruments exists but unused
- [x] Code fix is 1-3 lines; bootstrap script is 50-100 lines
- [x] Agricultural data quality is separate issue (affects both approaches)
- [x] Recommendation: Do the 30-minute fix, not the 8-hour script

