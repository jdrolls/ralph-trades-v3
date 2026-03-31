---
task: Design Strategy Detail page for live trading dashboard
slug: 20260327-120000_strategy-detail-page-design
effort: Standard
phase: observe
progress: 0/10
mode: algorithm
started: 2026-03-27T12:00:00
updated: 2026-03-27T12:00:00
---

## Context

Jonathan wants to click into an active strategy from the Live Trading overview and see detailed trade history and performance reports. Currently, strategy rows on `/live` are not clickable. The dashboard uses Next.js 14 with App Router, dark theme with ralph-* design tokens, custom Tailwind, and simple card-based layouts. User preference is data-dense with search/filter, not truncated.

### Risks
- API currently lacks a dedicated strategy detail endpoint (orders endpoint supports strategy_id filter but no aggregated stats)
- Need new API endpoint for per-strategy performance metrics (computed server-side)
- Grouping trades by day is a frontend concern but requires sufficient data from API

## Criteria

- [ ] ISC-1: Page route defined as /live/strategy/[id] using App Router dynamic segment
- [ ] ISC-2: Back navigation link to /live matches existing pattern (left arrow + "Back to Live")
- [ ] ISC-3: Strategy identity header shows name, instrument, account, and enabled status
- [ ] ISC-4: KPI summary section displays total P&L with color coding
- [ ] ISC-5: KPI summary section displays win rate and W:L ratio
- [ ] ISC-6: KPI summary section displays average win and average loss dollar amounts
- [ ] ISC-7: KPI summary section displays profit factor and max consecutive wins/losses
- [ ] ISC-8: Trade history table grouped by day with collapsible day headers
- [ ] ISC-9: Each trade row shows time, action, entry/exit price, TP/SL, P&L, and win/loss badge
- [ ] ISC-10: Search/filter controls for trade history (date range, win/loss filter, action filter)

## Decisions

## Verification
