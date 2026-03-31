# Ralph Trades V3.4.2 - Dashboard Redesign

**Branch:** `feature/v3.4.2-dashboard-redesign`  
**Created:** 2026-01-24  
**Status:** PLANNING - Awaiting Approval

---

## Executive Summary

V3.4.2 transforms the Ralph dashboard from a **fragmented outcome viewer** into a **Learning Observatory** - a unified interface that shows not just results, but the Bayesian learning process itself. This enables Jonathan to understand *why* the system is making decisions, not just *what* it found.

### The Problem

The current dashboard has 6 disparate pages (Home, Apex, Runs, Heatmap, Winners, Regimes) that show outcomes but hide the learning process. Key issues identified by RedTeam analysis:

1. **Fragmented Navigation** - Information scattered across too many pages
2. **Outcome-Only Focus** - Shows results but not the Bayesian intelligence behind them
3. **No Score Context** - Raw scores without distribution context
4. **Missing Phase Continuity** - V3.4's continuous phase scoring not visualized
5. **No Learning Visibility** - Thompson Sampler weights and optimizer convergence hidden
6. **Poor Comparative Analysis** - Can't compare strategies side-by-side

### The Solution

Consolidate into **4 focused pages** designed around the Bayesian learning paradigm:

| Page | Purpose | Key Features |
|------|---------|--------------|
| **Overview** | System health at a glance | Score histogram, top performers, engine status |
| **Leaderboard** | Unified strategy ranking | Phase tabs, sortable/filterable, advanced search |
| **Learning** | Bayesian insight | Bandit weights heatmap, optimizer convergence, sensitivity |
| **Explorer** | Strategy deep dive | Full metrics, trade analysis, comparison mode |

### Compatibility with V3.4.1

This dashboard redesign is designed to integrate seamlessly with V3.4.1's refinement features:
- Display `refinement_status` on strategy cards
- Visualize `sensitivity_scores` in Explorer page
- Show `refined_improvement_pct` for refined winners
- Include "Refine" button triggering `/api/winners/:id/refine`

---

## New Architecture

### Page Structure

```
/                    → Overview (System Health)
/leaderboard         → Unified Leaderboard (Phase Tabs)
/learning            → Bayesian Insight (What System Learned)
/explorer            → Strategy Deep Dive (Analysis Mode)
/explorer/[id]       → Single Strategy View
```

### Navigation

```
┌────────────────────────────────────────────────────────────────────┐
│  🐕 RALPH                Overview  Leaderboard  Learning  Explorer │
└────────────────────────────────────────────────────────────────────┘
```

### Retirement Plan for Old Pages

| Old Page | Fate |
|----------|------|
| `/` (Home) | **REPLACE** → New Overview |
| `/apex` | **MERGE** → Leaderboard with phase tabs |
| `/runs` | **MERGE** → Explorer with run history |
| `/heatmap` | **MOVE** → Learning page component |
| `/winners` | **MERGE** → Leaderboard as default view |
| `/regimes` | **MOVE** → Learning page component |

---

## Page Specifications

### Page 1: Overview (`/`)

**Purpose:** System health dashboard - what's happening right now.

