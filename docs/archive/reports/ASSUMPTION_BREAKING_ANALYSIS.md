# Assumption Breaking Analysis: Bootstrap Script for New Instruments

**Context:** 7 new instruments (5 agriculture: ZC, ZS, ZW, ZM, ZL; 1 crypto: MET; 1 currency: 6S) are at ~42-44 runs. The proposal is to create a bootstrap script to prioritize these instruments until they reach a minimum run count.

---

## ASSUMPTION #1: "All 38 instruments deserve equal exploration"
### STATUS: FALSE (Mostly true, but incomplete framing)

**The Claim:** Random selection treats all instruments equally, so all should be tested.

**The Reality:**
- The codebase uses `random.choice(available_instruments)` at line 1497 of `/Users/jdrolls/live/ralph-trades-v3/engine/src/main.py`
- This selection happens **before** Thompson Sampling (strategy selection uses TS at line 1504)
- But there IS a data quality dependency: agricultural futures (ZC, ZS, etc.) have documented issues
  - **Quarterly contract rolls** (not continuous like equity indices)
  - **Overnight volume thins dramatically** (Asian hours have minimal participation)
  - **Limit-up/limit-down rules** (prevent normal gap-fill patterns)
  - **Lower tick liquidity** than currencies or indices

**Why This Is Partially True:** The current system DOES attempt equal exploration through:
1. Per-pair minimum of 25 runs (line 405: `ralph_min_trials_per_pair = 25`)
2. Global minimum of 200 runs per strategy (line 89: `ralph_min_trials_per_strategy = 200`)
3. These apply to ALL instruments equally

**The Gotcha:** Equal exploration assumes equal DATA QUALITY. Agricultural futures backtests are unreliable because:
- Rolls create artificial gaps (old contract → new contract on expiration)
- Limit-move days truncate realistic price action
- Overnight thin volume creates bid-ask distortions that don't match intraday reality

**Verdict:** This assumption is partially true but incomplete. The system treats instruments equally, but it's agnostic to whether the underlying data is reliable.

---

## ASSUMPTION #2: "More runs = better TS decisions"
### STATUS: TRUE BUT THRESHOLD-DEPENDENT

**The Claim:** 42 runs is insufficient for Thompson Sampling to make good decisions about instrument win rates.

**The Math:**
- Thompson Sampling uses Beta distributions: `alpha = successes + 1`, `beta = failures + 1`
- Uncertainty = `1.0 / (alpha + beta)` (line 41 of `/Users/jdrolls/live/ralph-trades-v3/engine/src/learning/bandit.py`)
- At 42 runs: If 10 win, alpha=11, beta=32 → uncertainty = 1/43 ≈ 0.023 (2.3% standard deviation)
- At 375 runs: If ~90 win, alpha=91, beta=285 → uncertainty = 1/376 ≈ 0.0027 (0.27% std dev)

**What This Means:**
- 42 runs CAN tell you if an instrument-strategy pair is *obviously bad* (0% win rate)
- 42 runs CANNOT tell you if an instrument is *marginally worse* than another (e.g., 20% vs 30% win rate)
- With 10 successes in 42 runs, you have ~3.2% win rate with ±8% margin of error
- You'd need ~100-150 runs to narrow this to ±4%

**Context from Code:**
- Line 405: `min_per_pair = 25` — This is the hard floor before TS can exploit
- Line 432-437: Once 25 runs per pair exist, TS kicks in
- Line 149-158: Epsilon-greedy (15% forced random exploration) overrides TS sampling anyway

**Verdict:** TRUE, but only for detecting MARGINAL differences. For detecting BAD instruments (0-5% win rate), 42 is adequate. For fine-grained optimization, 42 is insufficient.

---

## ASSUMPTION #3: "The engine needs a script"
### STATUS: FALSE — Change random.choice() is simpler and more robust

**The Claim:** A one-time bootstrap script is the way to prioritize new instruments.

**Why This Is Wrong:**

1. **The Root Cause is random.choice()**
   - Line 1497 of main.py uses `random.choice(available_instruments)`
   - This ignores run counts, meaning a new instrument with 42 runs has EQUAL PROBABILITY of selection as YM with 10,000 runs
   - No exploration bias toward underexplored pairs

2. **The Thompson Sampling Code Path Exists But Isn't Used**
   - Line 179-194 of bandit.py has a `select_instrument()` method that DOES use Thompson Sampling
   - But it's never called in the main loop
   - A one-line fix would be: `instrument = self.bandit.select_instrument(...)`

3. **A Script Solves Once, But Doesn't Scale**
   - If you add 7 more instruments tomorrow, you need another script
   - If you want to prioritize instruments with high regime volatility, script logic becomes complex
   - Structural problem (random.choice) remains unfixed

