# Ralph Trades V3.5 "Full Spectrum" - Implementation Plan

**Version:** 3.5  
**Status:** COMPLETED  
**Started:** 2026-01-22  
**Completed:** 2026-01-25

---

## Overview

V3.5 "Full Spectrum" is a major upgrade expanding Ralph's strategy discovery capabilities from 5 to 9 strategy types, 4 to 5 instrument families, and introducing family-aware Thompson Sampling for smarter exploration.

---

## Completed Features

### Engine Enhancements

| Feature | Description | Status |
|---------|-------------|--------|
| **Tick Fix** | Fixed `_get_tick_size()` to return correct values for all instruments | Done |
| **9 Strategy Types** | Added Keltner, BB Squeeze, Stochastic Pop, Session Momentum | Done |
| **5 Instrument Families** | Added Rates family (ZB, ZN, ZF, ZT, etc.) | Done |
| **Family-Aware Bandit** | Two-level Thompson Sampling (family -> instrument) | Done |
| **Auto-Robustness Mode** | Automatic switching based on winner queue depth | Done |
| **Instrument Config** | Added 15 missing instruments to ApexPhaseSimulator | Done |
| **np.float64 Fix** | Convert numpy types to Python types before DB save | Done |

### Scoring Enhancements

| Feature | Description | Status |
|---------|-------------|--------|
| **Trading Calendar** | Accurate tradeable days calculation per instrument | Done |
| **Frequency Penalty** | Phase scoring penalizes high trade frequency | Done |
| **Tradeable Days Backfill** | Script to update existing runs | Done |

### Dashboard Enhancements

| Feature | Description | Status |
|---------|-------------|--------|
| **Tooltips** | Hover explanations for all metrics | Done |
| **About Ralph** | New page explaining system architecture | Done |
| **Version Update** | Header shows V3.5 | Done |
| **Avg Days Filter** | Advanced filter for average days to pass | Done |
| **Status Fix** | Uses refinement_status instead of status column | Done |

### Data Quality

| Feature | Description | Status |
|---------|-------------|--------|
| **Winner Threshold** | Raised from 30% to 50% pass rate | Done |
| **Sub-50% Cleanup** | Deleted 598 winners with <50% pass rate | Done |
| **NULL Handling** | avg_days returns NULL instead of 0 when missing | Done |

---

## Database Changes

### New Columns
- `runs.tradeable_days_in_backtest` - Integer count of trading days
- `winners.robustness_validated` - Boolean flag set on refinement completion

### Updated Behavior
- Refinement now sets `robustness_validated=TRUE` and `status='validated'`
- Winners require 50% pass rate (was 30%)

---

## Configuration

### Winner Threshold
```python
# engine/src/main.py line 1454
passed = apex_best_pr >= 0.50  # Changed from 0.30
```

### Auto-Robustness Mode
```python
# Triggers when pending winners > 100
# Switches from discovery to refinement focus
```

---

## Branch History

All V3.5 work was done on feature branches, merged to main:

| Branch | Focus | Merged |
|--------|-------|--------|
| `feature/3.5-alpha-engine` | Engine: tick fix, strategies, families | Yes |
| `feature/3.5-bravo-scoring` | Phase scoring, trading calendar | Yes |
| `feature/3.5-charlie-dashboard` | Dashboard: tooltips, About Ralph | Yes |
| `feature/3.5-delta-docs` | Documentation cleanup | Yes |
| `feature/3.5-integration` | Final integration | Yes |

---

## Post-Completion Notes

### Current State (2026-01-25)
- Engine running with 4 workers on VPS
- 672 winners remaining (598 deleted for <50% pass rate)
- Dashboard live at http://69.30.247.103:3000
- API live at http://69.30.247.103:4000

### Known Considerations
- Refinement backlog: ~650 pending winners
- Consider increasing refinement workers if backlog grows

---

## Future Work (V4 Roadmap)

See `docs/V4_ROADMAP.md` for planned enhancements:
- ML-based strategy generation
- Multi-timeframe analysis
- Live trading integration
- Advanced risk management

---

**End of V3.5 Plan**