**Layout:**
```
┌────────────────────────────────────────────────────────────────────┐
│ Engine Status: ● Running                              Last: 2m ago │
├────────────────────────────────────────────────────────────────────┤
│  Total Runs    │  Winners    │  Phase 1   │  Phase 2   │  Phase 3  │
│    6,241       │     47      │   38.2%    │   21.5%    │   12.8%   │
├─────────────────────────────────┬──────────────────────────────────┤
│  Score Distribution             │  Top 5 Performers                │
│  ┌──────────────────────────┐  │  ┌────────────────────────────┐  │
│  │     ▄▄▄▄▄▄               │  │  │ 1. ORB-ES-Breakout    P3  │  │
│  │   ▄█████████▄            │  │  │ 2. Trend-NQ-Momentum  P2  │  │
│  │ ▄███████████████▄        │  │  │ 3. MR-GC-Reversion    P2  │  │
│  │ 0   25   50   75   100   │  │  │ 4. Donchian-CL-Break  P1  │  │
│  └──────────────────────────┘  │  │ 5. VA-ES-PoC          P1  │  │
│  Optimization Score             │  └────────────────────────────┘  │
├─────────────────────────────────┴──────────────────────────────────┤
│  Recent Activity Feed                                              │
│  ┌────────────────────────────────────────────────────────────────┐│
│  │ 14:32  ✓ ORB on ES passed Phase 1 (score: 72.3)               ││
│  │ 14:31  ✗ Trend on NQ failed DSR check                          ││
│  │ 14:30  ● Engine processing Trend/GC/trending regime            ││
│  └────────────────────────────────────────────────────────────────┘│
└────────────────────────────────────────────────────────────────────┘
```

**Components:**
- `<EngineStatusBadge />` - Live engine status with current task
- `<StatCards />` - Key metrics grid (existing, enhanced)
- `<ScoreHistogram />` - Distribution of optimization_score
- `<TopPerformers />` - Top 5 winners by optimization_score
- `<ActivityFeed />` - Real-time run results stream

**Data Sources:**
- `/api/stats` - Aggregate metrics
- `/api/engine/status` - Engine state
- `/api/leaderboard/overall?limit=5` - Top performers (NEW)
- WebSocket or polling for activity feed

---

### Page 2: Leaderboard (`/leaderboard`)

**Purpose:** Unified strategy ranking with phase-based tabs.

**Layout:**
```
┌────────────────────────────────────────────────────────────────────┐
│ Leaderboard                                                        │
├────────────────────────────────────────────────────────────────────┤
│  [ All ]  [ Phase 1 ]  [ Phase 2 ]  [ Phase 3 ]                   │
├────────────────────────────────────────────────────────────────────┤
│  🔍 Search...    Strategy ▼    Instrument ▼    Regime ▼    Sort ▼ │
├────────────────────────────────────────────────────────────────────┤
│  #  Strategy      Instrument  Score   P1    P2    P3   Status     │
│  1  ORB           ES          87.3    ✓     ✓     ✓    Refined    │
│  2  Trend-Fast    NQ          82.1    ✓     ✓     ○    Pending    │
│  3  MR-Bollinger  GC          78.5    ✓     ✓     ○    -          │
│  4  Donchian-20   CL          74.2    ✓     ○     ○    -          │
│  5  VA-PoC        ES          71.8    ✓     ○     ○    Refining   │
│  ...                                                               │
├────────────────────────────────────────────────────────────────────┤
│  ← Previous    Page 1 of 12    Next →                              │
└────────────────────────────────────────────────────────────────────┘
```

**Features:**
- **Phase Tabs** - Filter by highest phase achieved
- **Unified Sort** - Sort by any score column
- **Advanced Filters** - Strategy, instrument, regime, date range
- **Status Column** - Refinement status from V3.4.1
- **Phase Indicators** - Visual checkmarks for passed phases
- **Pagination** - 25 per page with navigation
- **Click to Explorer** - Row click opens strategy in Explorer

**Components:**
- `<PhaseTabs />` - Tab navigation for phase filtering
- `<FilterBar />` - Strategy, instrument, regime dropdowns
- `<DataTable />` - Sortable, paginated table
- `<StatusBadge />` - Refinement status indicator
- `<PhaseIndicators />` - Checkmarks for passed phases

**Data Sources:**
- `/api/leaderboard/overall` - All winners sorted by optimization_score (NEW)
- `/api/leaderboard/phase1` - Winners sorted by phase1_score (NEW)
- `/api/leaderboard/phase2` - Winners sorted by phase2_score (NEW)
- `/api/leaderboard/phase3` - Winners sorted by phase3_score (NEW)

---

### Page 3: Learning (`/learning`)

**Purpose:** Visualize the Bayesian learning process - what has the system learned?

