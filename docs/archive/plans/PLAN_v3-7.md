# Ralph Trades V3.7 "Multi-Timeframe" - Implementation Plan

**Version:** 3.7  
**Status:** COMPLETED  
**Started:** 2026-01-31  
**Completed:** 2026-01-31

---

## Overview

V3.7 "Multi-Timeframe" adds on-the-fly timeframe resampling, enabling strategies to use multiple timeframes (1m, 2m, 5m, 10m, 15m, 30m, 60m) derived from a single source of 1-minute data. This is a foundational capability for building sophisticated multi-timeframe strategies.

---

## Completed Features

### Data Loading Enhancements

| Feature | Description | Status |
|---------|-------------|--------|
| **On-the-fly Resampling** | 1m bars aggregated to 2m, 5m, 10m, 15m, 30m, 60m at runtime | Done |
| **Zero Storage Overhead** | Single source of truth (1m bars), no duplicate data | Done |
| **`get_multi_timeframe_data()`** | New DataLoader method returns dict of DataFrames | Done |
| **`resample_to_timeframe()`** | Proper OHLCV aggregation (first/max/min/last/sum) | Done |
| **`VALID_TIMEFRAMES`** | Enforced set of allowed timeframes | Done |
| **`TIMEFRAME_TO_FREQ`** | Mapping from "5m" to pandas "5min" | Done |

### Strategy Framework Enhancements

| Feature | Description | Status |
|---------|-------------|--------|
| **`required_timeframes`** | Strategies declare what timeframes they need | Done |
| **`extract_df()` Helper** | Backward-compatible data extraction utility | Done |
| **Multi-Timeframe Support in `run_backtest()`** | Uses strategy registry with MTF data loading | Done |
| **All 9 Strategies Updated** | Backward compatible with `extract_df()` | Done |

### New Strategy

| Strategy | Type | Timeframes | Description |
|----------|------|------------|-------------|
| **`trend_mtf`** | trend_following | 1m, 15m | EMA crossover with 15-minute trend confirmation |

---

## Technical Implementation

### Data Resampling

```python
# engine/src/data/loader.py

VALID_TIMEFRAMES = {"1m", "2m", "5m", "10m", "15m", "30m", "60m"}
TIMEFRAME_TO_FREQ = {
    "1m": "1min", "2m": "2min", "5m": "5min",
    "10m": "10min", "15m": "15min", "30m": "30min", "60m": "60min"
}

def resample_to_timeframe(df: pd.DataFrame, timeframe: str) -> pd.DataFrame:
    """Resample 1-minute OHLCV data to target timeframe."""
    freq = TIMEFRAME_TO_FREQ[timeframe]
    return df.resample(freq).agg({
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum",
    }).dropna()

def get_multi_timeframe_data(
    self, instrument_id: str, timeframes: List[str]
) -> Dict[str, pd.DataFrame]:
    """Load 1m data and resample to multiple timeframes."""
    df_1m = self.get_data(instrument_id)
    result = {}
    for tf in timeframes:
        if tf == "1m":
            result[tf] = df_1m
        else:
            result[tf] = resample_to_timeframe(df_1m, tf)
    return result
```

### Strategy Declaration

```python
# engine/src/strategies/__init__.py

class BaseStrategy(ABC):
    name: str = ""
    category: str = ""
    required_timeframes: List[str] = ["1m"]  # Default to 1m only
    
    @abstractmethod
    def generate_signals(self, data, params: dict) -> pd.DataFrame:
        pass

def extract_df(data) -> pd.DataFrame:
    """Helper for backward compatibility."""
    if isinstance(data, dict):
        return data.get("1m", next(iter(data.values())))
    return data
```

### Multi-Timeframe Strategy Example

```python
# engine/src/strategies/trend_mtf.py

class TrendMTFStrategy(BaseStrategy):
    name = "trend_mtf"
    category = "trend_following"
    required_timeframes = ["1m", "15m"]  # Declares needed timeframes
    
    def generate_signals(self, data, params: dict) -> pd.DataFrame:
        df_1m = data["1m"]
        df_15m = data["15m"]
        
        # Calculate 15m trend filter
        htf_ema_fast = df_15m["close"].ewm(span=params["htf_fast"], adjust=False).mean()
        htf_ema_slow = df_15m["close"].ewm(span=params["htf_slow"], adjust=False).mean()
        htf_trend = (htf_ema_fast > htf_ema_slow).astype(int) - (htf_ema_fast < htf_ema_slow).astype(int)
        
        # Upsample HTF trend to 1m index
        htf_trend_1m = htf_trend.reindex(df_1m.index, method="ffill")
        
        # Generate 1m signals filtered by HTF trend
        # ... (see full implementation in trend_mtf.py)
```

---

## Testing Results

### Resampling Verification (NQ)

| Timeframe | Bars | Reduction |
|-----------|------|-----------|
| 1m | 755,750 | - |
| 2m | 377,860 | 50% |
| 5m | 151,954 | 80% |
| 10m | 76,050 | 90% |
| 15m | 51,131 | 93% |
| 30m | 25,659 | 97% |
| 60m | 13,297 | 98% |

### trend_mtf Strategy Test

