# V3.4.6 Changelog: Leaderboard Avg Days to Pass

**Date:** 2026-01-25  
**Commit:** `1db4e10`

---

## Summary

Added "Average Days to Pass" column to the unified leaderboard, showing how many trading days it typically takes for a strategy to pass the Apex challenge for the selected period.

## Feature Details

### How It Works

The avg_days value is extracted from the `raw_results` JSONB field stored for each run. The Apex simulator calculates this as the average number of trading days from backtest start to passing the profit target.

**Period Mapping:**
| Profit Period | Phase Used | Lookback |
|---------------|------------|----------|
| 30-Day | Phase 1 (Sprint) | Fast evaluation |
| 90-Day | Phase 2 (PA Builder) | Standard evaluation |
| 365-Day | Phase 3 (Income) | Long-term survival |

### Column Behavior

- **Dynamic Label:** Shows selected period (e.g., "Avg Days (90d)")
- **Color Coding:**
  - Green: <= 10 days (fast passers)
  - Yellow: <= 20 days (moderate)
  - Gray: > 20 days (slow passers)
- **Sortable:** Click header to sort by fastest/slowest passers

## API Changes

### GET `/api/leaderboard`

**New field in response:**
```json
{
  "winners": [
    {
      "name": "Alpha Seer",
      "avg_days_to_pass": 14.75,
      "optimization_score": 6226.95
    }
  ]
}
```

**New sort option:**
- `?sort=avg_days_to_pass&order=asc` - Sort by fastest passers

## Implementation

### Database Query

```sql
-- Extract avg_days from raw_results JSONB based on period
(r.raw_results->'apex'->'phase2'->>'avg_days')::float as avg_days_to_pass
```

### Files Changed

```
api/src/index.ts                    # Added JSONB extraction and sort column
dashboard/src/lib/api.ts            # Updated LeaderboardEntry type
dashboard/src/app/leaderboard/page.tsx  # Column already existed (prior commit)
docs/CHANGELOG_V3-4-6.md            # This file
```

## Notes

- Values may show as 0 or null for older runs that didn't pass any simulated challenges
- The avg_days metric only has meaningful values when the phase pass rate > 0
- New discoveries by the engine will populate real values as they pass

## Related

- V3.4.5: Enhanced histogram visualization
- V3.4.3: Leaderboard advanced filters and server-side sorting