**Layout:**
```
┌────────────────────────────────────────────────────────────────────┐
│ Learning Observatory                                               │
├────────────────────────────────────────────────────────────────────┤
│ Thompson Sampler - What Works Where                                │
├─────────────────────────────────┬──────────────────────────────────┤
│  Bandit Weights Heatmap         │  Strategy Performance by Regime  │
│  ┌──────────────────────────┐  │  ┌────────────────────────────┐  │
│  │      ES  NQ  GC  CL  ... │  │  │  Breakout                  │  │
│  │  ORB ██  █▄  ▄   ▄   ... │  │  │  ▓▓▓▓▓▓▓ Trending: 72%     │  │
│  │  TR  █   ██  ▄   █   ... │  │  │  ▓▓▓     Volatile: 45%     │  │
│  │  MR  ▄   ▄   ██  ▄   ... │  │  │  ▓       Calm: 18%         │  │
│  │  ...                     │  │  │  ▓▓      Choppy: 31%       │  │
│  └──────────────────────────┘  │  └────────────────────────────┘  │
│  Alpha/Beta ratios             │                                   │
├────────────────────────────────┴───────────────────────────────────┤
│ Bayesian Optimizer - Convergence                                   │
├────────────────────────────────────────────────────────────────────┤
│  ┌────────────────────────────────────────────────────────────────┐│
│  │     Exploration vs Exploitation over Time                      ││
│  │  ▓▓▓▓▓░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░ ││
│  │  Run 0                                              Run 6000   ││
│  └────────────────────────────────────────────────────────────────┘│
│  Current Mode: EXPLOITATION (78% confident)                        │
├────────────────────────────────────────────────────────────────────┤
│ Market Regime Timeline                                             │
├────────────────────────────────────────────────────────────────────┤
│  ES ▓▓▓▓▓░░░░▓▓▓▓▓▓░░░░░░▓▓▓▓▓▓▓▓░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░  │
│  NQ ░░░░░▓▓▓▓░░░░░░▓▓▓▓▓▓░░░░░░░░▓▓▓▓▓▓▓▓▓▓░░░░░░░░░░░░░░░░░░░░  │
│     Jan                  Feb                  Mar                  │
└────────────────────────────────────────────────────────────────────┘
```

**Features:**
- **Bandit Weights Heatmap** - Thompson Sampler alpha/beta visualization
- **Strategy-Regime Matrix** - Win rates by strategy-regime combination
- **Convergence Chart** - Exploration vs exploitation over time
- **Regime Timeline** - Historical regime classification per instrument
- **Sensitivity Analysis** - From V3.4.1 refinement (when available)

**Components:**
- `<BanditHeatmap />` - Color-coded strategy/instrument grid
- `<RegimePerformance />` - Bar charts by regime
- `<ConvergenceChart />` - Line chart of optimizer confidence
- `<RegimeTimeline />` - Horizontal timeline by instrument
- `<SensitivityRadar />` - Radar chart for parameter sensitivity (V3.4.1)

**Data Sources:**
- `/api/bandits` - Thompson Sampler weights (existing)
- `/api/regimes/current` - Current regime states (existing)
- `/api/learning/convergence` - Optimizer convergence metrics (NEW)
- `/api/learning/regime-performance` - Strategy success by regime (NEW)

---

### Page 4: Explorer (`/explorer`)

**Purpose:** Deep dive into any strategy with comparison features.

**Layout (List View):**
```
┌────────────────────────────────────────────────────────────────────┐
│ Strategy Explorer                                         Compare ☐│
├────────────────────────────────────────────────────────────────────┤
│  🔍 Search strategies...                                           │
├────────────────────────────────────────────────────────────────────┤
│  ┌──────────────────────────┐ ┌──────────────────────────┐        │
│  │ ORB-ES-Breakout       P3 │ │ Trend-NQ-Momentum     P2 │        │
│  │ Score: 87.3              │ │ Score: 82.1              │        │
│  │ Profit: $12,450          │ │ Profit: $9,230           │        │
│  │ Sharpe: 2.41             │ │ Sharpe: 2.18             │        │
│  │ Status: Refined ✓        │ │ Status: Pending          │        │
│  │ [View Details]           │ │ [View Details]           │        │
│  └──────────────────────────┘ └──────────────────────────┘        │
│  ...                                                               │
└────────────────────────────────────────────────────────────────────┘
```

