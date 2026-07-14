# Strategy Page Documentation

**Status:** DEPLOYED

> **Note:** Score metrics described here use V4.0 terminology (3-phase Apex scores 0-300). V5.0+ uses dual-mode scoring (eval 0-100, PA dollar EV). UI components may show different metrics.

Documentation for the individual strategy detail pages in the Ralph Trades dashboard.

---

## Overview

The strategy detail page (`/explorer/[id]`) provides comprehensive information about a discovered winning strategy. It helps traders:

1. **Understand** what the strategy does
2. **Trust** the backtest results  
3. **Assess** risk before deployment
4. **Export** to NinjaTrader for live trading

---

## Page Structure

### 1. Header
- Strategy name (e.g., "Phantom Sorcerer")
- Strategy type + instrument (e.g., "donchian on SIL")
- Instrument family badge
- **Timeframe badge (V3.8)** - Shows base_timeframe or multi-TF badge (e.g., "5m" or "1m+15m")
- Refinement status badge
- Refine button
- **Add to Live button (V4.0.2)** - Green "Add to Live" button (opens EnableLiveModal) or "Live" badge if already enabled

### 2. Trust Banner
Synthesized confidence signal showing:
- **HIGH CONFIDENCE**: 4+ checks passed - ready for deployment
- **MODERATE CONFIDENCE**: 2-3 checks passed - review recommended
- **LOW CONFIDENCE**: 0-1 checks passed - not recommended

Trust signals checked:
- Total trades ≥ 100 (statistical significance)
- Deflated Sharpe ≥ 1.0 (accounts for overfitting)
- Robustness score ≥ 0.7 (parameter stability)
- Pass rate ≥ 70% (reliability)
- Profit factor ≥ 1.5 (edge magnitude)

### 3. Hero Score Card
- **Apex Score** (0-300): Combined phase pass rates
- **Phase Progress Bars**: Visual representation of Phase 1/2/3 scores
- **Phase Indicators**: Pass/fail badges for each phase
- **Robustness Indicator**: Parameter stability gauge

### 4. About Strategy (Collapsible Sections)

#### Strategy Section
- Strategy description and category
- Best instruments for this strategy type
- When it works vs when it fails

#### Instrument Section
- Instrument family description
- Tick size and value
- Volatility profile
- Trading hours

#### Parameters Section
- Each parameter with human-readable name
- Description of what it controls
- Min/max range from schema
- Current optimized value

#### Apex Phase Breakdown
- Detailed explanation of each phase
- Pass rate for each phase
- Average days to pass
- Phase-specific rules

### 5. Performance Metrics
| Metric | Description |
|--------|-------------|
| Net Profit | Total profit in dollars |
| Sharpe Ratio | Raw risk-adjusted return |
| Deflated Sharpe | Sharpe adjusted for multiple testing |
| Profit Factor | Gross profits / gross losses |
| Win Rate | Percentage of winning trades |
| Pass Rate | Apex evaluation pass rate (with N trials) |

### 6. Risk Metrics
| Metric | Description |
|--------|-------------|
| Max Drawdown | Largest peak-to-trough decline |
| Total Trades | Sample size (⚠️ if < 100) |
| Avg Days to Pass | Expected time to complete phase |
| Contracts | Recommended position size |
| DSR Confidence | Statistical confidence in edge |

### 7. Sensitivity Analysis
If refinement has been run:
- Bar charts showing parameter sensitivity
- Robustness percentage
- Critical parameters identified

### 8. Action Recommendations
Context-aware recommendations:
- **Ready for Export**: High confidence strategies
- **Run Robustness Check**: Strategies needing validation
- **Review Strategy**: Low confidence warnings

