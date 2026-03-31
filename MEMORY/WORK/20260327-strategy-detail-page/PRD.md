---
task: Strategy detail page with trade history and performance reports
slug: 20260327-strategy-detail-page
effort: Advanced
phase: execute
progress: 12/12
mode: algorithm
started: 2026-03-27T00:00:00Z
updated: 2026-03-27T00:01:00Z
phase: complete
---

## Context

Jonathan wants to click into an active strategy from the Live Trading overview and see detailed trade history grouped by day, win/loss indicators, and performance reports (W:L ratio, profit factor, avg win/loss, expectancy, streaks).

### Risks
- `live_positions.realized_pnl` may have limited data if strategy is new
- Streak calculation done client-side from ordered trades — needs correct sort order
- First dynamic `[id]` route in the dashboard

### Plan
1. API: New `GET /api/live/strategies/:id/stats` endpoint computing KPIs from `live_positions`
2. API Client: New types + fetch function in `dashboard/src/lib/api.ts`
3. Dashboard: New page at `dashboard/src/app/live/strategy/[id]/page.tsx`
4. Navigation: Make strategy names clickable links on overview page

## Criteria

- [x] ISC-1: API endpoint `/api/live/strategies/:id/stats` returns strategy metadata
- [x] ISC-2: API endpoint computes win/loss counts from `live_positions.realized_pnl`
- [x] ISC-3: API endpoint computes avg win, avg loss, best trade, worst trade
- [x] ISC-4: API endpoint computes profit factor (gross wins / gross losses)
- [x] ISC-5: API endpoint returns daily breakdown grouped by `DATE(closed_at)`
- [x] ISC-6: API client has `StrategyDetailResponse` type with stats and daily breakdown
- [x] ISC-7: API client has `liveStrategyDetail(id)` function
- [x] ISC-8: Detail page renders 8 KPI stat cards (total P&L, daily P&L, win rate, W:L, avg win, avg loss, profit factor, expectancy)
- [x] ISC-9: Detail page shows trade history grouped by day with collapsible sections
- [x] ISC-10: Each trade row shows time, action, entry/exit, TP/SL, P&L, win/loss badge
- [x] ISC-11: Detail page has back navigation to `/live`
- [x] ISC-12: Strategy names on overview page are clickable links to `/live/strategy/[id]`

## Decisions

## Verification
