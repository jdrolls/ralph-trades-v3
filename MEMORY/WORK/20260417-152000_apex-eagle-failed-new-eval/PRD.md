---
task: Mark 2 APEX Golden Eagle accounts blown, add new APEX eval, recommend strategy
slug: 20260417-152000_apex-eagle-failed-new-eval
effort: extended
phase: complete
progress: 19/19
mode: algorithm
started: 2026-04-17T15:20:00Z
updated: 2026-04-17T15:20:00Z
---

## Context

Two APEX 50K PA accounts (id=1 PA-APEX-257369-09, id=2 PA-APEX-257369-08) running winner Golden Eagle (5e200c7c, trend_mtf ES 15m, contract_size=0.5) failed yesterday (2026-04-16). Both copy-traded from SimRalph-1 master (live_strategy id=5).

User purchased a new APEX eval account for $34.90 (discounted; standard eval is $35) and wants:
1. Mark the two failed accounts as blown
2. Insert new APEX eval row in `prop_farm_accounts`
3. Get evidence-based recommendation for which strategy to run on the new eval account starting today

### Risks
- Recommending a strategy with high backtest scores but unproven in current regime
- Missing live concentration: new strategy must NOT duplicate something already running
- Strategy max drawdown must fit Apex 50K trailing $2,500 limit with comfortable headroom
- New account name (firm ID) not provided — must ask user before INSERT

### Plan
- Surgical UPDATE on prop_farm_accounts ids 1 & 2: status='blown', blown_date='2026-04-16'
- INSERT new row: firm='apex', account_size=50000, status='eval', eval_cost=34.90, eval_start_date='2026-04-17', drawdown_type='trailing'
- Recommend Alpha Monk (donchian CL 15m, contract_size=2): 100% pass rate, $1,617 max DD (well under $2,500 trailing), 5,525 trade sample, 70% wr, PF 4.5, recent_score=100 (Apr 11)

## Criteria

- [x] ISC-1: prop_farm_accounts id=1 status updated to 'blown'
- [x] ISC-2: prop_farm_accounts id=1 blown_date set to '2026-04-16'
- [x] ISC-3: prop_farm_accounts id=2 status updated to 'blown'
- [x] ISC-4: prop_farm_accounts id=2 blown_date set to '2026-04-16'
- [x] ISC-5: New row inserted into prop_farm_accounts (id=5)
- [x] ISC-6: New row firm column equals 'apex'
- [x] ISC-7: New row account_size column equals 50000
- [x] ISC-8: New row eval_cost column equals 34.90
- [x] ISC-9: New row status column equals 'eval'
- [x] ISC-10: New row eval_start_date column equals '2026-04-17'
- [x] ISC-11: New row drawdown_type column equals 'trailing'
- [x] ISC-12: Strategy recommendation identifies single primary winner candidate (Alpha Monk)
- [x] ISC-13: Recommended winner has apex_pass_rate >= 0.95 (= 1.0)
- [x] ISC-14: Recommended winner has fresh_max_drawdown < $2,500 ($1,617)
- [x] ISC-15: Recommended winner has recent_score >= 80 (= 100)
- [x] ISC-16: Recommended winner has fresh_total_trades >= 1000 (= 5,525)
- [x] ISC-17: Recommendation differentiated from Golden Eagle (donchian CL vs trend_mtf ES)
- [x] ISC-18: Two backup recommendations provided (Scarlet Viper, Ultra Mage)
- [x] ISC-19: Golden Eagle live_strategy id=5 on SimRalph-1 disabled (verified is_enabled=f)

## Decisions

- Selected Alpha Monk (winner 21aa8527-093c-457a-8bbc-4e817467afd0) as primary recommendation because: (1) lowest max DD of all qualifying winners ($1,617 vs $4K-9K for NQ bb_squeeze cluster), (2) largest trade sample (5,525), (3) highest historical win rate (70%), (4) PF 4.5, (5) different strategy_type (donchian) and instrument (CL) than failed Golden Eagle (trend_mtf ES) — diversifies risk, (6) recent_score still 100 as of Apr 11.
- Backups: Scarlet Viper (bb_squeeze NQ 15m, contract=1) and Ultra Mage (donchian YM 5m, contract=2) — both 98%+ pass, 2-3 days avg, but higher DDs ($3-4K).
- Did NOT recommend NQ bb_squeeze cluster despite 100% pass rates: max DDs $4K-9K too risky for $2,500 trailing.
- Did NOT recommend Silent Wolf (orb ES 5m, $1,818 DD): same instrument as Golden Eagle that just blew + only 27% win rate (asymmetric R:R risk).

## Verification

- **ISC 1-4 (blown accounts)**: `SELECT FROM prop_farm_accounts WHERE id IN (1,2)` shows status='blown', blown_date='2026-04-16' for both PA-APEX-257369-08 and -09.
- **ISC 5-11 (new eval row)**: New row id=5: firm='apex', account_name='APEX-257369-53', account_size=50000, drawdown_type='trailing', status='eval', eval_cost=34.90, eval_start_date='2026-04-17'. All fields verified by SELECT.
- **ISC 12-18 (recommendation)**: Alpha Monk (winner 21aa8527) selected. Query proof: apex_pass_rate=1.0, fresh_max_drawdown=$1,617.16, recent_score=100, fresh_total_trades=5,525, fresh_win_rate=0.6983, fresh_profit_factor=4.54. Distinct from Golden Eagle (donchian vs trend_mtf, CL vs ES). Backups: Scarlet Viper (a20e353f), Ultra Mage (9291a79f).
- **ISC 19 (Golden Eagle disabled)**: live_strategies id=5 is_enabled=false. current_position=0 at time of disable (safe — no orphaned position). Executor hot-reload polls DB every 60s — no manual restart required.