**Layout (Single Strategy View - `/explorer/[id]`):**
```
┌────────────────────────────────────────────────────────────────────┐
│ ← Back    ORB-ES-Breakout                    [Refine] [Export ▼]  │
├────────────────────────────────────────────────────────────────────┤
│  Score: 87.3 | Phase 3 Validated | Refined (+12.3%)               │
├─────────────────────────────────┬──────────────────────────────────┤
│  Parameters                     │  Phase Scores                    │
│  ┌──────────────────────────┐  │  ┌────────────────────────────┐  │
│  │ orb_min: 15              │  │  │ Phase 1: 92.1 ✓            │  │
│  │ tp_ticks: 100            │  │  │ Phase 2: 87.5 ✓            │  │
│  │ sl_ticks: 200            │  │  │ Phase 3: 81.2 ✓            │  │
│  │ exit_on_close: false     │  │  │ Optimization: 87.3         │  │
│  └──────────────────────────┘  │  └────────────────────────────┘  │
├─────────────────────────────────┼──────────────────────────────────┤
│  Performance Metrics            │  Risk Metrics                    │
│  ┌──────────────────────────┐  │  ┌────────────────────────────┐  │
│  │ Net Profit: $12,450      │  │  │ Max Drawdown: $2,100       │  │
│  │ Win Rate: 68.2%          │  │  │ DSR Confidence: 94.2%      │  │
│  │ Profit Factor: 2.41      │  │  │ Sharpe Ratio: 2.41         │  │
│  │ Total Trades: 156        │  │  │ Deflated Sharpe: 1.89      │  │
│  └──────────────────────────┘  │  └────────────────────────────┘  │
├─────────────────────────────────┴──────────────────────────────────┤
│  Sensitivity Analysis (from refinement)                           │
│  ┌────────────────────────────────────────────────────────────────┐│
│  │ tp_ticks ████████████████░░░░  High (0.72)                     ││
│  │ sl_ticks ████████░░░░░░░░░░░░  Medium (0.45)                   ││
│  │ orb_min  ████░░░░░░░░░░░░░░░░  Low (0.23)                      ││
│  └────────────────────────────────────────────────────────────────┘│
│  Robustness: 0.78 (Good) | Critical Params: tp_ticks              │
├────────────────────────────────────────────────────────────────────┤
│  Equity Curve                                                      │
│  ┌────────────────────────────────────────────────────────────────┐│
│  │                                                    ___/‾‾‾     ││
│  │                                      ___/‾‾‾‾‾‾‾‾‾             ││
│  │                    ___/‾‾‾‾‾‾‾‾‾‾‾‾‾                           ││
│  │      ___/‾‾‾‾‾‾‾‾‾                                              ││
│  │ ____/                                                           ││
│  └────────────────────────────────────────────────────────────────┘│
├────────────────────────────────────────────────────────────────────┤
│  Trade History  [Download CSV]                                     │
│  ┌────────────────────────────────────────────────────────────────┐│
│  │ Date       | Entry  | Exit   | PnL     | Bars | Regime         ││
│  │ 2025-12-01 | 4521.5 | 4546.0 | +$612.50| 45   | Trending       ││
│  │ 2025-12-02 | 4538.0 | 4525.5 | -$312.50| 23   | Choppy         ││
│  │ ...                                                             ││
│  └────────────────────────────────────────────────────────────────┘│
└────────────────────────────────────────────────────────────────────┘
```

