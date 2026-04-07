---
task: Investigate and fix live strategy execution divergence
slug: 20260406-212500_ralph-health-investigation
effort: Advanced
phase: verify
progress: 22/24
mode: algorithm
started: 2026-04-06T21:25:00
updated: 2026-04-06T22:10:00
---

## Context
Jonathan received Telegram health alerts showing strategy issues. Investigation revealed three categories of problems across strategies #8, #9, #10: a backtester signal misalignment bug, a poor R:R strategy, and an executor HTF bar limit bug.

## Criteria
- [x] ISC-1: Identify which strategy is "stuck" (>3 days no trades)
- [x] ISC-2: Determine if stuck strategy is technical bug or normal behavior
- [x] ISC-3: Run backtests with exact params for strategies #8, #9, #10
- [x] ISC-4: Compare signal array alignment (signals vs 1m data)
- [x] ISC-5: Identify signal/data misalignment bug in strategy #8
- [x] ISC-6: Verify strategy #9 has no alignment issues
- [x] ISC-7: Verify strategy #10 has no alignment issues
- [x] ISC-8: Analyze R:R ratio and breakeven win rate per strategy
- [x] ISC-9: Identify strategy #10 insufficient 15m bars for EMA(45)
- [x] ISC-10: Disable strategy #8 (invalid backtest score)
- [x] ISC-11: Disable strategy #9 (poor R:R, 0.89)
- [x] ISC-12: Fix executor bar_limit for HTF EMA warmup
- [x] ISC-13: Select replacement strategies for #8 and #9 from eval winners
- [x] ISC-14: Enable NQ Trend Crossover on SimRalph-3
- [x] ISC-15: Enable NQ Trend MTF on SimRalph-4
- [x] ISC-16: Restart executor with new strategies and fix
- [x] ISC-17: Verify executor loaded all 4 strategies
- [x] ISC-18: Create daily live vs backtest evaluation script
- [x] ISC-19: Script checks signal alignment
- [x] ISC-20: Script checks HTF bar adequacy
- [x] ISC-21: Script checks R:R and win rate
- [x] ISC-22: Set up systemd timer for daily eval (00:30 UTC)
- [ ] ISC-23: Update CLAUDE.md with backtester bug gotcha
- [ ] ISC-24: Update memory with live strategy changes

## Decisions
- Strategy #8: DISABLED — backtester signal/data misalignment makes discovery score invalid
- Strategy #9: DISABLED — R:R 0.89 requires >52.8% win rate, live is 34%
- Strategy #10: FIXED — bar_limit now accounts for HTF EMA warmup
- Replacement #11: NQ Trend Crossover 1m (98.4% pass, R:R=3.58, validated)
- Replacement #12: NQ Trend MTF 1m (96.8% pass, R:R=4.95)
- Both NQ since it's the only instrument with safe eval winners (1m base or MTF)

## Verification
- Backtest comparison script confirmed signal/data misalignment for #8
- Daily eval script passes clean for all 4 strategies after fix
- Executor logs show 4 strategies loaded with IBKR connected
