# Dashboard Components

Quick reference for dashboard components and their usage patterns.

---

## Tooltip Components (`Tooltip.tsx`)

This file exports TWO different tooltip implementations:

| Export | Usage | Description |
|--------|-------|-------------|
| `Tooltip` (default) | Complex popovers | Radix-based, supports rich content |
| `SimpleTooltip` (named) | Inline hints | Lightweight, native title fallback |

**Usage:**
```tsx
// For simple info icons (most common):
import { SimpleTooltip } from '@/components/Tooltip';

<SimpleTooltip content="Explanation text">
  <span className="cursor-help">ⓘ</span>
</SimpleTooltip>

// For complex popovers with rich content:
import Tooltip from '@/components/Tooltip';

<Tooltip content={<div><h3>Title</h3><p>Details...</p></div>}>
  <Button>Hover for details</Button>
</Tooltip>
```

> **WARNING:** Don't confuse these! Using `Tooltip` when you need `SimpleTooltip` will cause runtime errors.

---

## Strategy Page Components

### TrustBanner (`TrustBanner.tsx`)

Displays HIGH/MODERATE/LOW confidence based on 5 validation signals.

**Signals evaluated:**
- Total trades ≥ 100
- DSR (Deflated Sharpe) ≥ 1.0
- Robustness score ≥ 0.7
- Pass rate ≥ 70%
- Profit factor ≥ 1.5

**Usage:**
```tsx
import TrustBanner from '@/components/TrustBanner';

<TrustBanner winner={winner} />
```

### AboutStrategy (`AboutStrategy.tsx`)

Collapsible sections showing strategy context from tooltip data.

**Sections:**
- Strategy description (from `STRATEGY_TOOLTIPS`)
- Instrument info (from `FAMILY_TOOLTIPS`)
- Parameters explained (from `parameter_schema`)
- Apex phase breakdown (from `PHASE_TOOLTIPS`)

**Usage:**
```tsx
import AboutStrategy from '@/components/AboutStrategy';

<AboutStrategy winner={winner} />
```

### ActionRecommendations (`ActionRecommendations.tsx`)

Context-aware action buttons based on strategy status.

**Actions:**
- Export NinjaScript (.cs file)
- Export JSON Report
- Export Trades CSV
- Request Refinement

**Usage:**
```tsx
import ActionRecommendations from '@/components/ActionRecommendations';

<ActionRecommendations winner={winner} apiUrl={API_URL} />
```

---

## Shared Components

### SensitivityBars (`SensitivityBars.tsx`)

Visual bar chart showing parameter sensitivity.

```tsx
import SensitivityBars from '@/components/SensitivityBars';

<SensitivityBars scores={winner.sensitivity_scores} />
```

### StatusBadge

Inline status indicator for refinement status.

```tsx
<StatusBadge status={winner.refinement_status} />
```

---

## Tooltip Data Sources

All tooltip content comes from `src/lib/tooltips.ts`:

| Export | Contains |
|--------|----------|
| `STRATEGY_TOOLTIPS` | Strategy type descriptions |
| `FAMILY_TOOLTIPS` | Instrument family descriptions |
| `PHASE_TOOLTIPS` | Apex phase explanations |
| `METRIC_TOOLTIPS` | Metric explanations |

**Example:**
```tsx
import { METRIC_TOOLTIPS } from '@/lib/tooltips';

<SimpleTooltip content={METRIC_TOOLTIPS.sharpe_ratio?.description}>
  <span>Sharpe Ratio ⓘ</span>
</SimpleTooltip>
```

---

## File Structure

```
src/components/
├── AboutStrategy.tsx       # Strategy detail sections
├── ActionRecommendations.tsx # Export/action buttons
├── Navbar.tsx              # Top navigation
├── SensitivityBars.tsx     # Parameter sensitivity viz
├── Tooltip.tsx             # Both Tooltip exports
├── TrustBanner.tsx         # Confidence indicator
└── README.md               # This file
```