**Features:**
- **Strategy Cards** - Grid of strategy summaries
- **Full Metrics Panel** - All performance and risk metrics
- **Phase Score Breakdown** - Individual phase scores
- **Sensitivity Visualization** - From V3.4.1 refinement
- **Equity Curve** - Visual performance chart
- **Trade History** - Detailed trade log with CSV download
- **Comparison Mode** - Select 2-3 strategies to compare side-by-side
- **Export Options** - NinjaScript, Report, Trades CSV

**Components:**
- `<StrategyCard />` - Summary card for list view
- `<MetricsPanel />` - Full metrics display
- `<PhaseScoreCard />` - Phase score breakdown
- `<SensitivityBars />` - Horizontal bar chart for sensitivity
- `<EquityCurve />` - Line chart of cumulative PnL
- `<TradeTable />` - Paginated trade history
- `<CompareView />` - Side-by-side comparison

**Data Sources:**
- `/api/winners` - Strategy list (existing)
- `/api/winners/:id` - Single strategy details (existing)
- `/api/winners/:id/refinement` - Refinement details (V3.4.1)
- `/api/trades/:runId` - Trade history CSV (existing)

---

## API Endpoints Specification

### New Endpoints Required

#### 1. Leaderboard Endpoints

```typescript
// GET /api/leaderboard/overall
// Returns all winners sorted by optimization_score
interface LeaderboardQuery {
  limit?: number;      // Default 25
  offset?: number;     // Default 0
  strategy?: string;   // Filter by strategy type
  instrument?: string; // Filter by instrument
  regime?: string;     // Filter by regime
  sort?: 'optimization_score' | 'phase1_score' | 'phase2_score' | 'phase3_score';
  order?: 'asc' | 'desc';
}

interface LeaderboardResponse {
  winners: Array<{
    id: string;
    run_id: string;
    strategy_type_id: string;
    instrument_id: string;
    regime_id: number;
    regime_name: string;
    optimization_score: number;
    phase1_score: number;
    phase2_score: number;
    phase3_score: number;
    net_profit: number;
    sharpe_ratio: number;
    refinement_status: string | null;
    created_at: string;
  }>;
  pagination: {
    total: number;
    limit: number;
    offset: number;
    hasMore: boolean;
  };
}

// GET /api/leaderboard/phase1
// GET /api/leaderboard/phase2
// GET /api/leaderboard/phase3
// Same interface, pre-filtered by highest_phase_achieved
```

**Implementation (SQL View):**
```sql
-- Uses existing views from V3.4 migration
SELECT * FROM overall_leaderboard;
SELECT * FROM phase1_leaderboard;
SELECT * FROM phase2_leaderboard;
SELECT * FROM phase3_leaderboard;
```

#### 2. Learning Analytics Endpoints

```typescript
// GET /api/learning/convergence
// Returns optimizer convergence metrics over time
interface ConvergenceResponse {
  data: Array<{
    run_number: number;
    timestamp: string;
    exploration_ratio: number;  // 0-1, high = exploring
    avg_score: number;
    score_variance: number;
  }>;
  current_mode: 'exploration' | 'exploitation';
  confidence: number;
}

// GET /api/learning/regime-performance
// Returns strategy performance grouped by regime
interface RegimePerformanceResponse {
  data: Array<{
    strategy_type_id: string;
    regime_id: number;
    regime_name: string;
    total_runs: number;
    wins: number;
    win_rate: number;
    avg_optimization_score: number;
  }>;
}

// GET /api/learning/sensitivity-summary
// Returns aggregate sensitivity data (when V3.4.1 is deployed)
interface SensitivitySummaryResponse {
  strategies: Array<{
    strategy_type_id: string;
    avg_robustness: number;
    most_sensitive_param: string;
    winners_with_sensitivity: number;
  }>;
}
```

#### 3. Enhanced Stats Endpoint