Export buttons:
- Export NinjaScript (C# strategy code)
- Download Report (JSON with all metrics)
- Export Trades (CSV of trade history)

### 9. Add to Live (V4.0.2)
If the strategy is not yet live, an "Add to Live" button in the header opens a modal to configure:
- SIM account selection
- Contract size (defaults from backtest)
- Max positions, daily loss limit, max drawdown

Once enabled, the button changes to a "Live" badge linking to `/live/strategies`.

**Component:** `dashboard/src/components/EnableLiveModal.tsx` (shared with `/live/strategies` page)

---

## API Endpoints

### GET /api/winners/:id

Returns enriched winner data with all metrics for the detail page.

**Response includes:**
```typescript
{
  // Core identity
  id: string;
  name: string;
  strategy_type_id: string;
  instrument_id: string;
  
  // Phase scores (0-100)
  phase1_score: number;  // apex_phase1_pr90 * 100
  phase2_score: number;  // apex_phase2_pr90 * 100
  phase3_score: number;  // apex_phase3_pr365 * 100
  optimization_score: number;  // apex_potential_score
  
  // Performance
  net_profit: number;
  sharpe_ratio: number;
  deflated_sharpe: number;
  profit_factor: number;
  win_rate: number;
  total_trades: number;
  max_drawdown: number;
  
  // Strategy context
  strategy_name: string;
  parameter_schema: Record<string, ParamSchema>;
  
  // Instrument context
  instrument_symbol: string;
  instrument_family: string;
  tick_size: number;
  tick_value: number;
  
  // Phase details
  apex_phase1_avg_days: number;
  apex_phase2_avg_days: number;
  apex_phase3_avg_days: number;
}
```

### GET /api/export/ninjascript/:id

Generates NinjaTrader C# strategy code.

**Features:**
- Template-based code generation
- Strategy-specific signal logic
- Configurable parameters
- Proper NinjaScript structure

**Supported strategies (10 of 15 with full NinjaScript logic):**
- donchian (Donchian Channel Breakout)
- trend (EMA Crossover)
- trend_mtf (EMA with MTF confirmation)
- mr (RSI Mean Reversion)
- orb (Opening Range Breakout)
- keltner (Keltner Channel)
- bb_squeeze (Bollinger Band Squeeze)
- stochastic_pop (Stochastic Pop)
- session_momentum (Session High/Low + Momentum)
- va (Session VWAP + ATR Band Reversion — V3.15 rewrite)

**Note:** The 5 V3.13 scalping strategies (`rsi_bounce`, `vwap_bands`, `micro_scalp`, `bb_fade`, `grid_scalp`) do not yet have NinjaScript exports.

**V3.5.2 Enhancements:**
- All required using declarations (20 namespaces)
- Apex guardrails (daily loss limit, drawdown alert)
- SetProfitTarget/SetStopLoss in State.Configure

### GET /api/export/report/:id

Exports comprehensive JSON report.

**Sections:**
- Strategy identity
- Parameters
- Performance metrics
- Apex phase results
- Backtest period
- Validation metrics
- Export metadata

### GET /api/trades/:runId

Exports trade history as CSV.

**Behavior:**
1. Checks file system for cached trades
2. Falls back to raw_results JSONB extraction
3. Returns helpful error if unavailable

---

## Components

### AboutStrategy
`dashboard/src/components/AboutStrategy.tsx`

Collapsible sections for strategy context:
- Strategy description from `STRATEGY_TOOLTIPS`
- Instrument info from `FAMILY_TOOLTIPS`
- Parameter explanations
- Apex phase breakdown from `PHASE_TOOLTIPS`

### TrustBanner
`dashboard/src/components/TrustBanner.tsx`

Confidence indicator based on multiple validation checks.

### ActionRecommendations
`dashboard/src/components/ActionRecommendations.tsx`

Context-aware action buttons with recommendations.

---

## Data Sources

### tooltips.ts
`dashboard/src/lib/tooltips.ts`

Comprehensive tooltip definitions for:
- 15 strategy types (10 original + 5 V3.13 scalping)
- 15+ metrics
- 5 instrument families
- 3 Apex phases

### API Types
`dashboard/src/lib/api.ts`

TypeScript interfaces for Winner, Run, etc.

---

## Mobile Responsiveness

The page is designed mobile-first:
- Single column layout on mobile
- Collapsible sections reduce scrolling
- Sticky action bar concept (future enhancement)
- Grid switches from 3-col to 1-col on small screens

---

## Related Documentation

- [APEX_INTEGRATION.md](archive/legacy/APEX_INTEGRATION.md) - Legacy phase simulation details
- [DATABASE_REFERENCE.md](./DATABASE_REFERENCE.md) - Schema reference
- [EXTENDING.md](./EXTENDING.md) - Adding new strategies
