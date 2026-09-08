# Extending Ralph Trades V3


This document explains how to extend the Ralph Trades V3 system with new instruments, strategy types, market regimes, and NinjaScript exports.

---

## Table of Contents

1. [Adding a New Strategy Type](#adding-a-new-strategy-type)
2. [Adding a Multi-Timeframe Strategy](#adding-a-multi-timeframe-strategy) **(V3.7)**
3. [V3.8 Timeframe Exploration](#v38-timeframe-exploration)
4. [V3.10 Numba Indicators](#v310-numba-indicators) **(NEW)**
5. [Adding a New Instrument](#adding-a-new-instrument)
6. [Adding NinjaScript Logic for a Strategy](#adding-ninjascript-logic-for-a-strategy)
7. [Adding a New Regime](#adding-a-new-regime)
8. [Adding a New Research Source](#adding-a-new-research-source)

---

## Adding a New Strategy Type

### Prerequisites

Before adding a strategy type, you need:
- Clear entry and exit logic
- Defined parameter schema with valid ranges
- Implementation in Python

### Step 1: Create the Strategy File

Create a new file in `engine/src/strategies/`:

```python
# engine/src/strategies/your_strategy.py

from typing import Dict, Union
import pandas as pd
from . import BaseStrategy, extract_df

class YourStrategy(BaseStrategy):
    """Your strategy description."""
    
    name = "your_strategy"
    category = "mean_reversion"  # breakout, trend_following, volatility, momentum, time_based
    required_timeframes = ["1m"]  # Single timeframe for basic strategies
    
    parameter_schema = {
        "rsi_length": {
            "type": "int",
            "min": 7,
            "max": 21,
            "default": 14,
            "description": "RSI lookback period"
        },
        "oversold": {
            "type": "int",
            "min": 20,
            "max": 35,
            "default": 30,
            "description": "Oversold threshold"
        },
        "overbought": {
            "type": "int",
            "min": 65,
            "max": 80,
            "default": 70,
            "description": "Overbought threshold"
        },
        "tp_ticks": {
            "type": "int",
            "min": 50,
            "max": 500,
            "description": "Take profit in ticks"
        },
        "sl_ticks": {
            "type": "int",
            "min": 50,
            "max": 500,
            "description": "Stop loss in ticks"
        }
    }
    
    def generate_signals(
        self, data: Union[pd.DataFrame, Dict[str, pd.DataFrame]], params: dict
    ) -> pd.DataFrame:
        """
        Generate trading signals.
        
        Args:
            data: DataFrame (single TF) or dict of DataFrames (multi-TF)
            params: Strategy parameters
            
        Returns:
            DataFrame with entry_long, entry_short columns indexed on 1m bars
        """
        # Use extract_df for backward compatibility
        df = extract_df(data)
        
        # Calculate indicators
        delta = df['close'].diff()
        gain = delta.where(delta > 0, 0).rolling(window=params['rsi_length']).mean()
        loss = (-delta.where(delta < 0, 0)).rolling(window=params['rsi_length']).mean()
        rs = gain / loss.replace(0, 1e-10)
        rsi = 100 - (100 / (1 + rs))
        
        # Generate signals
        entries_long = (rsi.shift(1) > params['oversold']) & (rsi <= params['oversold'])
        entries_short = (rsi.shift(1) < params['overbought']) & (rsi >= params['overbought'])
        
        return pd.DataFrame({
            'entry_long': entries_long,
            'entry_short': entries_short,
        }, index=df.index)
```

### Step 2: Register in Strategy Registry

Update `engine/src/strategies/__init__.py`:

```python
from .your_strategy import YourStrategy

STRATEGY_REGISTRY = {
    # ... existing strategies
    "your_strategy": YourStrategy(),
}
```

### Step 3: Insert into Database

> **CRITICAL: DB schema must EXACTLY match Python `parameter_schema`.**
> The Bayesian optimizer builds its search space from the DB schema, NOT the Python class.
> If these diverge, the optimizer will explore wrong parameters, and the duplicate checker
> will silently skip runs (zero completed runs, no errors). See V3.15.3 postmortem in
> `docs/KNOWN_ISSUES.md` -- this caused 9/15 strategies to silently fail.

```sql
INSERT INTO strategy_types (
    id,
    name,
    description,
    category,
    parameter_schema
) VALUES (
    'your_strategy',
    'Your Strategy Name',
    'Description of what the strategy does.',
    'mean_reversion',
    '{
        "rsi_length": {"type": "int", "min": 7, "max": 21, "default": 14},
        "oversold": {"type": "int", "min": 20, "max": 35, "default": 30},
        "overbought": {"type": "int", "min": 65, "max": 80, "default": 70},
        "tp_ticks": {"type": "int", "min": 50, "max": 500},
        "sl_ticks": {"type": "int", "min": 50, "max": 500}
    }'::jsonb
);
```

### When You Change `parameter_schema` in Python

If you modify a strategy's `parameter_schema` (add/remove/rename params, change ranges), you **MUST** also:

1. **UPDATE** the DB `strategy_types.parameter_schema` to match
2. **DELETE** the optimizer state: `DELETE FROM optimizer_state WHERE strategy_type_id = 'your_strategy';`
3. **Restart** the engine to pick up the new schema

```sql
-- Example: updating after adding a new parameter
UPDATE strategy_types SET parameter_schema = '{
    "rsi_length": {"type": "int", "min": 7, "max": 21, "default": 14},
    "new_param": {"type": "float", "min": 0.5, "max": 2.0, "default": 1.0},
    "tp_ticks": {"type": "int", "min": 50, "max": 500},
    "sl_ticks": {"type": "int", "min": 50, "max": 500}
}'::jsonb WHERE id = 'your_strategy';

DELETE FROM optimizer_state WHERE strategy_type_id = 'your_strategy';
```

### Verification Checklist

- [ ] Strategy file created in `engine/src/strategies/`
- [ ] Strategy registered in `STRATEGY_REGISTRY`
- [ ] Strategy appears in `SELECT * FROM strategy_types`
- [ ] **DB `parameter_schema` matches Python `parameter_schema` exactly** (V3.15.3)
- [ ] `get_strategy('your_strategy')` returns the instance
- [ ] Backtest runs successfully with default parameters
- [ ] Bayesian optimizer can suggest parameters
- [ ] Dashboard shows strategy in heatmap rows
- [ ] Slippage tier set appropriately (see below)

### Slippage Tiers (V3.15)

Every strategy has a `slippage_tier` attribute that controls execution cost modeling:

| Tier | Eta | Use Case |
|------|-----|----------|
| `"aggressive"` | 0.02 | Scalping with limit orders (~1 tick/side) |
| `"standard"` | 0.05 | Default for most strategies (~2-3 ticks/side) |
| `"pessimistic"` | 0.10 | Breakout/momentum chasing (~4-5 ticks/side) |

```python
class YourStrategy(BaseStrategy):
    name = "your_strategy"
    slippage_tier = "aggressive"  # For scalping strategies
    # ... rest of strategy
```

If omitted, defaults to `"standard"`. Set to `"aggressive"` for high-frequency strategies that use limit orders.

### Automatic Exploration (V3.14.4+)

**Important:** When you add a new strategy, the engine automatically prioritizes exploring it.

The per-instrument exploration floor (V4.0.2, configurable via `RALPH_MIN_TRIALS_PER_INSTRUMENT=375`) ensures:
1. New strategies start with 0 trials on all instruments
2. The engine prioritizes running under-explored strategy-instrument pairs
3. Only after pairs reach the exploration floor does Thompson Sampling take over

**What this means for you:**
- No manual intervention needed after adding a strategy
- The engine will automatically explore the new strategy across all active instruments (~38) before TS dominates
- During this time, the new strategy gets fair coverage across all instruments

**To monitor exploration progress:**
```sql
-- Check new strategy's pair coverage
SELECT instrument_id, COUNT(*) as runs
FROM runs
WHERE strategy_type_id = 'your_strategy'
GROUP BY instrument_id
ORDER BY runs ASC;

-- Check how many pairs are under 25 trials
SELECT COUNT(*) as pairs_under_25
FROM (
    SELECT strategy_type_id, instrument_id, COUNT(*) as runs
    FROM runs
    WHERE strategy_type_id = 'your_strategy'
    GROUP BY strategy_type_id, instrument_id
) p
WHERE runs < 25;
```

---

## Adding a Multi-Timeframe Strategy

**NEW in V3.7:** Strategies can now use multiple timeframes derived from 1-minute data.

**V3.8 Enhancement:** With timeframe exploration enabled, even single-TF strategies can be tested on different timeframes automatically. See [V3.8 Timeframe Exploration](#v38-timeframe-exploration).

### Available Timeframes

| Timeframe | Pandas Freq | Bar Count (NQ) |
|-----------|-------------|----------------|
| 1m | 1min | 755,750 |
| 2m | 2min | 377,860 |
| 5m | 5min | 151,954 |
| 10m | 10min | 76,050 |
| 15m | 15min | 51,131 |
| 30m | 30min | 25,659 |
| 60m | 60min | 13,297 |

### Step 1: Create Multi-Timeframe Strategy

```python
# engine/src/strategies/your_mtf_strategy.py

from typing import Dict, Union
import pandas as pd
from . import BaseStrategy

class YourMTFStrategy(BaseStrategy):
    """Multi-timeframe strategy with HTF trend filter."""
    
    name = "your_mtf"
    category = "trend_following"
    
    # Declare required timeframes - CRITICAL for multi-TF strategies
    required_timeframes = ["1m", "5m", "15m"]
    
    parameter_schema = {
        "fast_period": {"type": "int", "min": 5, "max": 20, "default": 9},
        "slow_period": {"type": "int", "min": 20, "max": 100, "default": 50},
        "htf_trend_period": {"type": "int", "min": 10, "max": 50, "default": 20},
        "tp_ticks": {"type": "int", "min": 50, "max": 500, "default": 200},
        "sl_ticks": {"type": "int", "min": 50, "max": 500, "default": 100},
    }
    
    def generate_signals(
        self, data: Dict[str, pd.DataFrame], params: dict
    ) -> pd.DataFrame:
        """
        Generate signals using multiple timeframes.
        
        Args:
            data: Dict of DataFrames keyed by timeframe ("1m", "5m", "15m")
            params: Strategy parameters
            
        Returns:
            DataFrame indexed on 1m bars with entry_long, entry_short columns
        """
        # Extract each timeframe
        df_1m = data["1m"]
        df_5m = data["5m"]
        df_15m = data["15m"]
        
        # Calculate 15m trend (higher timeframe filter)
        htf_ema = df_15m["close"].ewm(span=params["htf_trend_period"], adjust=False).mean()
        htf_trend = (df_15m["close"] > htf_ema).astype(int) - (df_15m["close"] < htf_ema).astype(int)
        
        # Upsample HTF trend to 1m index using forward-fill
        htf_trend_1m = htf_trend.reindex(df_1m.index, method="ffill")
        
        # Calculate 5m momentum
        df_5m_mom = df_5m["close"].pct_change(5)
        mom_5m_1m = df_5m_mom.reindex(df_1m.index, method="ffill")
        
        # Calculate 1m signals
        fast_ema = df_1m["close"].ewm(span=params["fast_period"], adjust=False).mean()
        slow_ema = df_1m["close"].ewm(span=params["slow_period"], adjust=False).mean()
        
        # Generate entries: 1m crossover + HTF trend filter + 5m momentum
        cross_up = (fast_ema > slow_ema) & (fast_ema.shift(1) <= slow_ema.shift(1))
        cross_down = (fast_ema < slow_ema) & (fast_ema.shift(1) >= slow_ema.shift(1))
        
        entries_long = cross_up & (htf_trend_1m > 0) & (mom_5m_1m > 0)
        entries_short = cross_down & (htf_trend_1m < 0) & (mom_5m_1m < 0)
        
        return pd.DataFrame({
            "entry_long": entries_long.fillna(False),
            "entry_short": entries_short.fillna(False),
        }, index=df_1m.index)
```

### Step 2: Register the Strategy

```python
# In engine/src/strategies/__init__.py

from .your_mtf import YourMTFStrategy

STRATEGY_REGISTRY = {
    # ... existing strategies
    "your_mtf": YourMTFStrategy(),
}
```

### Step 3: How the Data Loading Works

When a strategy declares `required_timeframes`, the backtester automatically:

1. Loads 1-minute data via `DataLoader.get_data()`
2. Calls `DataLoader.get_multi_timeframe_data()` with the required timeframes
3. Passes the resulting dict to `generate_signals()`

```python
# How the backtester calls your strategy (simplified)
from src.data.loader import DataLoader
from src.strategies import get_strategy

loader = DataLoader()
strategy = get_strategy("your_mtf")

# Automatically loads required timeframes
data = loader.get_multi_timeframe_data("NQ", strategy.required_timeframes)
# data = {"1m": df_755k, "5m": df_151k, "15m": df_51k}

signals = strategy.generate_signals(data, params)
```

### Step 4: Testing Your Multi-Timeframe Strategy

```python
# Quick test script
from src.data.loader import DataLoader
from src.strategies import get_strategy

loader = DataLoader()
strategy = get_strategy("your_mtf")

# Load multi-TF data
data = loader.get_multi_timeframe_data("NQ", strategy.required_timeframes)

# Test with default params
params = {k: v.get("default", v["min"]) for k, v in strategy.parameter_schema.items()}
signals = strategy.generate_signals(data, params)

print(f"Total signals: {signals['entry_long'].sum() + signals['entry_short'].sum()}")
print(f"  Longs: {signals['entry_long'].sum()}")
print(f"  Shorts: {signals['entry_short'].sum()}")
```

### Key Considerations for Multi-Timeframe Strategies

1. **Always return 1m-indexed DataFrame** - The backtester expects signals on the 1m timeline
2. **Use forward-fill for upsampling** - `reindex(df_1m.index, method="ffill")` carries the last known HTF value forward
3. **Handle NaN values** - Higher timeframe data will have NaN at the start; use `.fillna(False)` for signals
4. **Declare all required timeframes** - If you need it, declare it in `required_timeframes`
5. **Performance** - Resampling is done on-the-fly, so keep the number of timeframes reasonable (2-4 is typical)

### Example: Reading from the trend_mtf Strategy

See `engine/src/strategies/trend_mtf.py` for a complete working example of a multi-timeframe strategy.

---

## V3.8 Timeframe Exploration

**NEW in V3.8:** Base timeframe is now a Bayesian hyperparameter. The engine automatically explores different timeframes (1m, 5m, 15m) for each strategy, even if the strategy only declares `required_timeframes = ["1m"]`.

### How It Works

1. **Bayesian optimizer** includes `base_timeframe` as a categorical hyperparameter
2. **Engine** resamples 1m data to the suggested timeframe before running backtest
3. **Results** include `base_timeframe` and `required_timeframes` in database
4. **Dashboard** displays timeframe badges throughout the UI

### Configuration

```bash
# Enable timeframe exploration (default: true)
export RALPH_TIMEFRAME_EXPLORATION=true

# Timeframes to explore (default: 1m,5m,15m)
export RALPH_EXPLORATION_TIMEFRAMES=1m,5m,15m
```

### Impact on Strategies

| Strategy Type | Behavior with TF Exploration |
|---------------|------------------------------|
| **Single-TF** (`required_timeframes = ["1m"]`) | Bayesian optimizer may suggest 5m or 15m instead |
| **Multi-TF** (`required_timeframes = ["1m", "15m"]`) | Exploration is **disabled** - uses declared timeframes |

### Database Fields

| Column | Type | Description |
|--------|------|-------------|
| `base_timeframe` | VARCHAR(10) | The primary timeframe used (1m, 5m, 15m) |
| `required_timeframes` | TEXT[] | Array of all timeframes used by the strategy |

### Creating a Timeframe-Aware Strategy

If you want your strategy to behave differently on different timeframes, you can access the base timeframe:

```python
def generate_signals(self, data, params):
    # data is keyed by timeframe
    base_tf = list(data.keys())[0]  # e.g., "5m"
    df = data[base_tf]
    
    # Adjust parameters based on timeframe
    period_multiplier = {"1m": 1, "5m": 3, "15m": 5}.get(base_tf, 1)
    adjusted_period = params["period"] * period_multiplier
    
    # Use adjusted_period in your indicator calculations
    ...
```

### Disabling Timeframe Exploration

For specific strategies that should only run on 1m, set environment variable:

```bash
export RALPH_TIMEFRAME_EXPLORATION=false
```

Or create a multi-TF strategy (even with just one timeframe) to lock it:

```python
class FixedTimeframeStrategy(BaseStrategy):
    required_timeframes = ["1m"]  # With exploration disabled, this is respected
```

---

## V3.10 Numba Indicators

**NEW in V3.10:** All built-in indicators are now JIT-compiled with Numba for 10x faster signal generation. When writing new strategies, prefer using these Numba-accelerated indicators.

### Available Numba Indicators

The `engine/src/indicators/numba_lib.py` module provides these JIT-compiled functions:

| Function | Description | Typical Speedup |
|----------|-------------|-----------------|
| `ema_numba(prices, period)` | Exponential Moving Average | 10-15x |
| `sma_numba(prices, period)` | Simple Moving Average | 10-15x |
| `rsi_numba(prices, period)` | Relative Strength Index | 10-15x |
| `atr_numba(high, low, close, period)` | Average True Range | 10-15x |
| `stochastic_numba(high, low, close, k_period, d_period)` | Stochastic Oscillator | 10-15x |
| `bollinger_numba(prices, period, num_std)` | Bollinger Bands (upper, middle, lower) | 10-15x |
| `donchian_numba(high, low, period)` | Donchian Channel (upper, lower) | 10-15x |
| `keltner_numba(high, low, close, period, atr_mult)` | Keltner Channel (upper, middle, lower) | 10-15x |
| `zscore_numba(prices, period)` | Z-Score | 10-15x |
| `momentum_numba(prices, period)` | Price momentum | 10-15x |

### Signal Generators

For even faster signal generation, use the pre-built signal generators:

| Function | Strategy Type | Returns |
|----------|---------------|---------|
| `generate_trend_signals_numba(...)` | EMA crossover | entry_long, entry_short arrays |
| `generate_mr_signals_numba(...)` | Mean reversion (RSI + Z-Score) | entry_long, entry_short arrays |
| `generate_orb_signals_numba(...)` | Opening Range Breakout | entry_long, entry_short arrays |
| `generate_donchian_signals_numba(...)` | Donchian Channel | entry_long, entry_short arrays |
| `generate_keltner_signals_numba(...)` | Keltner Channel | entry_long, entry_short arrays |
| `generate_bb_squeeze_signals_numba(...)` | Bollinger Squeeze | entry_long, entry_short arrays |
| `generate_stoch_pop_signals_numba(...)` | Stochastic Pop | entry_long, entry_short arrays |

### Usage Pattern with Fallback

All strategies should use the Numba path with a pandas fallback for compatibility:

```python
# engine/src/strategies/your_strategy.py

from typing import Dict, Union
import pandas as pd
import numpy as np
from . import BaseStrategy, extract_df

# Import Numba indicators with fallback
try:
    from src.indicators.numba_lib import ema_numba, rsi_numba
    HAS_NUMBA = True
except ImportError:
    HAS_NUMBA = False

class YourStrategy(BaseStrategy):
    name = "your_strategy"
    category = "trend_following"
    required_timeframes = ["1m"]
    
    parameter_schema = {
        "ema_period": {"type": "int", "min": 10, "max": 50, "default": 20},
        "rsi_period": {"type": "int", "min": 7, "max": 21, "default": 14},
        "tp_ticks": {"type": "int", "min": 50, "max": 500, "default": 200},
        "sl_ticks": {"type": "int", "min": 50, "max": 500, "default": 100},
    }
    
    def generate_signals(
        self, data: Union[pd.DataFrame, Dict[str, pd.DataFrame]], params: dict
    ) -> pd.DataFrame:
        df = extract_df(data)
        
        if HAS_NUMBA:
            # Fast path: Numba JIT-compiled
            close = df["Close"].values.astype(np.float64)
            
            ema = ema_numba(close, params["ema_period"])
            rsi = rsi_numba(close, params["rsi_period"])
            
            # Generate signals using numpy operations
            entry_long = (close > ema) & (rsi < 30)
            entry_short = (close < ema) & (rsi > 70)
            
            return pd.DataFrame({
                "entry_long": entry_long,
                "entry_short": entry_short,
            }, index=df.index)
        
        else:
            # Fallback: Pure pandas (slower but works without Numba)
            ema = df["Close"].ewm(span=params["ema_period"], adjust=False).mean()
            
            delta = df["Close"].diff()
            gain = delta.where(delta > 0, 0).rolling(params["rsi_period"]).mean()
            loss = (-delta.where(delta < 0, 0)).rolling(params["rsi_period"]).mean()
            rs = gain / loss.replace(0, 1e-10)
            rsi = 100 - (100 / (1 + rs))
            
            return pd.DataFrame({
                "entry_long": (df["Close"] > ema) & (rsi < 30),
                "entry_short": (df["Close"] < ema) & (rsi > 70),
            }, index=df.index)
```

### Performance Comparison

| Method | Time per 750k bars | Notes |
|--------|-------------------|-------|
| Pandas (iterative) | 300-500ms | Pure Python, no JIT |
| Numba indicators | 30-50ms | First call includes JIT compile |
| Numba signal generators | 20-30ms | Full pipeline JIT-compiled |

### Best Practices

1. **Always convert to `np.float64`** - Numba functions expect float64 numpy arrays
2. **Handle NaN values** - Numba doesn't handle pandas NaN; use `np.nan` in output
3. **Include fallback** - Not all environments have Numba installed
4. **Use signal generators for common patterns** - They're already optimized
5. **Test with small data first** - JIT compilation happens on first call

### Adding a New Numba Indicator

If you need a custom indicator, add it to `engine/src/indicators/numba_lib.py`:

```python
@jit(nopython=True, cache=True)
def your_indicator_numba(
    prices: np.ndarray, 
    period: int
) -> np.ndarray:
    """Your indicator description."""
    n = len(prices)
    result = np.empty(n, dtype=np.float64)
    result[:period] = np.nan
    
    for i in range(period, n):
        # Your indicator logic here
        result[i] = np.mean(prices[i-period:i])  # Example: SMA
    
    return result
```

Key requirements:
- Use `@jit(nopython=True, cache=True)` decorator
- Accept and return numpy arrays (not pandas)
- Pre-allocate output array
- Use `np.nan` for invalid values (not `None`)
- Avoid Python objects inside the function (pure numpy operations only)

---

## Adding a New Instrument

### Prerequisites

Before adding an instrument, ensure you have:
- DataBento symbol for the instrument
- Tick size and tick value from CME/exchange specs
- Fee information from your broker
- Slippage estimates (conservative)

### Step 1: Insert into Database

```sql
INSERT INTO instruments (
    id,
    symbol,
    tick_size,
    tick_value,
    point_value,
    fee,
    slippage_ticks,
    slippage_pessimistic_ticks,
    default_regime,
    description,
    metadata
) VALUES (
    'SI.v.0',                    -- Unique ID (symbol.version.rollover)
    'SI',                        -- Trading symbol
    0.005,                       -- Tick size
    25.00,                       -- Tick value in USD
    5000.0,                      -- Point value (1 full point)
    1.77,                        -- Round-trip commission
    2,                           -- Normal slippage in ticks
    4,                           -- Pessimistic slippage
    'Trend-Following',           -- Expected behavior
    'Silver Futures',            -- Human-readable name
    '{"exchange": "COMEX", "trading_hours": "6:00 PM - 5:00 PM ET"}'
);
```

### Step 2: Verify the Insert

```sql
SELECT * FROM instruments WHERE id = 'SI.v.0';
```

### Step 3: Initialize Bandit Weights

The system will automatically initialize bandit weights when the instrument is first encountered. However, you can pre-seed them:

```sql
-- Create initial weights for all strategy types
INSERT INTO bandit_weights (strategy_type_id, instrument_id, regime_id, alpha, beta)
SELECT 
    st.id,
    'SI.v.0',
    r.id,
    1.0,  -- Prior alpha
    1.0   -- Prior beta
FROM strategy_types st
CROSS JOIN regimes r
WHERE st.active = TRUE;
```

### Step 4: Update DataBento Configuration

Ensure the DataBento client knows how to fetch data for this symbol. Update `instruments.json` in the quant-analysis skill if you're using the legacy data fetcher:

```json
{
    "SI.v.0": {
        "symbol": "SI",
        "databento": "SI.c.0",
        ...
    }
}
```

### Step 5: Declare the Historical Contract Cycle

If the instrument can be rebuilt from NinjaTrader contract exports, add its
valid delivery-month set to `_VALID_CONTRACT_MONTHS` in
`engine/src/data/loader.py` and assign it to the correct versioned roll-boundary
family there. The loader intentionally fails closed for an undeclared root or
an invalid delivery month; do not use the generic physical-delivery rule as an
implicit default. Bump `HISTORICAL_STITCH_POLICY_VERSION` when changing an
existing boundary or cycle so old and new research datasets remain distinct.

### Verification Checklist

- [ ] Instrument appears in `SELECT * FROM instruments`
- [ ] Dashboard shows instrument in dropdown
- [ ] Backtest can fetch data for this instrument
- [ ] Heatmap includes new instrument column
- [ ] Historical contract months and roll-boundary family are explicitly declared

### Automatic Exploration (V3.14.4)

**Important:** When you add a new instrument, the engine automatically prioritizes exploring it.

The per-instrument exploration floor (V4.0.2, configurable via `RALPH_MIN_TRIALS_PER_INSTRUMENT=375`) ensures:
1. New instruments start with 0 trials for all strategies
2. The engine prioritizes running under-explored strategy-instrument pairs
3. Only after pairs reach the exploration floor does Thompson Sampling take over

**What this means for you:**
- No manual intervention needed after adding an instrument
- The engine will automatically explore all 15 strategies on the new instrument before TS dominates
- During this time, all strategies get fair coverage on the new instrument

**To monitor exploration progress:**
```sql
-- Check new instrument's pair coverage
SELECT strategy_type_id, COUNT(*) as runs
FROM runs
WHERE instrument_id = 'YOUR_INSTRUMENT.v.0'
GROUP BY strategy_type_id
ORDER BY runs ASC;

-- Check how many pairs are under 25 trials
SELECT COUNT(*) as pairs_under_25
FROM (
    SELECT strategy_type_id, instrument_id, COUNT(*) as runs
    FROM runs
    WHERE instrument_id = 'YOUR_INSTRUMENT.v.0'
    GROUP BY strategy_type_id, instrument_id
) p
WHERE runs < 25;
```

---

## Adding NinjaScript Logic for a Strategy

When you add a new strategy type in Python, you must also add corresponding NinjaScript (C#) logic so exported strategies compile in NinjaTrader.

### Location

**File:** `api/src/index.ts`  
**Function:** `getStrategyLogic(strategyType: string, period: number): string`  
**Lines:** ~500-600

### Step 1: Add Case to Switch Statement

```typescript
// In api/src/index.ts, function getStrategyLogic()

case 'your_new_strategy':
  return `            // Your Strategy Description
            double indicator = SomeIndicator(Period)[0];
            
            if (indicator > threshold && Position.MarketPosition == MarketPosition.Flat)
                EnterLong(Contracts, "Long");
            else if (indicator < threshold && Position.MarketPosition == MarketPosition.Flat)
                EnterShort(Contracts, "Short");`;
```

### Step 2: Use Properties Not Private Fields

**Correct:** Use `Period`, `Contracts` (public properties)  
**Wrong:** Use `period`, `contracts` (private fields)

The properties are exposed in the NinjaScript UI and can be changed by users.

### Step 3: Available Indicators

NinjaTrader provides these built-in indicators (no additional imports needed):

| Indicator | Usage |
|-----------|-------|
| `EMA(Close, period)` | Exponential Moving Average |
| `SMA(Close, period)` | Simple Moving Average |
| `RSI(Close, period, smooth)` | Relative Strength Index |
| `ATR(period)` | Average True Range |
| `Bollinger(Close, stdDev, period)` | Bollinger Bands (.Upper, .Middle, .Lower) |
| `Stochastics(periodK, periodD, smooth)` | Stochastic Oscillator (.K, .D) |
| `MACD(fast, slow, smooth)` | MACD (.Default, .Avg, .Diff) |
| `MAX(High, period)` | Highest High |
| `MIN(Low, period)` | Lowest Low |
| `KeltnerChannel(period, offsetMultiplier)` | Keltner Channel (.Upper, .Middle, .Lower) |

### Step 4: Test in NinjaTrader

1. Export a strategy with the new type from the dashboard
2. Save to NinjaTrader strategies folder (synced via Syncthing)
3. Compile in NinjaScript Editor
4. Fix any errors, update TypeScript, redeploy

### Example: Adding Bollinger Bounce Strategy

```typescript
case 'bollinger_bounce':
  return `            // Bollinger Bounce - Mean Reversion at Bands
            double upper = Bollinger(Close, 2, Period).Upper[0];
            double lower = Bollinger(Close, 2, Period).Lower[0];
            double middle = Bollinger(Close, 2, Period).Middle[0];
            
            // Long when price touches lower band
            if (Close[0] <= lower && Position.MarketPosition == MarketPosition.Flat)
                EnterLong(Contracts, "Long");
            // Short when price touches upper band
            else if (Close[0] >= upper && Position.MarketPosition == MarketPosition.Flat)
                EnterShort(Contracts, "Short");`;
```

### Required Using Declarations

The generator automatically includes all required using declarations. If you need additional namespaces, add them to the `generateNinjaScript()` function's template (around line 324).

Current declarations:
```csharp
using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.ComponentModel.DataAnnotations;  // Required for [Range], [Display]
using System.Linq;
using System.Text;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Input;
using System.Windows.Media;
using System.Xml.Serialization;
using NinjaTrader.Cbi;
using NinjaTrader.Gui;
using NinjaTrader.Gui.Chart;
using NinjaTrader.Gui.SuperDom;
using NinjaTrader.Gui.Tools;
using NinjaTrader.Data;
using NinjaTrader.NinjaScript;
using NinjaTrader.Core.FloatingPoint;
using NinjaTrader.NinjaScript.Indicators;  // Required for EMA, RSI, etc.
using NinjaTrader.NinjaScript.DrawingTools;
```

### Verification Checklist

- [ ] Strategy case added to `getStrategyLogic()` switch
- [ ] Uses `Period`, `Contracts` properties (not private fields)
- [ ] Compiles in NinjaTrader without errors
- [ ] Logic matches Python backtester implementation
- [ ] API deployed and tested

---

## Adding a New Regime

### Prerequisites

New regimes should be added when:
- Current 4 regimes don't capture an important market state
- You have a clear detection rule (quantitative, not subjective)
- Historical data shows strategies behave differently in this state

### Step 1: Define the Regime

Document what this regime represents:

| Attribute | Value |
|-----------|-------|
| Name | `FedDay_HighVol` |
| Description | FOMC announcement days with elevated volatility |
| Detection | Calendar (8 FOMC dates) + ATR > 1.5x average |
| Expected Behavior | Mean reversion fails, breakouts succeed |

### Step 2: Insert into Database

```sql
INSERT INTO regimes (
    name,
    description,
    volatility_range,
    trend_direction,
    detection_rules,
    color
) VALUES (
    'FedDay_HighVol',
    'FOMC announcement days with elevated volatility',
    'high',
    'neutral',
    '{
        "type": "calendar_and_volatility",
        "calendar_events": ["FOMC"],
        "volatility_threshold": 1.5
    }'::jsonb,
    '#8B5CF6'  -- Purple
);
```

### Step 3: Update Regime Detector

Modify `engine/src/learning/regime.py` to handle calendar-based regimes:

```python
class RegimeDetector:
    
    FOMC_DATES_2026 = [
        date(2026, 1, 29),
        date(2026, 3, 19),
        date(2026, 5, 7),
        date(2026, 6, 18),
        date(2026, 7, 30),
        date(2026, 9, 17),
        date(2026, 11, 5),
        date(2026, 12, 17),
    ]
    
    def classify_today(self, instrument_id: str, today: date = None) -> int:
        today = today or date.today()
        features = self._calculate_features(instrument_id, today)
        
        # Check calendar overrides first
        if today in self.FOMC_DATES_2026:
            if features['atr_pct'] > features['atr_avg'] * 1.5:
                return self._get_regime_id('FedDay_HighVol')
        
        # Fall back to K-Means classification
        return self._kmeans_classify(features)
```

### Step 4: Backfill Regime History

For the regime to be useful, backfill historical classifications:

```python
# scripts/backfill_regime.py

from datetime import date, timedelta

def backfill_fed_days():
    """Tag historical FOMC days in regime_history."""
    
    fed_regime_id = get_regime_id('FedDay_HighVol')
    
    for fed_date in FOMC_DATES_HISTORICAL:
        for instrument in get_all_instruments():
            # Check if volatility was elevated
            atr = calculate_atr(instrument, fed_date)
            avg_atr = calculate_avg_atr(instrument, fed_date, lookback=20)
            
            if atr > avg_atr * 1.5:
                upsert_regime_history(
                    date=fed_date,
                    instrument_id=instrument,
                    regime_id=fed_regime_id
                )
```

### Step 5: Initialize Bandit Weights

```sql
-- Add weights for all strategy/instrument combos for new regime
INSERT INTO bandit_weights (strategy_type_id, instrument_id, regime_id, alpha, beta)
SELECT 
    st.id,
    i.id,
    (SELECT id FROM regimes WHERE name = 'FedDay_HighVol'),
    1.0,
    1.0
FROM strategy_types st
CROSS JOIN instruments i
WHERE st.active = TRUE AND i.active = TRUE;
```

### Verification Checklist

- [ ] Regime appears in `SELECT * FROM regimes`
- [ ] `RegimeDetector.classify_today()` returns new regime on FOMC days
- [ ] Regime history shows new regime for historical FOMC dates
- [ ] Dashboard regime timeline displays new regime with correct color
- [ ] Bandit weights initialized for new regime

---

## Adding a New Research Source

### Prerequisites

New research sources should:
- Have programmatic access (API or scrapeable)
- Contain quantitative trading content
- Not duplicate existing sources

### Step 1: Create Crawler

Add a new crawler in `research/crawlers/`:

```python
# research/crawlers/quantconnect.py

import httpx
from bs4 import BeautifulSoup

class QuantConnectCrawler:
    """Crawl QuantConnect forum for strategy ideas."""
    
    BASE_URL = "https://www.quantconnect.com/forum"
    
    async def fetch_recent_posts(self, limit: int = 50) -> list[dict]:
        """Fetch recent forum posts with strategy discussions."""
        posts = []
        
        async with httpx.AsyncClient() as client:
            resp = await client.get(f"{self.BASE_URL}/discussions")
            soup = BeautifulSoup(resp.text, 'html.parser')
            
            for post in soup.select('.discussion-item')[:limit]:
                posts.append({
                    'title': post.select_one('.title').text,
                    'url': post.select_one('a')['href'],
                    'source': 'QuantConnect',
                })
        
        return posts
```

### Step 2: Register Crawler

Add to the crawler registry:

```python
# research/crawler.py

from crawlers.arxiv import ArxivCrawler
from crawlers.ssrn import SSRNCrawler
from crawlers.quantconnect import QuantConnectCrawler

CRAWLERS = {
    'arxiv': ArxivCrawler(),
    'ssrn': SSRNCrawler(),
    'quantconnect': QuantConnectCrawler(),  # Add here
}
```

### Step 3: Update Extraction Prompt

If the new source has different content structure, update the extraction prompt:

```markdown
# research/prompts/extract_strategy.md

## Source-Specific Instructions

### QuantConnect Forum
- Posts may contain partial strategies; extract what's available
- Code snippets are in C# or Python
- Look for backtest results in comments
```

### Verification Checklist

- [ ] Crawler can fetch posts without errors
- [ ] Posts are saved to `research_papers` table
- [ ] Extraction prompt handles source-specific format
- [ ] Dashboard research page shows new source

---

## Quick Reference: Common Extensions

| Task | Key Steps |
|------|-----------|
| Add Single-TF Strategy | 1. Create file 2. Register in `__init__.py` 3. INSERT into `strategy_types` |
| Add Multi-TF Strategy | 1. Create file with `required_timeframes` 2. Register 3. INSERT into DB |
| Add Instrument | 1. INSERT into `instruments` 2. Verify DataBento mapping |
| Add Regime | 1. INSERT into `regimes` 2. Update detector 3. Backfill history 4. Init bandit weights |
| Add Research Source | 1. Create crawler 2. Register 3. Update prompts |
| Enable TF Exploration (V3.8) | Set `RALPH_TIMEFRAME_EXPLORATION=true` (default) |
| Disable TF Exploration (V3.8) | Set `RALPH_TIMEFRAME_EXPLORATION=false` |

---

## Troubleshooting

### "Strategy not found" error
- Check `strategy_types` table for the ID
- Verify the strategy is registered in `STRATEGY_REGISTRY`
- Check `active = TRUE` in database

### Multi-timeframe data not loading
- Verify `required_timeframes` is declared correctly
- Check that all requested timeframes are in `VALID_TIMEFRAMES`
- Ensure 1m data exists for the instrument

### Bandit not selecting new instrument
- Initialize bandit weights manually (Step 3 in Add Instrument)
- Check instrument has `active = TRUE`

### New regime not triggering
- Verify detection rules in `RegimeDetector`
- Check regime history is being saved
- Verify calendar dates if using calendar triggers

---

**This document should be updated whenever new extension patterns are discovered.**