```typescript
// GET /api/stats (enhanced)
// Add score distribution for histogram
interface EnhancedStatsResponse {
  // Existing fields...
  total_runs: number;
  apex_phase1_pass_rate: number;
  // ...
  
  // New fields
  score_distribution: Array<{
    bucket: number;    // 0, 10, 20, ... 100
    count: number;
  }>;
  recent_activity: Array<{
    run_id: string;
    strategy_type_id: string;
    instrument_id: string;
    result: 'pass' | 'fail';
    score: number;
    timestamp: string;
  }>;
}
```

---

## Component Specifications

### Core Components

#### `<DataTable />`
Reusable sortable, filterable, paginated table.

```typescript
interface DataTableProps<T> {
  data: T[];
  columns: Array<{
    key: keyof T;
    label: string;
    sortable?: boolean;
    render?: (value: T[keyof T], row: T) => React.ReactNode;
    width?: string;
  }>;
  pagination: {
    total: number;
    page: number;
    pageSize: number;
    onPageChange: (page: number) => void;
  };
  onRowClick?: (row: T) => void;
  selectedRows?: string[];
  onSelectionChange?: (ids: string[]) => void;
}
```

#### `<ScoreHistogram />`
Score distribution visualization.

```typescript
interface ScoreHistogramProps {
  data: Array<{ bucket: number; count: number }>;
  currentScore?: number;  // Highlight current selection
  height?: number;
}
```

#### `<BanditHeatmap />`
Thompson Sampler weights visualization.

```typescript
interface BanditHeatmapProps {
  data: Array<{
    strategy_type_id: string;
    instrument_id: string;
    alpha: number;
    beta: number;
    win_rate: number;
  }>;
  colorScale?: 'winRate' | 'confidence';
}
```

#### `<PhaseIndicators />`
Visual checkmarks for passed phases.

```typescript
interface PhaseIndicatorsProps {
  phase1: boolean;
  phase2: boolean;
  phase3: boolean;
  showLabels?: boolean;
}
```

#### `<StatusBadge />`
Refinement status indicator.

```typescript
interface StatusBadgeProps {
  status: 'pending' | 'in_progress' | 'completed' | 'skipped' | null;
  improvement?: number;  // Show +12.3% if completed
}
```

#### `<SensitivityBars />`
Parameter sensitivity visualization.

```typescript
interface SensitivityBarsProps {
  data: Record<string, number>;  // param_name -> sensitivity score
  threshold?: number;  // Mark as "critical" above this
}
```

---

## Database Views to Use

V3.4 already created these views - the API just needs to expose them:

```sql
-- Already exist from V3.4 migration:
phase1_leaderboard   -- Runs ranked by phase1_score
phase2_leaderboard   -- Runs ranked by phase2_score
phase3_leaderboard   -- Runs ranked by phase3_score
overall_leaderboard  -- Runs ranked by optimization_score
```

### New View for Score Distribution

```sql
CREATE OR REPLACE VIEW score_distribution AS
SELECT 
  floor(optimization_score / 10) * 10 as bucket,
  count(*) as count
FROM runs
WHERE optimization_score IS NOT NULL
GROUP BY floor(optimization_score / 10) * 10
ORDER BY bucket;
```

---

## Documentation Cleanup

### Files to Archive (Move to `docs/archive/`)

| File | Reason |
|------|--------|
| `UPDATE_REPORT_V3.3.md` | Point-in-time update, superseded |
| `PHASE4_REPORT.md` | Completed phase |
| `AI_AGENT_STATUS_REPORT.md` | Point-in-time snapshot |
| `SESSION_REPORT.md` | Point-in-time snapshot (if exists) |
| `ROBUSTNESS_UPGRADE.md` | Integrated into V3.3 (if exists) |
| `agents.md` | Outdated agent documentation |

### Files to Update

| File | Changes |
|------|---------|
| `PROJECT_OVERVIEW.md` | Update dashboard section with new architecture |
| `QUICKSTART.md` | Update dashboard navigation guide |
| `INDEX.md` | Add V3.4.2 plan reference |

### Files to Keep Active

