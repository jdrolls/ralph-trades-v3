---
task: Create PostMarketCheck skill for daily live vs backtest audit
slug: 20260413-224500_post-market-check-skill
effort: Advanced
phase: complete
progress: 28/28
mode: algorithm
started: 2026-04-13T22:45:00Z
updated: 2026-04-13T22:45:00Z
---

## Context

Jonathan wants a daily post-market skill that audits every live trade against backtest expectations. This is a foundational quality tool for achieving flawless executor fidelity. Uses Red Team and First Principles analysis to ensure complete coverage.

## Criteria

- [x] ISC-1: SKILL.md created with correct frontmatter and routing
- [x] ISC-2: Workflow file created with complete step-by-step procedure
- [x] ISC-3: Red Team analysis identifies coverage gaps
- [x] ISC-4: First Principles decomposition defines "faithful execution"
- [x] ISC-5: Skill loads live_positions for the target date from DB
- [x] ISC-6: Skill loads live_orders including rejections
- [x] ISC-7: Skill generates backtest signals using combined cache + daily bars
- [x] ISC-8: Signal count comparison per strategy
- [x] ISC-9: Signal direction comparison per strategy
- [x] ISC-10: Signal timing comparison (within 1 bar tolerance)
- [x] ISC-11: Trade count comparison (after flat-gate simulation)
- [x] ISC-12: P&L comparison (backtest vs live, accounting for contract_size)
- [x] ISC-13: Re-entry detection (same signal bar multiple entries)
- [x] ISC-14: Risk gate impact analysis (how many signals suppressed)
- [x] ISC-15: Session flatten verification (all positions closed by session end)
- [x] ISC-16: Exit price accuracy check (computed vs IBKR bar)
- [x] ISC-17: Rejection analysis (account errors, instrument not found)
- [x] ISC-18: Data quality check (stale bars, missing instruments)
- [x] ISC-19: Cooldown/entry-limit impact quantified
- [x] ISC-20: Emergency disabled and circuit breaker strategies identified
- [x] ISC-21: Strategy-level recommendations (disable, widen SL, etc.)
- [x] ISC-22: System-level recommendations (executor code changes)
- [x] ISC-23: Telegram notification with summary
- [x] ISC-24: Output formatted as structured report
- [x] ISC-25: Skill registered in settings.json or skill index
- [x] ISC-26: Red Team findings incorporated into workflow
- [x] ISC-27: First Principles findings incorporated into workflow
- [x] ISC-28: Skill tested with /post-market-check invocation

## Decisions

## Verification