4. **The Real Problem: No Instrument-Level Thompson Sampling**
   - Strategy selection uses TS (line 1504-1506)
   - Instrument selection does NOT (line 1497)
   - This is asymmetrical and leaves exploration on the table

**The Fix (3 lines of code):**
```python
# CURRENT (line 1497):
instrument = random.choice(available_instruments)

# BETTER (use bandit):
instrument = self.bandit.select_instrument(
    available_instruments=available_instruments,
    regime_id=regime_id,
    strategy_type_id=strategy_type_id  # Just selected above
)
```

This would automatically:
- Bias selection toward underexplored instruments
- Exploit instruments with historically good win rates
- No bootstrap script needed
- Self-corrects when new instruments are added

**Verdict:** FALSE — A script is a band-aid. The real fix is 3 lines of code enabling existing Thompson Sampling for instruments.

---

## ASSUMPTION #4: "100 or 300 runs is the right number"
### STATUS: FALSE — The floor should be 375 (25 strategies × 15 pairs), not arbitrary thresholds

**The Claim:** We should bootstrap until new instruments hit 100 or 300 runs, then consider them "explored."

**The Math (From Code):**
- Number of active strategies: 15 (from STRATEGY_REGISTRY in `/Users/jdrolls/live/ralph-trades-v3/engine/src/strategies/__init__.py`)
- Per-pair minimum: 25 runs (line 405, config.py)
- Per-instrument minimum: `25 strategies × 25 runs = 625 total`

**But Here's the Problem:**
- The 25-run floor applies to EACH strategy-instrument pair
- If a new instrument has 42 TOTAL runs, it means some pairs have 2-3 runs (not 25)
- Those pairs are still massively underexplored
- Any threshold below 625 leaves instrument in exploration mode

**Real Thresholds from Code (in order of enforcement):**
1. **25 runs per strategy-pair** (line 405: `ralph_min_trials_per_pair`)
   - Enforced FIRST by line 414-428
   - If ANY strategy-pair is under 25, random.choice picks an underexplored one
2. **200 runs per strategy** (line 89: `ralph_min_trials_per_strategy`)
   - Global minimum, enforced via line 439-453
   - Largely obsolete (rarely hits before per-pair minimum)

**For a new instrument to be "fair game":**
- Must have ≥25 runs for EVERY strategy (implies ≥375 total if exploring uniformly)
- Not achievable with 42 runs unless only 1-2 strategies have been tested

**Verdict:** FALSE — 100 or 300 is arbitrary. The structural minimum is 25 × 15 = **375 runs**, and any threshold below this still leaves the instrument underexplored (some pairs at 1-2 runs).

---

## ASSUMPTION #5: "Backtest data quality is equivalent across all instruments"
### STATUS: FALSE — Agricultural futures have structural data quality issues

**The Claim:** Backtests are equally reliable for ZC, YM, ES, GC, 6S, etc.

**Why This Is Wrong:**

1. **Contract Rolls** (Agricultural-specific)
   - ZC (Corn) expires quarterly: March, May, July, September, December
   - When backtesting 12 months, you cross 4 expirations
   - Gap between old contract and new contract creates artificial price patterns
   - Backtest never matches live trading (you trade the roll)
   - **Code location:** `/Users/jdrolls/live/ralph-trades-v3/engine/src/tradovate/contracts.py` (line 1-50) handles rollover, but backtest loader doesn't

2. **Overnight Volume Thin** (Agricultural specific)
   - Corn futures liquid 8:30am-1:15pm CT (US grain trader hours)
   - From 1:15pm to 8:30am next day: ghost volume, wide spreads
   - Backtest assumes continuous liquidity; live trading faces gaps
   - **Impact:** Overnight stop-losses don't fill at backtest prices

3. **Limit-Up/Limit-Down Rules** (Agricultural + Energy)
   - Bad weather in Iowa → corn limits up 10 cents
   - Backtest shows 10-cent move, but you CAN'T trade it (limit-locked)
   - Your stop-loss becomes a forced exit at the limit price
   - **Impact:** Loss magnitude increases, profit-taking impossible

4. **Data Quality Validation Gap**
   - `/Users/jdrolls/live/ralph-trades-v3/engine/src/tradovate/data.py` has validation (line 1-50)
   - But backtest loader doesn't validate against contract rolls or limit moves
   - No warning if ZC backtest includes a limit-move day

5. **What the Docs Admit**
   - `/Users/jdrolls/live/ralph-trades-v3/docs/RUNBOOK.md`: "All 38 instruments are active... Currency futures (6A, 6C, 6J, M6E, 6B, 6S) may still have high no-trades rates"
   - Agricultural instruments not explicitly mentioned, but same risk
   - `/Users/jdrolls/live/ralph-trades-v3/docs/KNOWN_ISSUES.md`: "6B and 6S are also active. These may still produce 100% no-trades."

