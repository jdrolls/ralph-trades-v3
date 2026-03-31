# Ralph Trades V3.10 - Performance Optimization Plan

**Version:** 3.10.0  
**Status:** IMPLEMENTING  
**Created:** 2026-02-01  
**Target:** 6-10x throughput improvement over V3.9

---

## Executive Summary

V3.10 addresses the three remaining performance bottlenecks identified in V3.9:

| Bottleneck | V3.9 Cost | V3.10 Target | Optimization |
|------------|-----------|--------------|--------------|
| Apex Simulation | 2-8s (50-80%) | 0.3-1s | Batched Numba + Early Exit |
| Signal Generation | 0.3-0.5s (15-25%) | 0.03-0.05s | Numba Indicator Library |
| Data Loading | 0.3-0.5s (15-25%) | 0.001s | In-Memory Preload Cache |

**Expected Result:** ~4000-6000 runs/hour (6 workers) vs ~660 runs/hour in V3.9

---

## Implementation Phases

### Phase 1: Data Layer Optimization ✅

**File:** `engine/src/data/loader.py`

1. **In-Memory Cache**: Class-level singleton cache shared across DataLoader instances
2. **Preload at Startup**: Load all 25 instruments into memory once
3. **Session Close Pre-computation**: Store `is_session_close` flags in cache
4. **Zero-Copy Returns**: Return cached DataFrames without copying

**Memory Impact:** ~2-3GB for all instruments (acceptable on 32GB VPS)

### Phase 2: Numba Indicator Library ✅

**File:** `engine/src/indicators/numba_lib.py` (NEW)

JIT-compiled implementations of:
- `ema_numba(close, span)` - 10-20x faster than pandas
- `sma_numba(close, window)` - 10x faster
- `rsi_numba(close, period)` - 15x faster
- `stochastic_numba(high, low, close, k_period, d_period)`
- `atr_numba(high, low, close, period)`
- `bollinger_bands_numba(close, period, std_dev)`
- `donchian_channel_numba(high, low, period)`
- `keltner_channel_numba(high, low, close, period, atr_mult)`

Plus complete signal generators:
- `generate_ema_crossover_signals(close, fast, slow)`
- `generate_rsi_signals(close, period, upper, lower)`
- `generate_breakout_signals(high, low, close, period)`

### Phase 3: Apex Early Exit ✅

**File:** `engine/src/core/apex.py`

1. **Quick Phase 1 Check**: Run 1-contract, 30-day simulation first
2. **Early Exit Threshold**: If PR < 10%, skip full evaluation
3. **Reduced Contract Options**: [0.5, 1.0, 2.0] instead of [0.2, 0.5, 1.0, 2.0, 5.0]

**Expected Savings:** 60-70% of runs exit early (most strategies fail Phase 1)

### Phase 4: Unified Apex Batch Simulation ✅

**File:** `engine/src/core/apex.py`

1. **Single Numba Call**: All contract sizes × all lookback periods in one call
2. **Pre-scaled Profits**: Scale profits array once per contract size
3. **Vectorized Start Indices**: Pre-compute all starting date indices

**Structure:**
```python
@njit(cache=True)
def run_apex_full_batch_numba(
    profits, dates, mae,
    contract_scales,      # [0.5, 1.0, 2.0]
    fees_per_contract,    # [fee*0.5, fee*1.0, fee*2.0]
    start_indices_30,     # For 30-day lookback
    start_indices_90,     # For 90-day lookback  
    start_indices_365,    # For 365-day lookback
    phase_configs,        # [(target, min_days, consistency, mode), ...]
    ...
) -> results_array
```

### Phase 5: Strategy Migration ✅

**Files:** All `engine/src/strategies/*.py`

Migrate each strategy to use Numba indicators:
- [x] `trend.py` - EMA crossover
- [x] `mr.py` - RSI + Z-Score
- [x] `orb.py` - Breakout
- [x] `donchian.py` - Donchian channel
- [x] `keltner.py` - Keltner channel
- [x] `bb_squeeze.py` - Bollinger squeeze
- [x] `stoch_pop.py` - Stochastic
- [x] `session_mom.py` - Session momentum
- [x] `va.py` - Value area
- [x] `trend_mtf.py` - Multi-timeframe trend

---

## Performance Projections

### Per-Run Timing

| Component | V3.9 | V3.10 | Speedup |
|-----------|------|-------|---------|
| Data Loading | 300-500ms | ~1ms | 300x |
| Signal Generation | 300-500ms | 30-50ms | 10x |
| Backtest (Numba) | 100-200ms | 100-200ms | 1x (already optimized) |
| Apex (negative Sharpe) | N/A | N/A | Skip |
| Apex (early exit) | 2-8s | 100ms | 20-80x |
| Apex (full eval) | 2-8s | 300-800ms | 3-10x |
| **Total (typical)** | **3-10s** | **0.3-1s** | **5-10x** |

### Throughput

| Metric | V3.9 | V3.10 | Improvement |
|--------|------|-------|-------------|
| Runs/minute (1 worker) | ~11 | ~60-100 | 6-9x |
| Runs/hour (6 workers) | ~660 | ~4000-6000 | 6-9x |
| Runs/day (6 workers) | ~15,840 | ~100,000+ | 6x |

---

## Technical Details

### Memory Cache Structure

```python
class DataLoader:
    # Singleton cache - shared across all instances in process
    _memory_cache: Dict[str, pd.DataFrame] = {}
    _cache_initialized: bool = False
    
    # Each DataFrame includes:
    # - OHLCV columns
    # - is_session_close: bool (pre-computed)
    # - NumPy arrays accessible via .values
```

### Numba Indicator Signatures

```python
# All return np.ndarray, accept np.ndarray inputs
@njit(cache=True)
def ema_numba(close: np.ndarray, span: int) -> np.ndarray: ...

@njit(cache=True) 
def generate_ema_crossover_signals(
    close: np.ndarray, fast: int, slow: int
) -> Tuple[np.ndarray, np.ndarray]:  # (entry_long, entry_short)
```

### Apex Batch Structure

```python
# Returns shape: (n_contracts, n_phases, n_lookbacks, 4)
# Where 4 = (pass_rate, avg_duration, avg_profit, score)
@njit(cache=True)
def run_apex_full_batch_numba(...) -> np.ndarray: ...
```

---

## Migration Notes

### Breaking Changes
- None - V3.10 is backward compatible

### Cache Invalidation
- Delete `engine/data/nt_exports/cache/*.parquet` to force rebuild with new session close flags
- Memory cache auto-populates on first run

### Configuration
No new environment variables required.

---

## Testing Checklist

- [ ] DataLoader preloads all 25 instruments
- [ ] Memory usage < 4GB after preload
- [ ] Numba indicators match pandas results (within float tolerance)
- [ ] Apex early exit triggers for low-quality strategies
- [ ] Apex batch results match single-simulation results
- [ ] Strategy signals unchanged after Numba migration
- [ ] Full discovery loop runs without errors
- [ ] Throughput improved 5x+ over V3.9

---

## Rollback Plan

If issues arise:
1. Comment out `_preload_all_instruments()` call in DataLoader
2. Strategies fall back to pandas (use_numba=False flag)
3. Apex uses original single-simulation path

---

## Files Modified

| File | Changes |
|------|---------|
| `engine/src/data/loader.py` | In-memory cache, preloading |
| `engine/src/indicators/numba_lib.py` | NEW - All Numba indicators |
| `engine/src/core/apex.py` | Early exit, batch simulation |
| `engine/src/strategies/*.py` | Numba indicator usage |
| `AGENTS.md` | V3.10 documentation |
