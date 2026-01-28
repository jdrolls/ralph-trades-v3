# Extending Ralph Trades V3

**Version:** 3.5.2  
**Last Updated:** 2026-01-26

This document explains how to extend the Ralph Trades V3 system with new instruments, strategy types, market regimes, and NinjaScript exports.

---

## Table of Contents

1. [Adding a New Instrument](#adding-a-new-instrument)
2. [Adding a New Strategy Type](#adding-a-new-strategy-type)
3. [Adding NinjaScript Logic for a Strategy](#adding-ninjascript-logic-for-a-strategy)
4. [Adding a New Regime](#adding-a-new-regime)
5. [Adding a New Research Source](#adding-a-new-research-source)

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

### Verification Checklist

- [ ] Instrument appears in `SELECT * FROM instruments`
- [ ] Dashboard shows instrument in dropdown
- [ ] Backtest can fetch data for this instrument
- [ ] Heatmap includes new instrument column

---

## Adding a New Strategy Type

### Prerequisites

Before adding a strategy type, you need:
- Clear entry and exit logic
- Defined parameter schema with valid ranges
- Implementation in Python

### Step 1: Define Parameter Schema

Create a JSON schema that defines what parameters can be tuned:

```json
{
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
```

### Step 2: Insert into Database

```sql
INSERT INTO strategy_types (
    id,
    name,
    description,
    category,
    parameter_schema
) VALUES (
    'rsi_reversion',
    'RSI Mean Reversion',
    'Enter long when RSI oversold, short when overbought. Classic mean reversion.',
    'reversion',
    '{
        "rsi_length": {"type": "int", "min": 7, "max": 21, "default": 14},
        "oversold": {"type": "int", "min": 20, "max": 35, "default": 30},
        "overbought": {"type": "int", "min": 65, "max": 80, "default": 70},
        "tp_ticks": {"type": "int", "min": 50, "max": 500},
        "sl_ticks": {"type": "int", "min": 50, "max": 500}
    }'::jsonb
);
```

### Step 3: Implement the Strategy in Python

Create the strategy logic in `engine/src/core/strategies.py`:

```python
def rsi_reversion_signals(
    data: pd.DataFrame,
    rsi_length: int = 14,
    oversold: int = 30,
    overbought: int = 70,
    **kwargs
) -> pd.DataFrame:
    """
    RSI Mean Reversion Strategy.
    
    Entry:
    - Long when RSI crosses below oversold level
    - Short when RSI crosses above overbought level
    
    Exit:
    - TP/SL based on tick parameters
    """
    rsi = ta.rsi(data['close'], length=rsi_length)
    
    entries_long = rsi.shift(1) > oversold
    entries_long &= rsi <= oversold
    
    entries_short = rsi.shift(1) < overbought
    entries_short &= rsi >= overbought
    
    return pd.DataFrame({
        'entry_long': entries_long,
        'entry_short': entries_short,
    })
```

### Step 4: Register in Strategy Factory

Update the strategy factory to recognize the new type:

```python
# engine/src/core/strategies.py

STRATEGY_REGISTRY = {
    'orb': orb_signals,
    'trend': trend_crossover_signals,
    'mr': mean_reversion_signals,
    'donchian': donchian_breakout_signals,
    'va': value_area_signals,
    'rsi_reversion': rsi_reversion_signals,  # Add here
}

def get_strategy(strategy_type: str):
    if strategy_type not in STRATEGY_REGISTRY:
        raise ValueError(f"Unknown strategy type: {strategy_type}")
    return STRATEGY_REGISTRY[strategy_type]
```

### Step 5: Initialize Bayesian Optimizer Space

The optimizer will automatically build its parameter space from the `parameter_schema` in the database. No additional configuration needed.

### Verification Checklist

- [ ] Strategy appears in `SELECT * FROM strategy_types`
- [ ] `get_strategy('rsi_reversion')` returns the function
- [ ] Backtest runs successfully with default parameters
- [ ] Bayesian optimizer can suggest parameters
- [ ] Dashboard shows strategy in heatmap rows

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
| Add Instrument | 1. INSERT into `instruments` 2. Verify DataBento mapping |
| Add Strategy | 1. Define schema 2. INSERT into `strategy_types` 3. Implement in Python 4. Register in factory |
| Add Regime | 1. INSERT into `regimes` 2. Update detector 3. Backfill history 4. Init bandit weights |
| Add Research Source | 1. Create crawler 2. Register 3. Update prompts |

---

## Troubleshooting

### "Strategy not found" error
- Check `strategy_types` table for the ID
- Verify the strategy is registered in `STRATEGY_REGISTRY`
- Check `active = TRUE` in database

### Bandit not selecting new instrument
- Initialize bandit weights manually (Step 3 in Add Instrument)
- Check instrument has `active = TRUE`

### New regime not triggering
- Verify detection rules in `RegimeDetector`
- Check regime history is being saved
- Verify calendar dates if using calendar triggers

---

**This document should be updated whenever new extension patterns are discovered.**