**Verdict:** FALSE — Backtest data quality is NOT equivalent. Agricultural futures have 3 structural issues (rolls, overnight thin volume, limit moves) that don't exist for equity indices or major forex pairs. A 42-run sample on unreliable data might be WORSE than zero runs.

---

## ASSUMPTION #6: "One-time bootstrap fixes the problem"
### STATUS: FALSE — The issue is structural (random.choice), not temporary

**The Claim:** Run a script once, new instruments hit the floor, then we're done.

**Why This Is Wrong:**

1. **New Instruments Will Be Added Again**
   - V4.0 PRD added 7 new instruments; next quarter will add more
   - If you hardcode a script for current instruments, you'll forget next time
   - Or run the same script twice (inefficient)

2. **The Root Cause Remains**
   - random.choice() still doesn't prioritize underexplored instruments
   - 6 months from now, you might add ZW, ZM, ZL (more agri)
   - Same problem, same "need a script" solution
   - This is an endless band-aid

3. **Config Changes Don't Persist**
   - Even if you hardcode priorities, they're not in git
   - Worker restart resets priorities (workers cache config at startup)
   - A script output is disposable; code changes are permanent

4. **Opportunity Cost**
   - While running a script for 24 hours, older instruments get deprioritized
   - If bootstrap runs ES less often, you miss new winning patterns on ES
   - A structural fix (Thompson Sampling for instruments) balances this automatically

**The Structural Fix:**
```python
# Enable instrument-level Thompson Sampling (line ~1497)
instrument = self.bandit.select_instrument(
    available_instruments=available_instruments,
    regime_id=regime_id,
    strategy_type_id=strategy_type_id
)
```

This ensures:
- New instruments are automatically prioritized until they hit ~375 runs
- Instruments with high historical win rates are exploited
- No script needed, no config changes, no restarts
- Self-corrects for every new instrument added in the future

**Verdict:** FALSE — A one-time script is a symptom treatment. The disease is random.choice().

---

## SYNTHESIS: Which Assumption Is MOST False?

**ASSUMPTION #3 (and #6 combined): "The engine needs a script" and "One-time bootstrap fixes the problem"**

**Why?**
- The Thompson Sampling infrastructure already exists in the codebase (line 179-194, bandit.py)
- It's being used for strategies (line 1504-1506) but NOT for instruments (line 1497)
- Enabling it is a 3-line code change, not a script
- A script is a structural misdiagnosis — the problem is that random.choice() was never replaced

**Evidence:**
1. `ThompsonSampler.select_instrument()` exists but is dead code
2. `select_strategy()` uses it; `select_instrument()` doesn't
3. This asymmetry is the root cause, not missing exploration data
4. Bootstrap script addresses the symptom (low run counts) not the cause (no instrument TS)

---

## Which Assumption Is ACTUALLY True?

**ASSUMPTION #2 (partial): "More runs = better TS decisions" — TRUE FOR MARGIN-LEVEL DIFFERENCES**

**Why?**
- 42 runs with 10 wins = ~24% win rate ±8%
- 375 runs with 90 wins = ~24% win rate ±4%
- Same estimate, ±4% vs ±8% precision
- 42 IS enough to tell you if something is OBVIOUSLY bad (0% win rate in 42 runs)
- 42 is NOT enough to tell you if something is MARGINALLY different (24% vs 32%)

**Context:**
- For rejection, you need low power of bad instruments (few runs okay)
- For exploitation, you need high precision (375+ runs necessary)
- The code uses a two-step process (line 407-437): explore until 25 per pair, then TS
- This is mathematically sound

---

## OVERALL ASSESSMENT

**The Real Problem:** Instrument selection uses `random.choice()` while strategy selection uses Thompson Sampling. This is asymmetrical and leaves exploration on the table.

**The Proposed Fix (Bootstrap Script):** Would prioritize new instruments until arbitrary threshold (100-300 runs), then rely on Thompson Sampling.

**Why This Is Wrong:**
1. Thompson Sampling for instruments already exists but is unused
2. Random.choice treats 42-run and 10,000-run instruments identically
3. The structural floor for fair exploration is 375 runs (25 strategies × 15 pairs), not 100-300
4. A script solves once; new instruments tomorrow require another script
5. Code fix (3 lines) is simpler, more maintainable, and scales

**The Recommendation:**
1. **Short-term:** Enable Thompson Sampling for instruments (change line 1497)
2. **Medium-term:** Remove random.choice from instrument selection entirely
3. **Long-term:** No bootstrap scripts needed; system self-prioritizes underexplored instruments

**Why Not Bootstrap:**
- Masks the real issue (missing instrument-level Thompson Sampling)
- Doesn't scale (new instruments added next quarter = new script needed)
- Agricultural data quality issues (assumption #5) mean low run counts might be WORSE than zero
- The code already has the right solution; we're just not using it