```
Total signals: 18,401
  - Longs: 10,326
  - Shorts: 8,075

Signal distribution confirms HTF filter is working:
- Without filter: ~50/50 long/short expected
- With 15m trend filter: 56%/44% shows directional bias
```

### Backward Compatibility

All 9 existing strategies work unchanged:
- `orb`, `trend`, `mr`, `donchian`, `va`, `keltner`, `bb_squeeze`, `stoch_pop`, `session_mom`

---

## File Changes

### Modified Files

| File | Changes |
|------|---------|
| `engine/src/data/loader.py` | Added `resample_to_timeframe()`, `get_multi_timeframe_data()`, constants |
| `engine/src/strategies/__init__.py` | Added `required_timeframes` to `BaseStrategy`, `extract_df()` helper, fixed registry lookup |
| `engine/src/strategies/orb.py` | Added `extract_df()` for backward compatibility |
| `engine/src/strategies/trend.py` | Added `extract_df()` for backward compatibility |
| `engine/src/strategies/mr.py` | Added `extract_df()` for backward compatibility |
| `engine/src/strategies/donchian.py` | Added `extract_df()` for backward compatibility |
| `engine/src/strategies/va.py` | Added `extract_df()` for backward compatibility |
| `engine/src/strategies/keltner.py` | Added `extract_df()` for backward compatibility |
| `engine/src/strategies/bb_squeeze.py` | Added `extract_df()` for backward compatibility |
| `engine/src/strategies/stoch_pop.py` | Added `extract_df()` for backward compatibility |
| `engine/src/strategies/session_mom.py` | Added `extract_df()` for backward compatibility |
| `engine/src/main.py` | Updated `run_backtest()` to use strategy registry with MTF support |
| `AGENTS.md` | Fully rewritten for V3.7 |

### New Files

| File | Description |
|------|-------------|
| `engine/src/strategies/trend_mtf.py` | New multi-timeframe EMA crossover strategy |
| `PLAN_v3-7.md` | This implementation plan |

---

## Strategy Registry (10 total)

| Strategy | Category | Timeframes | Description |
|----------|----------|------------|-------------|
| `orb` | breakout | 1m | Opening Range Breakout |
| `trend` | trend_following | 1m | EMA Crossover |
| `trend_mtf` | trend_following | 1m, 15m | **NEW** EMA with HTF confirmation |
| `mr` | mean_reversion | 1m | RSI/Z-Score Mean Reversion |
| `donchian` | breakout | 1m | Donchian Channel Breakout |
| `va` | mean_reversion | 1m | Value Area Reversion |
| `keltner` | volatility | 1m | Keltner Channel Breakout |
| `bb_squeeze` | volatility | 1m | Bollinger Squeeze Breakout |
| `stoch_pop` | momentum | 1m | Stochastic Pop |
| `session_mom` | time_based | 1m | Asian/London Session Momentum |

---

## Usage Examples

### Load Multi-Timeframe Data

```python
from src.data.loader import DataLoader

loader = DataLoader()

# Single timeframe (backward compatible)
df = loader.get_data("NQ")

# Multi-timeframe
data = loader.get_multi_timeframe_data("NQ", ["1m", "5m", "15m", "60m"])
for tf, df in data.items():
    print(f"{tf}: {len(df)} bars")
# Output:
# 1m: 755750 bars
# 5m: 151954 bars
# 15m: 51131 bars
# 60m: 13297 bars
```

### Create a Multi-Timeframe Strategy

```python
from . import BaseStrategy, extract_df

class MyMTFStrategy(BaseStrategy):
    name = "my_mtf"
    category = "trend_following"
    required_timeframes = ["1m", "5m", "15m"]
    
    parameter_schema = {
        "fast_period": {"type": "int", "min": 5, "max": 20, "default": 9},
        # ...
    }
    
    def generate_signals(self, data, params):
        df_1m = data["1m"]
        df_5m = data["5m"]
        df_15m = data["15m"]
        
        # Use higher timeframes for trend/filter
        # Generate signals on 1m index
        # Return DataFrame indexed on 1m bars
```

---

## Future Work

### Potential V3.8+ Enhancements

1. **More MTF Strategies** - Add more strategies using higher timeframes
2. **Custom Timeframe Combinations** - Allow strategies to use any combination
3. **Intraday Timeframes** - 3m, 4m for specific use cases
4. **Daily/Weekly** - Extend resampling to D, W timeframes

---

## Post-Completion Notes

### Current State (2026-01-31)

- Multi-timeframe infrastructure complete
- `trend_mtf` strategy tested and working
- All 9 existing strategies backward compatible
- Documentation updated (AGENTS.md, PLAN_v3-7.md)

### Deployment

To deploy V3.7 to VPS:

```bash
# Sync all changes
rsync -avz --exclude 'node_modules' --exclude '.venv' --exclude '.next' --exclude '.git' \
  ~/live/ralph-trades-v3/ dora:~/live/ralph-trades-v3/

# Restart engine with new code
ssh dora "cd ~/live/ralph-trades-v3/engine && source .venv/bin/activate && \
  pkill -f 'python3 -m src' || true && \
  POSTGRES_PASSWORD='ralph' nohup python3 -m src.coordinator --workers 5 > engine.log 2>&1 &"
```

---

**End of V3.7 Plan**