| File | Reason |
|------|--------|
| `PLAN_V3-4.md` | Active - V3.4 deployed but still reference |
| `PLAN_V3-4-1.md` | Active - V3.4.1 pending implementation |
| `REFINEMENT.md` | Active - V3.4.1 documentation |
| `DEVELOPER_HANDOFF.md` | Active - Onboarding document |
| `AI_AGENT_ONBOARDING.md` | Active - AI context |
| `V4_ROADMAP.md` | Active - Future planning |
| `APEX_INTEGRATION.md` | Active - Integration guide |
| `INFRASTRUCTURE.md` | Active - VPS/deployment |
| `DEPLOYMENT_STATUS.md` | Active - Current state |
| `EXTENDING.md` | Active - Development guide |

---

## Implementation Roadmap

### Phase A: Foundation (Day 1)
**Estimated Time: 4 hours**

| Step | Description | Status |
|------|-------------|--------|
| A1 | Create `<DataTable />` component with sort/filter/pagination | [ ] Pending |
| A2 | Create `<ScoreHistogram />` component with Recharts | [ ] Pending |
| A3 | Create `<StatusBadge />` component | [ ] Pending |
| A4 | Create `<PhaseIndicators />` component | [ ] Pending |
| A5 | Add leaderboard API endpoints (`/api/leaderboard/*`) | [ ] Pending |

### Phase B: Core Pages (Day 2)
**Estimated Time: 6 hours**

| Step | Description | Status |
|------|-------------|--------|
| B1 | Redesign Overview page with new components | [ ] Pending |
| B2 | Create Leaderboard page with phase tabs | [ ] Pending |
| B3 | Update navigation to new 4-page structure | [ ] Pending |
| B4 | Add enhanced stats endpoint for histogram | [ ] Pending |

### Phase C: Learning Page (Day 3)
**Estimated Time: 4 hours**

| Step | Description | Status |
|------|-------------|--------|
| C1 | Create `<BanditHeatmap />` component | [ ] Pending |
| C2 | Create Learning page layout | [ ] Pending |
| C3 | Add learning analytics API endpoints | [ ] Pending |
| C4 | Integrate regime timeline visualization | [ ] Pending |

### Phase D: Explorer & Polish (Day 4)
**Estimated Time: 6 hours**

| Step | Description | Status |
|------|-------------|--------|
| D1 | Create Explorer list view | [ ] Pending |
| D2 | Create Explorer detail view (`/explorer/[id]`) | [ ] Pending |
| D3 | Add sensitivity visualization (V3.4.1 ready) | [ ] Pending |
| D4 | Add comparison mode | [ ] Pending |
| D5 | Remove old pages, update redirects | [ ] Pending |
| D6 | Documentation cleanup | [ ] Pending |

### Phase E: Testing & Deploy (Day 5)
**Estimated Time: 3 hours**

| Step | Description | Status |
|------|-------------|--------|
| E1 | Test all pages with production data | [ ] Pending |
| E2 | Performance optimization (lazy loading) | [ ] Pending |
| E3 | Deploy to VPS | [ ] Pending |
| E4 | Update DEPLOYMENT_STATUS.md | [ ] Pending |

**Total Estimated Time: ~23 hours (5 days)**

---

## Testing Strategy

### Unit Tests

| Test | Description |
|------|-------------|
| `DataTable.test.tsx` | Sorting, filtering, pagination |
| `ScoreHistogram.test.tsx` | Bucket rendering, highlighting |
| `BanditHeatmap.test.tsx` | Color scale, tooltips |
| `PhaseIndicators.test.tsx` | State rendering |

### Integration Tests

| Test | Description |
|------|-------------|
| `leaderboard.test.ts` | API endpoint with filters |
| `learning-analytics.test.ts` | Convergence data |
| `explorer-detail.test.ts` | Strategy detail loading |

### E2E Tests

| Test | Description |
|------|-------------|
| `navigation.e2e.ts` | Page navigation flow |
| `leaderboard-filter.e2e.ts` | Filter and sort workflow |
| `explorer-compare.e2e.ts` | Comparison mode |

### Manual Testing Checklist

- [ ] Overview loads with real data
- [ ] Histogram shows correct distribution
- [ ] Leaderboard sorts correctly on all columns
- [ ] Phase tabs filter correctly
- [ ] Learning page shows bandit weights
- [ ] Explorer detail shows all metrics
- [ ] Export buttons work (NinjaScript, Report)
- [ ] Responsive layout on mobile
- [ ] Dark theme consistent

---

## Success Metrics

| Metric | Current | Target |
|--------|---------|--------|
| Pages in navigation | 6 | 4 |
| Click-to-insight (Winners to details) | 3 clicks | 1 click |
| Bayesian learning visibility | Hidden | Full visibility |
| Score context (histogram) | None | Always visible |
| Refinement status visibility | None | On every card |
| Time to find best strategy | ~30s | <5s |
| Mobile usability | Poor | Good |

---

## File Change Summary

| File | Action |
|------|--------|
| `docs/PLAN_v3-4-2.md` | **CREATE** - This plan |
| `api/src/index.ts` | MODIFY - Add leaderboard/learning endpoints |
| `dashboard/src/app/page.tsx` | MODIFY - Redesign Overview |
| `dashboard/src/app/leaderboard/page.tsx` | **CREATE** - Unified leaderboard |
| `dashboard/src/app/learning/page.tsx` | **CREATE** - Bayesian insights |
| `dashboard/src/app/explorer/page.tsx` | **CREATE** - Strategy list |
| `dashboard/src/app/explorer/[id]/page.tsx` | **CREATE** - Strategy detail |
| `dashboard/src/components/DataTable.tsx` | **CREATE** - Reusable table |
| `dashboard/src/components/ScoreHistogram.tsx` | **CREATE** - Distribution chart |
| `dashboard/src/components/BanditHeatmap.tsx` | **CREATE** - Weights heatmap |
| `dashboard/src/components/PhaseIndicators.tsx` | **CREATE** - Phase checkmarks |
| `dashboard/src/components/StatusBadge.tsx` | **CREATE** - Refinement status |
| `dashboard/src/components/SensitivityBars.tsx` | **CREATE** - Sensitivity chart |
| `dashboard/src/lib/api.ts` | MODIFY - Add new API methods |
| `dashboard/src/app/layout.tsx` | MODIFY - Update navigation |
| `dashboard/src/app/apex/*` | DELETE - Merged into Leaderboard |
| `dashboard/src/app/runs/*` | DELETE - Merged into Explorer |
| `dashboard/src/app/heatmap/*` | DELETE - Merged into Learning |
| `dashboard/src/app/winners/*` | DELETE - Merged into Leaderboard |
| `dashboard/src/app/regimes/*` | DELETE - Merged into Learning |
| `docs/archive/` | **CREATE** - Archive directory |
| `docs/PROJECT_OVERVIEW.md` | MODIFY - Update dashboard section |
| `docs/INDEX.md` | MODIFY - Add V3.4.2 reference |

---

## Rollback Plan

If issues arise:

1. Git revert: `git revert HEAD~N` (where N is number of commits)
2. API changes are additive (new endpoints), old endpoints remain
3. Old pages can be restored from git history if needed
4. Database views are unchanged

---

## Progress Log

### 2026-01-24

- [x] Created feature branch `feature/v3.4.2-dashboard-redesign`
- [x] Created this plan document
- [ ] Awaiting approval to begin implementation

---

## Approval Checklist

Before proceeding with implementation:

- [ ] Jonathan approves overall 4-page architecture
- [ ] Leaderboard design confirmed (phase tabs, unified sort)
- [ ] Learning page scope confirmed (bandits, convergence, regimes)
- [ ] Explorer design confirmed (cards vs table, comparison mode)
- [ ] Documentation cleanup scope confirmed
- [ ] Implementation timeline approved (~5 days)

---

**Next Step:** Awaiting Jonathan's approval to begin Phase A implementation.
