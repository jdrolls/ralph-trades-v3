# Forward-Testing Pipeline — PRD

**Status:** Approved for implementation (Jonathan, 2026-05-14)
**Owner:** Ralph Trades / Poly Trader
**Version:** v1.0
**Author:** DORA — first-principles design + Advisor commitment-boundary review
**Implementation Tier:** E4 (multi-domain: schema + cron + dashboard + skill + audit + provisioning)

---

## 0. How to Read This PRD

A fresh agent picking this up cold should be able to ship F1–F8 by following sections 1 → 16 in order. Every decision is captured; every formula is embedded; every collision is named. If something is ambiguous, that ambiguity is an open issue in §14, not an exercise for the reader.

**Canonical artifacts referenced by this PRD:**

- Source ISA (this design's full criteria + rejected approaches + Advisor verdict): `~/.claude/PAI/MEMORY/WORK/20260514-forward-testing-pipeline-design/ISA.md`
- Current prop-farming plan: `~/live/ralph-trades-v3/docs/prop-farming/02-PLAN.md`
- Current strategy refresh code: `~/live/ralph-trades-v3/scripts/refresh_winner_scores.py`
- Live executor: `~/live/ralph-trades-v3/engine/src/live/` (runs as system-level `ralph-live.service` on dora; gotcha #8 + #25)
- Find-strategy skill: `~/.claude/skills/FindStrategy/`
- Architecture overview: `~/live/ralph-trades-v3/CLAUDE.md`

---

## 1. Executive Summary

Ralph Trades has heavyweight discovery (16-worker engine, Thompson Sampling + Bayesian opt), heavyweight live execution (`ralph-live`), and heavyweight post-market audit. But the **discovery → live-deploy hand-off is unobserved** — strategies first see live market on real-money accounts. Every blown account so far (2026-04-16 dual-Apex, 2026-05-02 Lucid+Tradeify) first met live market with real capital.

This PRD specifies a **firm-scoped forward-test bench** that maintains 5 always-on candidates per firm (3 PA-scored + 2 Eval-scored by default, configurable), graduated/retired by deterministic SQL predicates, refreshed nightly at 00:00 UTC. Bench seats are existing `SimRalph-N` sim accounts running additional `live_strategies` rows — **no new executor, no new infrastructure**. A `/forward-test` dashboard route exposes "Ready-To-Deploy" inventory per firm with copy-paste deploy SQL. FindStrategy consults the bench first.

**Why this matters:** the bench is the missing observation gate Jonathan has been paying for in blown accounts.

---

## 2. Problem

### 2.1 The Gap

| System layer | Status |
|---|---|
| Discovery engine produces firm-scored winners | ✓ exists (`scripts/refresh_winner_scores.py`, weekly Mon 11:00 UTC) |
| Live executor trades enabled `live_strategies` rows | ✓ exists (`ralph-live`) |
| Post-market audit attests execution fidelity | ✓ exists (`PostMarketCheck` skill) |
| **Forward-test gate: backtest → live-sim observation before real money** | ✗ **missing** |

### 2.2 Empirical Cost of the Gap

- **2026-04-16** — dual Apex Golden Eagle PA blowout (PA-APEX-257369-08 + -09). Same strategy on correlated accounts; live-sim observation would have revealed the trailing-DD breach pattern before activation.
- **2026-05-02** — Lucid Ghost Warrior + Tradeify Donchian MNQ both blown. No prior sim observation; backtest looked clean.
- **2026-05-13** — Strategy 56 quarantined (subscription gap); a forward-test bench would have caught the subscription path differing from backtest assumption.

### 2.3 Why "Re-run the backtest on fresher data" Isn't Enough

The weekly `ralph-winner-refresh` (Mon 11:00 UTC) re-scores winners against fresh **historical** data. This catches strategy decay but does **NOT** catch:

- Live-executor bugs (PreOrderState gates, subscription-coverage misses, IBKR tz handling)
- Broker fill semantics on the actual instrument the strategy will trade
- Firm-specific session/rule drift (Bulenox news lockouts, Apex trailing changes)
- Contract-roll behavior
- Cross-platform divergence (Rithmic vs Tradovate fill semantics)

Forward-testing in live sim is the only artifact that observes all of these.

---

## 3. Current State (so a fresh agent doesn't have to dig)

### 3.1 Sim Account Inventory (as of 2026-05-14)

| Pool | Count | Use | Notes |
|---|---|---|---|
| `SimRalph-1..20` | 20 | Legacy forward-test masters | 11 currently have an active `live_strategies` row (informal forward tests); 9 dark |
| `SimCT-{Apex,Bulenox,Goat,Lucid,MFFU,Tradeify}-N` | 11 | Copy-trade masters for real prop accounts | 5 feeding active real accounts; 6 idle / pre-purchase |
| `First Demo Test`, `SimRalph-test` | 2 | Test accounts — DO NOT USE for bench | excluded |

**Capacity math for v1:** 6 firms × 5 seats = 30 bench seats needed. Available SimRalph-N: 20. **Gap: 10 new sim accounts to provision (F8).**

### 3.2 Active Prop Firm Portfolio (as of 2026-05-14)

| Firm | Account | Status | Sim Master | Winner | Instrument |
|---|---|---|---|---|---|
| apex | APEX2573690000054 | eval | SimCT-Apex-1 | Azure Ranger | M2K.v.0 |
| apex | APEX2573690000055 | eval | SimCT-Apex-2 | Turbo Giant | YM.v.0 |
| bulenox | BX103090-04 | eval | SimCT-Bulenox-1 | Phantom Condor | NQ.v.0 |
| goat | GFTEEODJONATHAN40240 | eval | SimCT-Goat-1 | Cosmic Dragon | MCL.v.0 |
| tradeify | TDFYSL50386091176 | eval | SimCT-Tradeify-1 | Electric Avenger | RTY.v.0 |

**Firms in v1 scope (6):** apex, tradeify, mffu, lucid, bulenox, goat

### 3.3 Existing Scheduled Jobs (dora, system-level systemd timers)

| Time (UTC) | Timer | Purpose |
|---|---|---|
| 23:00 daily | `ralph-data-refresh.timer` | Tradovate data fetch |
| 23:30 daily | `ralph-winner-reeval.timer` | Winner degradation check |
| 00:30 daily | `ralph-live-eval.timer` | Live vs backtest comparison |
| Daily 23:30 | `ralph-weekend-refresh.timer` | Cache preflight → engine stop → full-population bulk refresh (archived included, #1343) → restart (no discovery-local backfill) |
| Sat/Sun 14:00 | `ralph-weekend-refresh-catchup.timer` | Deep-failure net for the above; skips when a sweep succeeded within 96h (inert unless 4+ consecutive daily runs fail) |
| Sun 22:30 | `ralph-sunday-ibkr-backfill.timer` | IBKR weekly backfill |
| Mon 11:00 | `ralph-winner-refresh.timer` | Weekly winner score refresh |
| 12:00 daily | `ralph-health-check.timer` | System health |
| 13:00 daily | `kill-scoring-pre-market.timer` | Pre-market kill switch |
| 13:30 + 20:05 daily | `ralph-prop-farm-balance.timer` | NT account snapshots |
| 15:00 daily | `ralph-backfill-silent-watchdog.timer` | Backfill watchdog |
| ~01:00 daily | `ralph-firm-score.timer` | Firm-scoring refresh |
| every ~29 min | `ralph-stats-refresh.timer` | Stats cache |
| every ~60s | `ralph-nt-reconciler.timer` | NT reconciler |

**Bench refresh slot: 00:00 UTC daily** — chosen for clean separation from all of the above (closest pre-existing job is `ralph-live-eval` at 00:30, no overlap). Wall-clock conversion: 5pm MST (winter) / 6pm MDT (summer).

### 3.4 Relevant Database Schema (current shape)

```sql
-- sim_accounts (current shape, will add `role` column in F1)
sim_accounts: id, name, tradovate_account_id, environment, is_active, balance, broker_account_name

-- live_strategies (no changes)
live_strategies: id, winner_id, sim_account_id, is_enabled, contract_size, max_positions,
                 session_start, session_end, trading_days, daily_loss_limit, max_drawdown,
                 current_position, daily_pnl, total_pnl, last_signal_time, last_trade_date,
                 orphan_quarantined_at
                 UNIQUE(winner_id, sim_account_id)

-- prop_farm_accounts (no changes)
prop_farm_accounts: id, firm, account_name, account_size, drawdown_type, winner_id, sim_account_id,
                    strategy_type, instrument, status, eval_cost, activation_cost, ...
                    status IN: eval, eval_passed, pa_pending, pa_active, funded, blown, payout_received, closed

-- winners (no changes; bench reads from this)
winners: id, strategy_type_id, instrument_id, parameters, net_profit, sharpe_ratio, status,
         apex_phase, apex_pass_rate, apex_avg_days, apex_potential_score,
         trades_per_tradeable_day, profit_factor, name, ...

-- instruments (read-only; bench MUST honor active=false)
instruments: id, symbol, active, ...
```

---

## 4. Goals

1. Maintain 5 always-on, forward-tested strategies per active prop firm (configurable per firm; default split 3 PA-scored + 2 Eval-scored).
2. Automated daily rotation: enroll fresh candidates, graduate/retire by deterministic rules — zero human ops on the steady-state loop.
3. Dashboard surface that turns "I need a strategy for a new eval" into a 60-second copy-paste decision.
4. Capture every backtest-vs-sim gap to a learning store; surface over-optimistic backtests to discovery weekly.
5. No new executor, no parallel infrastructure. Bench piggybacks on `ralph-live` with `live_strategies` rows pointing at sim masters tagged `role='bench'`.
6. Hard safety guards: pipeline can never touch a `live_strategies` row tied to a real PA/funded account.

## 4a. Non-Goals (Out of Scope for v1)

- Backtest discovery engine changes (this consumes its winners; doesn't replace it)
- Live executor changes (no `ralph-live` modifications)
- Strategy parameter optimization (Bayesian opt already runs in discovery)
- Removing the manual override — `--bypass-bench` flag preserved for high-conviction one-offs
- Adding new prop firms beyond the 6 in scope (Apex, Tradeify, MFFU, Lucid, Bulenox, Goat)

## 4b. Principles

1. **Forward test is observation, not selection.** Backtest selects the pool; forward test is the live-sim gate.
2. **The bench is firm-scoped.** Same winner can pass Apex bench and fail Lucid bench because session/rule context differs.
3. **No bench → no deploy.** A strategy goes live on a real account only after passing its target firm's bench. Exception requires explicit `--bypass-bench --reason=<text>` flag with audit log.
4. **Capacity is finite — rotation must be deterministic.** Bench full + better candidate available = replace, not append.
5. **Sim and live use the same execution path.** Bench seats are just additional `live_strategies` rows; `ralph-live` doesn't need to know "bench" exists.
6. **Failure of forward test must teach the backtest.** Backtest-vs-sim gap is the most valuable signal; the learning loop is mandatory, not optional.

## 4c. Constraints

- No new live executor — reuse `ralph-live` unchanged.
- Engine cost is binding — 50 enabled `live_strategies` rows total is the soft cap before F8 expansion is validated by load test.
- Single source of truth for "is this on the bench?" — `forward_test_bench` table only; no derivation from joins.
- Pre-existing crons are load-bearing — pipeline must integrate, not collide.
- Read fills from `live_positions` and `nt_executions`, never from `live_strategies.last_signal_time` or `.total_pnl` aggregates (drift documented in feedback memo `feedback_verify_columns_against_fills.md`).

---

## 5. High-Level Architecture

```
   ┌─────────────────────────────────────────────────────────────────────┐
   │                       DISCOVERY (existing)                          │
   │  16-worker engine → winners table (per-firm scores via firm_score)  │
   │  Weekly refresh: Mon 11:00 UTC ralph-winner-refresh.timer           │
   └──────────────────────────────┬──────────────────────────────────────┘
                                  │  reads top-N firm-scored winners
                                  ▼
   ┌─────────────────────────────────────────────────────────────────────┐
   │                  BENCH PIPELINE (this PRD)                          │
   │  ┌─────────────────────────────────────────────────────────────┐   │
   │  │ refresh_bench.ts  (daily 00:00 UTC)                         │   │
   │  │   1. update sim trade counts + forward_score from fills     │   │
   │  │   2. graduate / retire / fail by deterministic predicates   │   │
   │  │   3. enroll top-N firm/phase winners into vacated seats     │   │
   │  │   4. write forward_test_learnings.jsonl deltas              │   │
   │  │   5. send Telegram digest (silent on no-delta)              │   │
   │  └─────────────────────────────────────────────────────────────┘   │
   │                                                                     │
   │   forward_test_bench rows ⇄ live_strategies rows (1:1)              │
   │       │                          │                                  │
   │       │  WHERE status='testing'  │  is_enabled=true                 │
   │       └──────────┬───────────────┘                                  │
   └──────────────────│──────────────────────────────────────────────────┘
                      ▼
   ┌─────────────────────────────────────────────────────────────────────┐
   │                   EXECUTION (existing, unchanged)                   │
   │  ralph-live polls enabled live_strategies, emits sim fills via      │
   │  CrossTrade → NinjaTrader → fills land in nt_executions             │
   └──────────────────────────────┬──────────────────────────────────────┘
                                  │
                                  ▼
   ┌─────────────────────────────────────────────────────────────────────┐
   │             CONSUMERS (FindStrategy, dashboard, audit)              │
   │   /forward-test  (Ready-To-Deploy dashboard)                        │
   │   /findstrategy  (bench-aware ranking, falls back if empty)         │
   │   PostMarketCheck (audit cohort: is_bench=true labeled separately)  │
   └─────────────────────────────────────────────────────────────────────┘
```

---

## 6. Jonathan's Five Decisions (binding)

| # | Decision | Captured in spec at |
|---|---|---|
| 1 | N=5 per firm in v1 with mix of PA and Eval | §7.1 schema `target_pa_slots=3, target_eval_slots=2` (per-firm configurable) |
| 2 | Daily refresh at ~5pm MST | §7.4 `00:00 UTC daily` (5pm MST winter / 6pm MDT summer; user's 5pm MDT preference collides with `ralph-data-refresh @ 23:00 UTC`; collision resolution documented in §15) |
| 3 | Include Goat in v1 | §7.1 seed INSERT covers Apex + Tradeify + MFFU + Lucid + Bulenox + Goat |
| 4 | Explicit `--bypass-bench` deployment flag with audit log | §7.9 + ISC-49 (new `bench_bypass_log` table) |
| 5 | Full implementation (not phased trickle) | §12 Implementation Plan = all of F1–F8 |

---

## 7. Detailed Specification

### 7.1 Database Schema (F1)

**Migration file:** `~/live/ralph-trades-v3/engine/migrations/v5.2.0_forward_test_bench.sql`

```sql
-- ===== F1.1: sim_accounts.role column =====
ALTER TABLE sim_accounts
    ADD COLUMN role VARCHAR(20) NOT NULL DEFAULT 'copy_master'
        CHECK (role IN ('copy_master','bench','test','retired'));

-- Backfill: SimRalph-N → 'bench' candidates (those not currently feeding live)
-- SimCT-{firm}-N → 'copy_master'
-- 'First Demo Test', 'SimRalph-test' → 'test'
UPDATE sim_accounts SET role = 'test' WHERE name IN ('First Demo Test','SimRalph-test');
UPDATE sim_accounts SET role = 'copy_master' WHERE name LIKE 'SimCT-%';
UPDATE sim_accounts SET role = 'bench' WHERE name LIKE 'SimRalph-%' AND name <> 'SimRalph-test';

CREATE INDEX idx_sim_accounts_role ON sim_accounts(role);

-- ===== F1.2: forward_test_config (per-firm bench sizing) =====
CREATE TABLE forward_test_config (
    firm VARCHAR(50) PRIMARY KEY,
    target_bench_size INTEGER NOT NULL DEFAULT 5,
    target_pa_slots INTEGER NOT NULL DEFAULT 3,
    target_eval_slots INTEGER NOT NULL DEFAULT 2,
    enabled BOOLEAN NOT NULL DEFAULT true,
    notes TEXT,
    created_at TIMESTAMP DEFAULT now(),
    updated_at TIMESTAMP DEFAULT now(),
    CONSTRAINT bench_slot_split_check
        CHECK (target_pa_slots + target_eval_slots <= target_bench_size)
);

INSERT INTO forward_test_config (firm, target_bench_size, target_pa_slots, target_eval_slots) VALUES
    ('apex',     5, 3, 2),
    ('tradeify', 5, 3, 2),
    ('mffu',     5, 3, 2),
    ('lucid',    5, 3, 2),
    ('bulenox',  5, 3, 2),
    ('goat',     5, 3, 2);

-- ===== F1.3: forward_test_bench (the canonical bench table) =====
CREATE TABLE forward_test_bench (
    id SERIAL PRIMARY KEY,
    winner_id UUID NOT NULL REFERENCES winners(id) ON DELETE RESTRICT,
    firm VARCHAR(50) NOT NULL REFERENCES forward_test_config(firm) ON DELETE RESTRICT,
    sim_account_id INTEGER NOT NULL REFERENCES sim_accounts(id) ON DELETE RESTRICT,

    -- Lifecycle status
    status VARCHAR(20) NOT NULL DEFAULT 'testing',
        -- testing | graduated | retired | failed | re_evaluate

    -- Per-phase forward scores (single seat scores for both phases independently)
    forward_score_pa NUMERIC(6,3),
    forward_score_eval NUMERIC(6,3),
    graduated_pa_at TIMESTAMP,
    graduated_eval_at TIMESTAMP,

    -- Backtest snapshots taken AT ENROLLMENT (immutable — CRITICAL per ISC-39)
    backtest_expectancy_per_trade NUMERIC(12,4) NOT NULL,
    backtest_pa_score_at_enrollment NUMERIC(12,2),
    backtest_eval_score_at_enrollment NUMERIC(12,2),
    backtest_training_end_date DATE NOT NULL,
    expected_weekly_trades NUMERIC(6,2),

    -- Forward-test observation state (populated by refresh_bench.ts)
    sim_trade_count INTEGER NOT NULL DEFAULT 0,
    sim_session_count INTEGER NOT NULL DEFAULT 0,
    sim_eligible_session_count INTEGER NOT NULL DEFAULT 0,
    last_fill_at TIMESTAMP,
    quarantine_events INTEGER NOT NULL DEFAULT 0,
    dll_breaches INTEGER NOT NULL DEFAULT 0,

    -- Lifecycle timestamps
    enrolled_at TIMESTAMP NOT NULL DEFAULT now(),
    retired_at TIMESTAMP,
    upstream_demoted_at TIMESTAMP,
    retire_reason VARCHAR(50),
        -- decay | timeout | rule_violation | quarantine | upstream_demoted | rotated_out | cross_firm_collapse | edge_rejected_post_verify

    CONSTRAINT bench_status_chk
        CHECK (status IN ('testing','graduated','retired','failed','re_evaluate')),
    CONSTRAINT bench_retire_reason_chk
        CHECK (retire_reason IS NULL OR retire_reason IN
              ('decay','timeout','rule_violation','quarantine','upstream_demoted','rotated_out','cross_firm_collapse','edge_rejected_post_verify')),
    CONSTRAINT bench_terminal_has_reason
        CHECK ((status IN ('retired','failed')) = (retire_reason IS NOT NULL))
);

-- Same winner can be re-enrolled after retirement; cannot have two active testing rows per firm
CREATE UNIQUE INDEX idx_bench_unique_active
    ON forward_test_bench (winner_id, firm)
    WHERE status IN ('testing','graduated');

-- One bench strategy per sim master (prevents quarantine cascade — ISC-53)
CREATE UNIQUE INDEX idx_bench_one_per_master
    ON forward_test_bench (sim_account_id)
    WHERE status IN ('testing','graduated');

CREATE INDEX idx_bench_firm_status ON forward_test_bench(firm, status);
CREATE INDEX idx_bench_winner ON forward_test_bench(winner_id);
CREATE INDEX idx_bench_status_enrolled ON forward_test_bench(status, enrolled_at);

-- ===== F1.4: bench_bypass_log (every --bypass-bench writes here) =====
CREATE TABLE bench_bypass_log (
    id SERIAL PRIMARY KEY,
    operator VARCHAR(50) NOT NULL,                 -- 'jonathan' | 'cron' | <agent-id>
    reason TEXT NOT NULL,
    winner_id UUID NOT NULL REFERENCES winners(id),
    firm VARCHAR(50) NOT NULL,
    phase VARCHAR(10) NOT NULL,                    -- 'eval' | 'pa'
    target_account_name VARCHAR(100),              -- the prop_farm_accounts.account_name this bypass enabled
    bypassed_at TIMESTAMP NOT NULL DEFAULT now(),
    CONSTRAINT bypass_phase_chk CHECK (phase IN ('eval','pa'))
);

CREATE INDEX idx_bypass_log_firm_time ON bench_bypass_log(firm, bypassed_at DESC);

-- ===== F1.5: hard invariants enforcing anti-criteria =====

-- ISC-34: prevent updating live_strategies tied to active real account through bench tool
-- (Enforced in app code, not DB — too expensive in a trigger; refresh_bench.ts must check)

-- ISC-20: ensure bench masters never get linked to real accounts
CREATE OR REPLACE FUNCTION block_real_account_on_bench_master()
RETURNS TRIGGER AS $$
DECLARE
    sim_role VARCHAR(20);
BEGIN
    SELECT role INTO sim_role FROM sim_accounts WHERE id = NEW.sim_account_id;
    IF sim_role = 'bench' AND NEW.status IN ('eval','eval_passed','pa_pending','pa_active','funded') THEN
        RAISE EXCEPTION 'Cannot assign bench master (sim_account_id=%) to real prop firm account', NEW.sim_account_id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER prop_farm_accounts_block_bench_master
    BEFORE INSERT OR UPDATE OF status, sim_account_id ON prop_farm_accounts
    FOR EACH ROW
    EXECUTE FUNCTION block_real_account_on_bench_master();
```

**Verification probe (fresh agent runs this):**
```bash
ssh dora 'PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -c "
SELECT
    (SELECT COUNT(*) FROM forward_test_config) AS firms,
    (SELECT COUNT(*) FROM sim_accounts WHERE role='\''bench'\'') AS bench_seats,
    (SELECT COUNT(*) FROM information_schema.tables WHERE table_name IN
        ('\''forward_test_bench'\'','\''forward_test_config'\'','\''bench_bypass_log'\'')) AS new_tables;
"'
# Expected: firms=6, bench_seats >= 9 (the dark SimRalph-N), new_tables=3
```

### 7.2 Sim Account Provisioning (F8) — **typed capability path authorized; adapter pending**

**Current execution boundary:** Agent-initiated NinjaTrader and provider actions are authorized only through the reviewed production capability contract in `docs/PRODUCTION_OPERATION_CAPABILITIES.md`. The shipped default still has no operational adapter, so F8 remains owner-attended until a separately reviewed adapter is bound. This is an implementation-status constraint, not a blanket authorization denial.

- **Owner-attended provisioning (until the adapter is bound, ~3-4h total):**
  1. Open NinjaTrader, Connections → Simulator → create `SimRalph-21` through `SimRalph-30` (10 new sim accounts).
  2. For each, note the `tradovate_account_id` NT assigns.
  3. Configure CrossTrade pipe for each (per existing convention used by `SimCT-{firm}-N` masters).
  4. Hand a CSV/JSON list to the agent: `{name, tradovate_account_id}` × 10.

- **Agent does (programmatic, ~30 min):**
  1. Receive Jonathan's list of 10 new sim accounts.
  2. INSERT 10 rows into `sim_accounts` with `role='bench'`, `is_active=true`, `environment='demo'`, `balance=50000`.
  3. Verify each via `SELECT id, name, tradovate_account_id, role, is_active FROM sim_accounts WHERE name LIKE 'SimRalph-2_' OR name LIKE 'SimRalph-30'`.
  4. Run a 24h heartbeat probe (ISC-48): enroll one low-friction donchian-CL strategy on each new seat with `is_enabled=true`; revisit 24h later; verify ≥1 fill in `nt_executions` AND zero `orphan_quarantined_at`. Document outcome in `~/live/ralph-trades-v3/docs/forward-testing/bench-seed-log.md`.
  5. For each **existing dark `SimRalph-N` (N ∈ 2,12..19)**: document in same `bench-seed-log.md` — was it ever active, what strategy, why retired (read git log of `live_strategies` rows + DB history). Heartbeat-fail seats: flip `sim_accounts.role` from `bench` to `retired` and flag to Jonathan.

**Hard stop:** if the heartbeat probe fails on ≥3 of 10 new seats, STOP F8 and surface to Jonathan — possible CrossTrade pipe or NT API issue.

**Verification probe:**
```bash
ssh dora 'PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -c "
SELECT name, role, is_active, tradovate_account_id FROM sim_accounts WHERE role = '\''bench'\'' ORDER BY name;
"'
# Expected: 30 rows (after F8 ships, before any heartbeat-fail retirements), all role='bench' is_active=true
```

**Verification probe:**
```bash
ssh dora 'PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -c "
SELECT name, role, is_active FROM sim_accounts WHERE role = '\''bench'\'' ORDER BY name;
"'
# Expected: 30 rows, all is_active=true, all role='bench'
```

### 7.3 Refresh Tool (F2) — `scripts/refresh_bench.ts`

**Location:** `~/live/ralph-trades-v3/scripts/refresh_bench.ts`
**Language:** Bun TypeScript (per CLAUDE.md operational rule — bun/bunx always, never npm/npx).
**Database client:** `pg` (already in `engine/` deps via npm bridge OR direct psql via Bun.spawn — fresh agent picks the cleaner path matching existing scripts).

**CLI interface:**

```
bun ~/live/ralph-trades-v3/scripts/refresh_bench.ts <command> [options]

Commands:
  update            Update sim_trade_count, forward_scores, hit-rate for all testing/graduated rows
  graduate          Run graduation predicates; testing → graduated where qualified
  retire            Run retirement predicates; testing/graduated → retired/failed where qualified
  enroll            Fill empty bench seats by enrolling top-N firm/phase winners
  rotate            For full benches: if better candidate available, replace worst
  full              All of the above in sequence (update → retire → enroll → rotate → graduate)
  status            Print per-firm bench inventory (CLI table)
  --firm <firm>     Limit to one firm (default: all enabled firms in forward_test_config)
  --dry-run         Print SQL it would execute, write nothing
  --json            JSON output for programmatic consumption
  --confirm         Required for `enroll --first-run` (initial bench seeding)
  --allow-roll-test Permit enrollment of a winner with contract roll in next 14d (ISC-46 override)
  --force           Permit per-firm bench size > 4 (ISC-37 override; logs loudly)
  --re-enroll <winner_id>  Re-enroll a previously-retired winner manually (ISC-50)

Options:
  --max-bench-per-firm <N>   Override config (rare; logs warning)
  --emit-telegram            Emit Telegram digest (cron path uses this; manual path doesn't)

NOTE: `--bypass-bench` does NOT live here. The bypass flag is on the deploy path
(FindStrategy deploy SQL emitter; see §7.9). The refresh tool never deploys to real
accounts and so has nothing to bypass.
```

**Order of operations in `full` (CRITICAL — sequence matters):**

```
1. UPDATE  → recompute sim_trade_count, forward_score_pa, forward_score_eval,
             sim_eligible_session_count from live_positions/nt_executions
             (NOT from live_strategies.last_signal_time/total_pnl — ISC-52)
2. RETIRE  → testing/graduated rows hitting retirement predicates (§9)
3. ENROLL  → empty (firm, phase) slots filled from top-N firm-scored winners
4. ROTATE  → if firm's bench is full but better candidate exists,
             retire worst-scoring testing row and enroll candidate
5. GRADUATE → testing rows hitting graduation predicates (§9)
6. LEARN   → write deltas to forward_test_learnings.jsonl
7. DIGEST  → if --emit-telegram AND (graduations + retirements + enrollments > 0):
             POST to Telegram. If 0 delta: silent (no spam).
8. ALERT   → if step 1-6 raised an exception: separate ALERT-on-failure Telegram (ISC-51)
```

**Key behaviors:**

- **Idempotent.** Re-running `full` immediately after a successful run should be a no-op.
- **Single-instance lock.** PID-file at `/tmp/refresh_bench.lock` with PID-liveness reclaim (pattern from IPT Ratio Optimizer Phase 1).
- **Read-only against `ralph-live` and `ralph-engine`** — never restart, kill, or signal these services.
- **CRITICAL safety:** when modifying any `live_strategies` row, FIRST verify the row's `sim_account_id` does NOT appear in `prop_farm_accounts` with status IN (`pa_active`, `funded`). Fail-closed.
- **Live-fill reverify:** before retiring or graduating, re-read `live_positions` for the master; defer if a position is open (ISC-47).
- **Snapshot guard:** never overwrite `backtest_*_at_enrollment` columns. They are immutable from enrollment forward.

**Pseudocode for enrollment (the trickiest path):**

```typescript
async function enrollSlot(firm: string, phase: 'pa' | 'eval'): Promise<EnrollmentResult> {
    const config = await getFirmConfig(firm);
    const currentSlots = await countActiveSlots(firm, phase);  // status IN testing+graduated
    const target = phase === 'pa' ? config.target_pa_slots : config.target_eval_slots;
    if (currentSlots >= target) return { skipped: 'slot_full' };

    // Pull top-N candidates from leaderboard API (NOT raw winner_firm_scores — see FindStrategy gotcha #1)
    const candidates = await fetch(`https://ralph.rhds.dev/api/categories/firm/${firm}?phase=${phase}&limit=20`);

    for (const candidate of candidates) {
        // Reject if instrument inactive
        if (!await isInstrumentActive(candidate.instrument_id)) continue;

        // Reject if look-ahead leakage (ISC-45)
        if (await trainingWindowOverlapsLast14Days(candidate.winner_id)) continue;

        // Reject if blown within last 60 days
        if (await blownRecently(candidate.winner_id, 60)) continue;

        // Reject if already on live for a PA/funded account
        if (await isLiveOnRealAccount(candidate.winner_id)) continue;

        // Reject if contract roll within 14 days (ISC-46) unless --allow-roll-test
        if (await contractRollWithin14Days(candidate.instrument_id) && !allowRollTest) continue;

        // Find a bench seat (sim_accounts.role='bench' with no active live_strategies row)
        const seat = await findFreeBenchSeat();
        if (!seat) {
            log.warn(`No free bench seat for ${firm}/${phase}; provision more or reduce target_bench_size`);
            return { skipped: 'no_free_seat' };
        }

        // Snapshot backtest scores at enrollment (NEVER overwrite)
        const winner = await getWinner(candidate.winner_id);
        const enrollment = {
            winner_id: candidate.winner_id,
            firm: firm,
            sim_account_id: seat.id,
            backtest_expectancy_per_trade: computePerTradeExpectancy(winner),
            backtest_pa_score_at_enrollment: winner.firm_pa_score[firm] ?? null,
            backtest_eval_score_at_enrollment: winner.firm_eval_score[firm] ?? null,
            backtest_training_end_date: winner.training_end_date,
            expected_weekly_trades: winner.trades_per_tradeable_day * 5,
        };

        // Begin transaction:
        //   1. INSERT into forward_test_bench (snapshot row)
        //   2. INSERT into live_strategies (winner_id, sim_account_id, is_enabled=true, ...session_params from firm rules)
        //   3. COMMIT
        await db.transaction(async (tx) => {
            await tx.insert('forward_test_bench', enrollment);
            await tx.insert('live_strategies', {
                winner_id: candidate.winner_id,
                sim_account_id: seat.id,
                is_enabled: true,
                contract_size: 1.0,
                max_positions: 1,
                session_start: candidate.session_start,
                session_end: candidate.session_end,
                daily_loss_limit: firmRules[firm].dll,
                max_drawdown: firmRules[firm].mdd,
            });
        });

        return { enrolled: candidate.winner_id, seat: seat.name };
    }

    return { skipped: 'no_candidates' };
}
```

### 7.4 Cron Configuration (F3)

**Systemd unit:** `~/live/ralph-trades-v3/scripts/forward-test-bench-refresh.{timer,service}` (sibling to existing ralph-* timers).

```ini
# forward-test-bench-refresh.timer
[Unit]
Description=Ralph V5.2 Forward-Test Bench Refresh Timer

[Timer]
# 00:00 UTC daily = 5pm MST (winter) / 6pm MDT (summer)
# Chosen for clean separation from ralph-data-refresh (23:00 UTC) and ralph-winner-reeval (23:30 UTC).
# After-futures-close, before next pre-market work.
OnCalendar=*-*-* 00:00:00
Persistent=true

[Install]
WantedBy=timers.target
```

```ini
# forward-test-bench-refresh.service
[Unit]
Description=Ralph V5.2 Forward-Test Bench Refresh
After=network.target postgresql.service

[Service]
Type=oneshot
WorkingDirectory=/home/administrator/live/ralph-trades-v3
EnvironmentFile=-/home/administrator/live/ralph-trades-v3/engine/.env
ExecStart=/home/administrator/.bun/bin/bun /home/administrator/live/ralph-trades-v3/scripts/refresh_bench.ts full --emit-telegram
TimeoutStartSec=1800

[Install]
WantedBy=default.target
```

**Wrapper script — MUST follow gotcha #81 pattern (set -e + EXIT_CODE=$? is silently broken):**

```bash
#!/usr/bin/env bash
# forward-test-bench-refresh-wrapper.sh
set -euo pipefail

# Per gotcha #81: capture exit code via fallback, not direct assignment under set -e
EXIT_CODE=0
TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}"
TELEGRAM_CHAT_ID="${TELEGRAM_CHAT_ID:-}"

send_tg() {
    [ -z "$TELEGRAM_BOT_TOKEN" ] && return 0
    curl -s -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
        -d "chat_id=${TELEGRAM_CHAT_ID}" --data-urlencode "text=$1" >/dev/null
}

send_tg "🪑 forward-test-bench-refresh STARTING ($(date -u +%H:%M:%S))"

bun /home/administrator/live/ralph-trades-v3/scripts/refresh_bench.ts full --emit-telegram \
    || EXIT_CODE=$?

if [ "$EXIT_CODE" -ne 0 ]; then
    send_tg "🚨 forward-test-bench-refresh FAILED (exit=${EXIT_CODE}) — investigate"
    exit "$EXIT_CODE"
fi
```

**Installation steps (fresh agent runs on dora):**
```bash
# Copy unit files
sudo cp forward-test-bench-refresh.{timer,service} /etc/systemd/user/  # OR per-user equivalent
systemctl --user daemon-reload
systemctl --user enable forward-test-bench-refresh.timer
systemctl --user start forward-test-bench-refresh.timer
systemctl --user list-timers | grep forward-test-bench
```

**Collision verification (must pass before enabling):**
```bash
bun ~/.claude/PAI/Tools/ListActiveCrons.ts --format=json | jq '.jobs[] | select(.name | test("forward-test-bench"))'
# Expected: empty (no pre-existing crons by this name)

ssh dora 'systemctl --user list-timers --all | grep "00:00 UTC"'
# Expected: only forward-test-bench-refresh
```

### 7.5 Dashboard Route (F4) — `/forward-test`

**Location:** `dashboard/src/app/forward-test/page.tsx`
**API route:** `api/src/routes/forward-test.ts` mounted in `api/src/index.ts`

**API endpoints:**

```
GET /api/forward-test/bench?firm=<firm>&status=<status>
  → Returns: [{
      id, winner_id, winner_name, firm, status,
      sim_master_name, instrument, sim_trade_count,
      forward_score_pa, forward_score_eval,
      graduated_pa_at, graduated_eval_at,
      enrolled_at, days_on_bench, session_eligibility_hit_rate,
      deploy_sql_eval, deploy_sql_pa
  }]

GET /api/forward-test/summary
  → Returns: { firms: [{firm, target_bench_size, current_testing, current_graduated, current_retired, ready_pa, ready_eval}] }

GET /api/forward-test/learnings?days=14
  → Returns: [{date, winner_name, firm, retire_reason, backtest_pnl, sim_pnl, gap_pct}]
```

**Dashboard UI layout:**

```
┌───── /forward-test (Ready-To-Deploy Inventory) ─────┐
│                                                      │
│  FIRM     PA Ready  Eval Ready  Testing  Total      │
│  apex      3/3       2/2         0       5/5        │
│  tradeify  2/3       1/2         2       5/5        │
│  mffu      1/3       0/2         4       5/5        │
│  ...                                                 │
│                                                      │
│  ┌─ Apex — PA Ready ─────────────────────────────┐  │
│  │ ► Cosmic Dragon  MCL.v.0  forward_score=0.92 │  │
│  │   126 trades over 21d  [Copy Deploy SQL]     │  │
│  │ ► Phantom Condor NQ.v.0  forward_score=0.84  │  │
│  │   92 trades over 18d   [Copy Deploy SQL]     │  │
│  │ ► ...                                          │  │
│  └────────────────────────────────────────────────┘  │
│                                                      │
│  [+ Show Retired (7-day)] [+ Show Failed]            │
│  [+ Recent Learnings: backtest-vs-sim gaps]          │
└──────────────────────────────────────────────────────┘
```

**Deploy SQL widget:**
When user clicks "Copy Deploy SQL", produce the same SQL FindStrategy emits today (the 2-row pattern: `prop_farm_accounts` INSERT + `live_strategies` UPSERT — per FindStrategy gotcha #8). Toggle controls whether to use bench's sim master or user's target SimCT master.

### 7.6 FindStrategy Integration (F5) — Three-Tier Bench-First Ranking

**Touched files:**
- `~/.claude/skills/FindStrategy/Tools/Recommend.ts` — read bench first, three-tier
- `~/.claude/skills/FindStrategy/Workflows/RecommendEval.md` — describe three-tier ranking
- `~/.claude/skills/FindStrategy/Workflows/RecommendPA.md` — same
- `api/src/routes/forward-test.ts` — exposes `/api/forward-test/bench/provisional` endpoint (this PR)

**Why three tiers (revised 2026-05-22 — issue #353):**

The original two-tier design ("graduated" OR "backtest-only fallback") collapses to the **backtest-only fallback in every empirical case today**, because `forward_test_bench.graduated_pa_at` and `graduated_eval_at` are 0%-populated on dora (verified 2026-05-22: 0/64 rows). Strategies on the bench accumulating trades and forward scores are **invisible** to FindStrategy, so operators get "NO FORWARD-TESTED STRATEGIES" and fall through to raw backtest picks — defeating the bench's purpose.

The fix: introduce a **bench-provisional tier** between graduated and backtest-only. Bench-provisional = "enrolled with trades, NOT yet graduated". Operators can deploy from this tier with `--bypass-bench` and an explicit reason, knowing the strategy has at least some live-sim observation but has not cleared the full graduation threshold.

**Three-tier output:**

1. ✅ **Forward-tested winners (graduated)** — full bench observation cleared graduation thresholds. Recommended for deploy without caveat. (Today: 0 rows — see graduation gap below.)
2. ⚠️ **Bench-provisional winners (enrolled with trades, NOT graduated)** — strategy is observable on the bench accumulating trades and forward_score, but has not yet hit graduation. Deploy requires `--bypass-bench` flag. **Display loudly with graduation-distance columns.**
3. ⚠️ **Backtest-only winners (no bench data)** — fallback. No live-sim observation. Highest deployment risk.

**Ranking rule for tier 2 (bench-provisional):**

```sql
-- Latest snapshot per (firm, winner_id) — collapse multi-row history via MAX(enrolled_at).
-- Bench-provisional definition: status='testing' AND sim_trade_count > 0 AND
-- (graduated_pa_at IS NULL AND graduated_eval_at IS NULL).
WITH latest_snapshot AS (
  SELECT firm, winner_id, MAX(enrolled_at) AS latest_enrolled_at
  FROM forward_test_bench
  WHERE firm = $1
    AND status = 'testing'
    AND sim_trade_count > 0
    AND graduated_pa_at IS NULL
    AND graduated_eval_at IS NULL
  GROUP BY firm, winner_id
)
SELECT
  b.winner_id,
  w.name AS winner_name,
  b.firm,
  b.sim_trade_count,
  b.forward_score_pa,
  b.forward_score_eval,
  b.enrolled_at,
  ROUND(EXTRACT(EPOCH FROM (now() - b.enrolled_at)) / 86400.0)::int AS days_on_bench,
  20 - b.sim_trade_count AS trades_to_graduation,
  14 - ROUND(EXTRACT(EPOCH FROM (now() - b.enrolled_at)) / 86400.0)::int AS days_to_graduation
FROM forward_test_bench b
JOIN latest_snapshot ls ON ls.firm = b.firm
                       AND ls.winner_id = b.winner_id
                       AND ls.latest_enrolled_at = b.enrolled_at
JOIN winners w ON w.id = b.winner_id
ORDER BY b.sim_trade_count DESC, COALESCE(b.forward_score_pa, b.forward_score_eval) DESC NULLS LAST;
```

**Display columns for tier 2 rows:**

| Column | Source | Rationale |
|---|---|---|
| Winner name | `winners.name` | Identification |
| Trades | `sim_trade_count` | Primary signal — how much live observation |
| Forward score | `forward_score_pa` or `forward_score_eval` (phase-keyed) | Quality of observation |
| Enrolled (date) | `enrolled_at` | When observation began |
| Days-in-bench | derived from `enrolled_at` | How long observed |
| **Graduation distance — trades** | `"sim_trade_count/20"` (e.g., `"8/20"`) | Loud reminder this row is NOT graduated |
| **Graduation distance — days** | `"days_on_bench/14"` (e.g., `"3/14"`) | Same |

**Graduation thresholds (arithmetic):**

A bench row graduates when ALL three conditions are met:
- `days_on_bench >= 14`, AND
- `sim_trade_count >= 20`, AND
- `forward_score_<phase> >= 0.70`

Sources: `engine/src/jobs/forward_test_bench.py` and the §7.1 schema spec. Each threshold has independent validation purpose (time = regime exposure; trades = sample size; score = quality floor).

**Modified ranking logic (replaces original 5-step):**

```
1. Query forward_test_bench tier 1 (graduated) per firm:
     WHERE firm=<firm>
       AND ((phase='eval' AND graduated_eval_at IS NOT NULL)
         OR (phase='pa' AND graduated_pa_at IS NOT NULL))
     ORDER BY forward_score_<phase> DESC NULLS LAST.
   If results: present as "✅ Forward-tested winners (graduated)" tier.

2. Query forward_test_bench tier 2 (bench-provisional) per firm:
     Latest snapshot per (firm, winner_id) — see SQL above.
     ORDER BY sim_trade_count DESC, forward_score_<phase> DESC NULLS LAST.
   If results: present as "⚠️ Bench-provisional winners (NOT graduated — `--bypass-bench` required)" tier
   WITH per-row graduation-distance columns (`X/20 trades`, `Y/14 days`).

3. Query dashboard leaderboard API for tier 3 (backtest-only).
   Present as "⚠️ Backtest-only winners (no bench data)" tier.

4. "NO FORWARD-TESTED STRATEGIES" fallback fires ONLY when both tier 1 AND tier 2 are empty:
   "⚠️ NO FORWARD-TESTED OR BENCH-PROVISIONAL STRATEGIES FOR <firm>.
   Bench is empty or no enrolled candidates have trades.
   Consider running `bun refresh_bench.ts enroll --firm <firm>` or use --bypass-bench
   for this purchase with operator reason."
```

**Risk surface (deliberate UX):** bench-provisional rows MUST be visually distinct from graduated rows. Operators have historically conflated "looked good in backtest" with "safe to deploy" (see §2.2 cost-of-gap incidents). Provisional rows include the graduation-distance columns as a forcing function — operator sees `12/20 trades` and `7/14 days` and is reminded the row has NOT met the bench gate.

**Empirical state at PRD-revision time (2026-05-22, verified on dora `forward_test_bench`):**

| Tier | Count (all firms) | Count (bulenox) |
|---|---|---|
| Tier 1 (graduated, `graduated_*_at IS NOT NULL`) | **0** | **0** |
| Tier 2 (bench-provisional, `status='testing' AND sim_trade_count > 0`, latest snapshot per `(firm, winner_id)`) | **6** | **1** |
| Tier 3 (backtest-only, via `winner_firm_scores`) | hundreds | hundreds |

The bench-provisional tier rescues 6 rows that today fall through to backtest-only fallback. The two concrete test cases from issue #353 (Alpha Monk `21aa8527…`, Phantom Storm `515e015d…`) both appear in tier 2 history snapshots; Alpha Monk is currently the sole bulenox tier-2 row.

**Endpoint (this PR adds):** `GET /api/forward-test/bench/provisional?firm=<firm>` returns the tier 2 rows. See §7.5 for the full forward-test API surface.

### 7.7 Audit Cohort Integration (F6)

**Touched file:** `~/.claude/skills/PostMarketCheck/` workflows + audit SQL queries.

**Change:** post-market audit must distinguish bench fills from live fills. The simplest signal:

```sql
SELECT
    e.id,
    e.execution_time,
    e.account_id,
    e.realized_pnl,
    CASE
        WHEN sa.role = 'bench' THEN true
        ELSE false
    END AS is_bench
FROM nt_executions e
JOIN sim_accounts sa ON sa.tradovate_account_id = e.account_id
WHERE e.execution_time >= CURRENT_DATE
```

The audit pages Jonathan on real-account fidelity drift only. Bench fills are recorded but excluded from "did live match backtest?" alarms. Bench-vs-backtest gaps are surfaced via the learning loop (§7.8), not the post-market page.

### 7.8 Learning Loop (F7)

**File:** `~/.pai/MEMORY/LEARNING/forward_test/forward_test_learnings.jsonl` (append-only).

**Schema per line:**
```json
{
  "timestamp": "2026-06-01T00:00:00Z",
  "event": "retired" | "failed" | "graduated" | "upstream_demoted",
  "winner_id": "uuid",
  "winner_name": "Cosmic Dragon",
  "firm": "goat",
  "phase": "pa",
  "days_on_bench": 14,
  "sim_trade_count": 42,
  "backtest_expectancy_per_trade": 12.45,
  "sim_expectancy_per_trade": 4.20,
  "forward_score_pa": 0.34,
  "gap_pct": -66.3,
  "retire_reason": "decay",
  "session_eligibility_hit_rate": 0.92,
  "quarantine_events": 0,
  "dll_breaches": 0,
  "notes": ""
}
```

**Weekly digest cron** (Mon 12:00 UTC, after winner-refresh completes):
```bash
bun ~/live/ralph-trades-v3/scripts/forward_test_weekly_digest.ts
# Computes:
#  - top 5 backtest-over-optimistic strategies last 7d
#  - graduation/retirement rate per firm
#  - average gap_pct trending
# POSTs single Telegram message + writes Markdown summary to
#   ~/.pai/MEMORY/LEARNING/forward_test/weekly/YYYY-MM-DD.md
```

### 7.9 `--bypass-bench` Deployment Flag (Decision 4)

**Where it lives:** the FindStrategy deploy SQL generator AND any future "deploy this winner to a real account" tool.

**Semantics:**

```
Without --bypass-bench:
  Tool refuses to emit deploy SQL for a winner that does NOT have:
    status='graduated' AND graduated_<phase>_at IS NOT NULL
  for the target firm.
  Error: "Winner <name> has not graduated forward-test for <firm> <phase>.
          Run refresh_bench.ts enroll --firm <firm> OR use --bypass-bench --reason=<text>."

With --bypass-bench --reason="<text>":
  1. Refuse if --reason is missing or < 16 chars (force real justification).
  2. INSERT INTO bench_bypass_log (operator, reason, winner_id, firm, phase, target_account_name).
  3. Emit deploy SQL.
  4. Echo: "⚠️ Bypassed bench. Reason: <text>. Logged at bench_bypass_log.id=<N>."

Weekly digest surfaces:
  - Total bypasses last 7d
  - Per-firm bypass rate
  - Bypasses that subsequently blew (cross-join with prop_farm_accounts.blown_date)
```

**Code locations to wire:**
- `~/.claude/skills/FindStrategy/Tools/Recommend.ts` — emit SQL only if bench-graduated OR bypass flag present
- Future `deploy_winner.ts` tool (if/when created)

---

## 8. Forward Score Formula (precise spec — self-contained, no external SCORING.md needed)

**Per-trade expectancy ratio**, not aggregate PnL ratio. Calendar-window-mismatch and zero/negative-denominator failures are eliminated by snapshotting the denominator at enrollment.

### 8.1 Variable definitions and exact column sources

| Variable | Source | Notes |
|---|---|---|
| `backtest_expectancy_per_trade` | `SELECT runs.avg_trade_value FROM runs JOIN winners ON winners.run_id = runs.id WHERE winners.id = <winner_id>` | Snapshot at enrollment, written to `forward_test_bench.backtest_expectancy_per_trade`. **NEVER overwrite** (ISC-39). |
| `backtest_training_end_date` | `runs.backtest_end` via the same JOIN | Snapshot at enrollment to `forward_test_bench.backtest_training_end_date`. |
| `sim_expectancy_per_trade` | computed from closed `live_positions` (where ralph-live writes `realized_pnl` at exit) — see §8.2 canonical query | Read on every refresh from fills, NOT from `live_strategies.total_pnl` (ISC-52). |
| `sim_trade_count` | closed `live_positions` rows attributed to bench master (via `live_strategies.role='bench'`), after enrolled_at | See §8.2. |
| `sim_session_count` | distinct trading dates with at least one closed bench position between enrolled_at and now | See §8.2. |
| `sim_eligible_session_count` | **PRIMARY**: `COUNT(DISTINCT session_date)` FROM `session_events` JOIN `live_strategies` (role='bench') WHERE sim_account_id matches and session_date ≥ enrolled_at. **FALLBACK**: distinct `nt_executions.nt_time::date` when primary returns 0 rows (bench row enrolled before v5.2.1 writer landed). | Engine writes one `session_events` row per enabled live_strategy at each market-open day-boundary (`engine/src/live/executor.py::_write_session_events`, issue #262, migration `v5.2.1_session_events.sql`). True eligibility — counts every session the strategy was theoretically eligible to trade, regardless of whether it actually fired. |
| `expected_sessions` (for survival_factor) | `sim_session_count` (i.e., trading days elapsed since enrollment, not calendar days) | Trading days; excludes weekends + futures holidays. |
| `expected_weekly_trades` | `winners.trades_per_tradeable_day * 5` | Snapshot at enrollment. |
| `quarantine_events` | `COUNT(*)` from `live_strategies.orphan_quarantined_at` history (or equivalent audit log) for this strategy since enrolled_at | Incremented at every quarantine entry. |
| `dll_breaches` | `COUNT(*)` of daily-loss-limit hit events for this strategy since enrolled_at | Read from `live_strategies` audit history or `nt_executions` aggregation. |

### 8.2 Canonical SQL to compute sim observations (per bench row)

> **Schema-reality (2026-05-15, issue #259):** Rewritten to match dora prod.
> The prior version referenced `nt_executions.realized_pnl`, `nt_executions.execution_time`,
> `nt_executions.account_id`, and a `signal_events` table — all four were phantoms.
> The corrected query reads closed-position rollups from `live_positions` (where ralph-live
> already writes `realized_pnl` at exit).
>
> **Session-eligibility primary+fallback (2026-05-16, issue #262):** session-eligibility
> now reads PRIMARY from `session_events` (engine writer at every market-open day-boundary,
> see `engine/src/live/executor.py::_write_session_events`) and FALLBACK to the legacy
> `nt_executions.nt_time` distinct-date approximation. Fallback fires only when primary
> returns 0 — protects bench rows enrolled before `v5.2.1_session_events.sql` deployed.
> Code is canonical at `scripts/refresh_bench.ts`.

```sql
WITH bench_fills AS (
    SELECT lp.realized_pnl,
           lp.closed_at,
           DATE(lp.closed_at) AS trade_date
    FROM live_positions lp
    JOIN live_strategies ls ON lp.live_strategy_id = ls.id
    WHERE ls.sim_account_id = $sim_account_id
      AND ls.role = 'bench'
      AND lp.closed_at IS NOT NULL
      AND lp.closed_at >= $enrolled_at
),
-- PRIMARY: true session-eligibility from the engine writer.
primary_session_dates AS (
    SELECT DISTINCT se.session_date
    FROM session_events se
    JOIN live_strategies ls ON se.live_strategy_id = ls.id
    WHERE ls.sim_account_id = $sim_account_id
      AND ls.role = 'bench'
      AND se.session_date >= DATE($enrolled_at)
),
-- FALLBACK: legacy approximation, used only when primary count is 0.
fallback_session_dates AS (
    SELECT DISTINCT DATE(e.nt_time) AS session_date
    FROM nt_executions e
    JOIN sim_accounts sa ON sa.tradovate_account_id = e.account
    WHERE sa.id = $sim_account_id
      AND e.nt_time >= $enrolled_at
)
SELECT
    COUNT(*)::int AS sim_trade_count,
    COALESCE(SUM(realized_pnl), 0)::numeric AS sim_total_pnl,
    CASE WHEN COUNT(*) = 0 THEN NULL ELSE SUM(realized_pnl) / COUNT(*) END::numeric AS sim_expectancy_per_trade,
    COUNT(DISTINCT trade_date)::int AS sim_session_count,
    -- Caller picks PRIMARY when >0, else FALLBACK.
    (SELECT COUNT(*) FROM primary_session_dates)::int  AS sim_eligible_session_count_primary,
    (SELECT COUNT(*) FROM fallback_session_dates)::int AS sim_eligible_session_count_fallback,
    MAX(closed_at) AS last_fill_at
FROM bench_fills;
```

### 8.3 Score formulas

```
survival_factor   = 1 - (quarantine_events + dll_breaches) / GREATEST(sim_session_count, 1)
                    -- expected_sessions = trading days since enrolled_at (NOT calendar)

forward_score_pa  = (sim_expectancy_per_trade / backtest_expectancy_per_trade) * survival_factor
forward_score_eval = (sim_expectancy_per_trade / backtest_expectancy_per_trade) * survival_factor
                    -- Phase-distinction note: SAME fills, SAME formula. Phases differ only in
                    -- GRADUATION CRITERIA — eval phase requires fewer trades-to-target days
                    -- while PA phase requires longer survival. The bench observes ONCE,
                    -- scores TWICE against the firm's PA vs Eval target rules.

session_eligibility_hit_rate = sim_eligible_session_count / GREATEST(sim_session_count, 1)
```

### 8.4 Clamping

- `forward_score_*` is NOT clamped at 1.5 — strategies that beat their backtest are real signal. Graduation threshold is 0.70 regardless of overshoot.
- `survival_factor` clamps to [0, 1] (cannot be negative — quarantine + dll cannot exceed sessions in any sensible run).

### 8.5 Phase semantics (DORA decision, captured here for fresh-agent clarity)

**Same sim master, same fills, two scoring formulas — but different graduation criteria per phase.** A bench row "tests PA" and "tests Eval" simultaneously. The distinction is:

- **Eval graduation** focuses on cost-to-pass: requires `forward_score_eval >= 0.70` AND `sim_trade_count >= max(20, 6 × expected_weekly_trades)` AND ≥14 trading days. Optimizes for "the strategy can reach profit target inside the eval window."
- **PA graduation** focuses on extraction × survival: same forward_score floor AND same trade count, but **additionally** requires `survival_factor >= 0.95` (≤1 quarantine/DLL event per 20 sessions) AND `session_eligibility_hit_rate >= 0.70`. Optimizes for "the strategy survives long enough to compound payouts."

This is a v1 simplification — both phases use the same per-trade-expectancy ratio numerator. v2 may introduce separate `runs.avg_trade_value` snapshots if backtest scoring per phase diverges.

### 8.6 Worked examples

| Scenario | sim_exp | bt_exp | quarantine | sessions | hit_rate | forward_score | PA grad? | Eval grad? |
|---|---|---|---|---|---|---|---|---|
| Faithful execution | $50 | $52 | 0 | 14 | 1.0 | $50/$52 × 1.0 = **0.96** | ✓ | ✓ |
| Slippage drag | $35 | $52 | 0 | 14 | 1.0 | **0.67** | ✗ (need 0.70) | ✗ |
| Decay | $18 | $52 | 0 | 14 | 1.0 | **0.35** | RETIRE (<0.4) | RETIRE |
| One quarantine | $48 | $52 | 1 | 14 | 1.0 | $48/$52 × (1 - 1/14) = **0.86** | survival_factor 0.93 < 0.95 → ✗ PA, ✓ Eval | ✓ |
| Broken session config | $50 | $52 | 0 | 14 | 0.5 | **0.96** but hit_rate 0.5 < 0.7 | ✗ | ✗ |
| Negative backtest (pre-enrollment) | — | -$5 | — | — | — | **REJECT at enrollment** | n/a | n/a |

**Worked examples:**

| Scenario | sim_exp | bt_exp | quarantine | sessions | hit_rate | forward_score |
|---|---|---|---|---|---|---|
| Faithful execution | $50 | $52 | 0 | 14 | 1.0 | $50/$52 × 1.0 = **0.96** ✓ graduates |
| Slippage drag | $35 | $52 | 0 | 14 | 1.0 | $35/$52 × 1.0 = **0.67** — testing continues |
| Decay | $18 | $52 | 0 | 14 | 1.0 | $18/$52 × 1.0 = **0.35** → retires (< 0.4) |
| One quarantine event | $48 | $52 | 1 | 14 | 1.0 | $48/$52 × (1 - 1/14) = **0.86** — testing continues |
| Broken session config | $50 | $52 | 0 | 14 | 0.5 | 0.96, but **hit_rate=0.5 < 0.7** → cannot graduate |
| Negative backtest expectancy (shouldn't enroll) | — | -$5 | — | — | — | **REJECT at enrollment** (winner.status != 'discovered_positive') |

**Negative/zero denominator handling:**
- Pre-enrollment: refuse to enroll if `backtest_expectancy_per_trade <= 0`. Such winners shouldn't be on the leaderboard anyway.
- Mid-test: denominator is frozen at enrollment, cannot become zero. If somehow encountered (corrupt data): set `forward_score = null`, raise alarm.

---

## 9. Rotation State Machine

```
        ┌─────────────────┐
   ┌───►│   (not enrolled) │
   │    └────────┬─────────┘
   │             │ ENROLL
   │             ▼
   │    ┌─────────────────┐  GRADUATE_PA / GRADUATE_EVAL
   │    │     testing     │──────────────────────┐
   │    └────────┬────────┘                      │
   │             │                               ▼
   │             │                      ┌────────────────┐
   │             │                      │   graduated    │
   │             │                      │  (one or both  │
   │             │                      │   phases live) │
   │             │                      └────────┬───────┘
   │             │                               │
   │             │ DECAY/TIMEOUT/RULE/QUARANTINE │ UPSTREAM_DEMOTE
   │             ▼                               ▼
   │    ┌─────────────────┐           ┌────────────────┐
   │    │ retired/failed  │           │  re_evaluate   │
   │    └────────┬────────┘           └────────┬───────┘
   │             │                             │
   │   90 days   │   discovery produces        │   operator
   │   OR new    │   refined winner row        │   approves
   │   winner    │                             │
   └─────────────┴─────────────────────────────┘
```

**Predicates (exact SQL, executed by refresh_bench.ts):**

```sql
-- GRADUATE_PA  (testing → graduated, sets graduated_pa_at)
UPDATE forward_test_bench SET status='graduated', graduated_pa_at = now()
WHERE status='testing'
  AND graduated_pa_at IS NULL
  AND forward_score_pa >= 0.70
  AND sim_trade_count >= GREATEST(20, CEIL(6 * expected_weekly_trades))
  AND (CURRENT_DATE - enrolled_at::date) >= 14
  AND (sim_eligible_session_count > 0
       AND (sim_eligible_session_count::numeric / GREATEST(sim_session_count,1)) >= 0.70)
  AND quarantine_events = 0;

-- GRADUATE_EVAL (similar, with graduated_eval_at)
-- ... (analogous, swap forward_score_pa for forward_score_eval)

-- RETIRE_DECAY (testing or graduated → retired, reason=decay)
UPDATE forward_test_bench SET status='retired', retired_at = now(), retire_reason='decay'
WHERE status IN ('testing','graduated')
  AND (forward_score_pa < 0.40 OR forward_score_eval < 0.40)
  AND sim_trade_count >= 15
  AND (CURRENT_DATE - enrolled_at::date) >= 7;

-- RETIRE_TIMEOUT (testing → retired, reason=timeout)
UPDATE forward_test_bench SET status='retired', retired_at = now(), retire_reason='timeout'
WHERE status='testing'
  AND (CURRENT_DATE - enrolled_at::date) > 60;

-- RETIRE_OVER_CAPACITY (#1223: testing → retired, reason=over_capacity_reconcile)
-- Runs LAST in RETIRE. Drains testing rows lowest-evidence-first (unverified first,
-- ascending live_strategies.matched_trades) down to the effective per-firm target
-- (forward_test_config.enabled ? target_bench_size : 0). Occupancy counts
-- testing+graduated (enrollment's semantics); only testing rows retire. Pinned,
-- open-position, and (on enabled firms) execution-verified seats are protected.
-- Batch capped at MASS_DISABLE_THRESHOLD per run unless --wipe-bench (#375 guard
-- honored, never bypassed).

-- RETIRE_EDGE_REJECTED_POST_VERIFY (testing/graduated → retired, reason=edge_rejected_post_verify)
-- Winner edge status is authoritative: release every eligible row whose exact
-- bench pair is disabled/missing, plus at most MASS_DISABLE_THRESHOLD rows whose
-- exact enabled pair can be disabled safely. This bounded drain preserves the
-- #375 mass-disable guard while preventing disabled rows from becoming permanent
-- zombies. Both edge_rejected and edge_rejected_final qualify; FTB/strategy pins,
-- firm scope, and open bench positions remain protective. Execution-verification
-- state is deliberately not a precondition. See predicateRetireEdgeRejectedPostVerify
-- in scripts/refresh_bench.ts for the executable CTE and paired-disable transaction.

-- RE_EVALUATE (upstream demotion mid-test)
UPDATE forward_test_bench SET status='re_evaluate', upstream_demoted_at = now()
WHERE status='testing'
  AND winner_id NOT IN (SELECT winner_id FROM top_winners_per_firm WHERE firm = forward_test_bench.firm LIMIT 50)
  AND (CURRENT_DATE - enrolled_at::date) >= 14;  -- protect minimum window

-- FAIL_QUARANTINE (testing/graduated → failed, reason=quarantine)
UPDATE forward_test_bench SET status='failed', retired_at = now(), retire_reason='quarantine'
WHERE status IN ('testing','graduated')
  AND quarantine_events > 0;

-- FAIL_DLL_BREACH (testing/graduated → failed, reason=rule_violation)
UPDATE forward_test_bench SET status='failed', retired_at = now(), retire_reason='rule_violation'
WHERE status IN ('testing','graduated')
  AND dll_breaches > 0;
```

**Race protection (all UPDATEs):** `AND NOT EXISTS (SELECT 1 FROM live_positions lp JOIN live_strategies ls ON lp.live_strategy_id = ls.id WHERE ls.sim_account_id = forward_test_bench.sim_account_id AND ls.role = 'bench' AND lp.closed_at IS NULL)` — defer if a bench position is open (ISC-47). **Schema-reality (issue #259 R1):** the prior phrasing `lp.is_flat = false` named a phantom column. Real open-position check is `closed_at IS NULL`. The `ls.role = 'bench'` narrowing relies on migration v5.2.0c.

---

## 10. Acceptance Criteria (62 ISCs, fresh-agent checklist)

Copy from the source ISA. Each is one binary tool probe.

### Schema (5)
- [ ] ISC-1: `forward_test_bench` table exists with columns matching §7.1 — `psql \d forward_test_bench`
- [ ] ISC-2: CHECK constraint on `status` ∈ {testing,graduated,retired,failed,re_evaluate} — `psql \d+`
- [ ] ISC-3: Partial UNIQUE INDEX on `(winner_id, firm)` WHERE status IN (testing,graduated) — `psql \d+`
- [ ] ISC-4: `sim_accounts.role` column exists with CHECK on enum values — `psql \d sim_accounts`
- [ ] ISC-5: `sim_accounts.role` backfilled (SimCT-*→copy_master, SimRalph-*→bench, test names→test)

### Enrollment & Selection (5)
- [ ] ISC-6: `refresh_bench.ts enroll --firm <firm> --dry-run` enrolls top-N PA-scored AND top-N Eval-scored winners
- [ ] ISC-7: Tool reads winner candidates directly from the `winners` table via `postgres.js` (Phantom-4 close-out, issue #259 R1 — see also FU-2026-05-17-CATO-RERUN-FORWARD-TEST for the original HTTP-path design). `refresh_bench.ts` runs on dora; identical PG connection eliminates the CF Access auth surface. Probe: `grep -n "FROM winners" scripts/refresh_bench.ts && ! grep -n "ralph.rhds.dev" scripts/refresh_bench.ts`.
- [ ] ISC-8: Concurrent cross-firm enrollment of same winner allowed — dry-run output across 2 firms
- [ ] ISC-9: **Anti** — Tool refuses to enroll a winner currently on a `live_strategies` row tied to `prop_farm_accounts.status IN (pa_active, funded)` — refusal test
- [ ] ISC-10: **Anti** — Tool refuses winners with `instruments.active=false` — refusal test

### Graduation & Rotation (6)
- [ ] ISC-11: Forward score formula in §8 implemented as documented — `cat refresh_bench.ts` includes per-trade-expectancy ratio
- [ ] ISC-12: Graduation predicates match §9 exactly — SQL test
- [ ] ISC-13: Retirement predicates match §9 exactly — SQL test
- [ ] ISC-14: `retire_reason` enum populated correctly on each terminal transition — SQL test
- [ ] ISC-15: **Anti** — pipeline refuses to retire/graduate row tied to `prop_farm_accounts.status IN (pa_active, funded)` — refusal test
- [ ] ISC-16: ROTATE replaces worst-on-bench when better candidate exists AND bench is full — dry-run output

### Forward-Test Execution (4)
- [ ] ISC-17: Bench rows map 1:1 to `live_strategies` rows on `sim_accounts.role='bench'` — JOIN test
- [ ] ISC-18: `cleanup-stray-coordinators.sh` and watchdog unchanged — `git diff` clean
- [ ] ISC-19: Post-market audit labels bench fills `is_bench=true` — audit query test
- [ ] ISC-20: **Anti** — DB trigger refuses linking a `role='bench'` sim master to a real account — INSERT test (must RAISE)

### Capacity (3)
- [ ] ISC-21: `forward_test_config` seeded with 6 firms × (5,3,2) split — `SELECT * FROM forward_test_config`
- [ ] ISC-22: ≥30 sim_accounts with `role='bench'` and `is_active=true` (after F8) — `SELECT COUNT(*)`
- [ ] ISC-23: **Anti** — total active bench seats ≤ (total_sim - copy_masters - 4 reserve) — tool check

### Automation (4)
- [ ] ISC-24: `forward-test-bench-refresh.timer` registered, fires at 00:00 UTC daily — `systemctl --user list-timers | grep forward-test`
- [ ] ISC-25: Refresh runs update→retire→enroll→rotate→graduate→learn→digest in order — run log artifact
- [ ] ISC-26: **Anti** — collision check passed before timer enable — verification probe in §7.4
- [ ] ISC-27: Telegram digest fires only when delta > 0 (silent on no-op) — synthetic run with no delta = no Telegram

### Dashboard (2)
- [ ] ISC-28: `/forward-test` page renders per-firm Ready-To-Deploy with required columns — Interceptor screenshot
- [ ] ISC-29: Deploy-SQL widget produces valid 2-row INSERT (prop_farm_accounts + live_strategies upsert) — click test

### FindStrategy Integration (2)
- [ ] ISC-30: `/findstrategy eval apex` and `/findstrategy PA apex` show graduated bench rows in top "✅ Forward-tested" tier — output diff
- [ ] ISC-31: Empty bench produces loud warning "⚠️ NO FORWARD-TESTED STRATEGIES FOR <firm>" — output check

### Learning Loop (2)
- [ ] ISC-32: Every retire/fail/graduate writes one line to `forward_test_learnings.jsonl` — file inspection
- [ ] ISC-33: Mon 12:00 UTC weekly digest cron emits backtest-vs-sim gap summary — Telegram event log

### Anti-Criteria (5 — existing)
- [ ] ISC-34: **Anti** — pipeline never modifies `live_strategies` linked to real PA/funded — invariant test
- [ ] ISC-35: **Anti** — graduation produces recommendation, never auto-deploys to `prop_farm_accounts` — code review
- [ ] ISC-36: **Anti** — enrollment honors `instruments.active=true` — dry-run test
- [ ] ISC-37: **Anti** — refuses to consume >4 bench masters per firm without `--force` — flag check
- [ ] ISC-38: **Anti** — pipeline never restarts `ralph-live` or `ralph-engine` — grep for systemctl calls

### Advisor-Hardening (17 — new)
- [ ] ISC-39: **CRITICAL** — `backtest_expectancy_per_trade` etc. captured at enrollment; NEVER overwritten — SQL invariant test
- [ ] ISC-40: Forward score uses per-trade-expectancy ratio (§8 formula); zero/negative denominator handled by rejecting at enrollment — code review + formula test
- [ ] ISC-41: `survival_factor` formula in §8 implemented as `1 - (quarantine + dll_breach)/sessions` — code review
- [ ] ISC-42: Graduation requires `session_eligibility_hit_rate >= 0.70` — predicate test
- [ ] ISC-43: Trade-count threshold = `GREATEST(20, CEIL(6 × expected_weekly_trades))` — predicate test
- [ ] ISC-44: All retirement predicates include `days_on_bench >= 7 trading days` floor — predicate test
- [ ] ISC-45: **Anti** — enrollment refuses winners whose training window overlaps last 14 days — refusal test
- [ ] ISC-46: **Anti** — enrollment refuses winners with contract roll within 14d unless `--allow-roll-test` — refusal test
- [ ] ISC-47: **Anti** — rotation defers if `live_positions` shows open position on master — synthetic test
- [ ] ISC-48: **Anti** — F8 verifies 24h heartbeat per candidate seat before enrollment accepted — `bench-seed-log.md` populated
- [ ] ISC-49: Every `--bypass-bench` writes to `bench_bypass_log` with operator + reason — flag test
- [ ] ISC-50: Retired winner re-eligible after 90d OR new winner row OR `--re-enroll <winner_id>` — re-enrollment test
- [ ] ISC-51: Cron failure emits separate "🚨 FAILED" Telegram alert (not just success digest) — synthetic failure test
- [ ] ISC-52: All score calculations read `nt_executions` / `live_positions`, never `live_strategies.total_pnl/last_signal_time` — code review
- [ ] ISC-53: ONE bench strategy per sim master (UNIQUE INDEX in schema) — DDL test
- [ ] ISC-54: Upstream demotion sets `status='re_evaluate'`, NOT `retired`; respects minimum 14d window — predicate test
- [ ] ISC-55: Load test artifact at `docs/forward-testing/load-test-2026-XX.md` exists before F8 expands beyond 5 seats per firm

### Phase-Split (new in v1, post-Jonathan-decisions)
- [ ] ISC-56: `forward_test_bench` has `forward_score_pa` and `forward_score_eval` as separate columns — DDL
- [ ] ISC-57: Single bench row can graduate independently for PA and Eval phases (`graduated_pa_at` and `graduated_eval_at`) — schema test
- [ ] ISC-58: `forward_test_config` defaults to `target_pa_slots=3, target_eval_slots=2` per firm — `SELECT * FROM forward_test_config`
- [ ] ISC-59: Enrollment respects per-phase slot quotas (won't enroll a 4th PA candidate if target_pa_slots=3) — quota test
- [ ] ISC-60: Dashboard shows PA Ready and Eval Ready counts separately per firm — Interceptor screenshot
- [ ] ISC-61: Goat firm row exists in `forward_test_config` with `enabled=true` — `SELECT firm FROM forward_test_config WHERE firm='goat'`
- [ ] ISC-62: Cron timer registered at exactly `OnCalendar=*-*-* 00:00:00` UTC (NOT 23:00 UTC; collision documented in §15) — unit-file inspection

### Advisor v2 Hardening (added 2026-05-15 post-PRD Advisor pass)
- [ ] ISC-63: **CRITICAL** — Rotation operations (retire row A + enroll row B) execute in a single SQL transaction with `SELECT ... FOR UPDATE` on affected `sim_accounts` row. Mid-rotation crash leaves DB consistent (either both committed or neither) — txn isolation test
- [ ] ISC-64: **CRITICAL** — `--bypass-bench` flag MUST live on the deploy path (FindStrategy deploy SQL emitter), NOT on `refresh_bench.ts`. Reviewing the refresh tool, `grep -i bypass refresh_bench.ts` returns zero matches; FindStrategy emitter has the flag and writes to `bench_bypass_log`
- [ ] ISC-65: **HIGH** — `sim_accounts.role` flip from `bench` → `copy_master` requires explicit `--promote` flag AND verification of (no open positions on master AND no enabled live_strategies). Refusal test
- [ ] ISC-66: **HIGH** — `refresh_bench.ts` refuses to make any changes when `ralph-live` is in a paused/halt state (read a control file, env, or `SELECT 1 FROM system_health WHERE ralph_live_state = 'running'`). Synthetic halt-state test
- [ ] ISC-67: **MEDIUM** — Migration `v5.2.0_forward_test_bench.sql` includes a `DOWN` section that reverses the migration atomically. Rollback test
- [ ] ISC-68: **MEDIUM** — Retired/failed rows retained for 365 days then archived to `forward_test_bench_archive` table; learning-loop reads both. Retention check
- [ ] ISC-69: **HIGH** — `backtest_expectancy_per_trade_at_enrollment` sourced from `runs.avg_trade_value` via `winners.run_id` JOIN; ISC-69 invariant: at every enrollment, `backtest_expectancy_per_trade` is non-null and matches `runs.avg_trade_value` at enrollment time. JOIN-test
- [x] ISC-70: Resolved — bench cron uses DB-direct (postgres.js against the winners table on dora), not the HTTP API. The `ralph.rhds.dev` route is behind Cloudflare Access self-hosted, and refresh_bench runs on dora anyway. Closed by issue #259 Phantom-4 in R1.
- [ ] ISC-71: **MEDIUM** — Three Telegram digest events (daily refresh delta, cron failure, weekly learnings) use the same chat_id but distinct message-format conventions; spec'd in §7.4 and §7.8
- [ ] ISC-72: **HIGH** — Implementation does NOT run as a single `/fixissue` invocation (token-cap pattern per `feedback_fixissue_token_cap.md`); F1, F2, F3+F4+F5, F6+F7 chunked into separate sessions OR explicit chunking strategy in agent's plan

---

## 11. Implementation Plan

### Phase ordering (critical-path serial; parallelizable branches noted)

```
F1 (schema migration)
   │
   ├──► F8 (provision SimRalph-21..30 + heartbeat + bench-seed-log.md)   ← Jonathan + agent (manual)
   │
   ├──► F2 (refresh_bench.ts — enroll/graduate/retire/rotate/learn)      ← agent
   │      │
   │      ├──► F3 (cron timer + wrapper script + collision verify)        ← agent ─┐
   │      │                                                                          │ parallel
   │      ├──► F4 (dashboard /forward-test route + deploy SQL widget)     ← agent ─┤
   │      │                                                                          │
   │      ├──► F5 (FindStrategy bench-aware ranking + --bypass-bench)      ← agent ─┤
   │      │                                                                          │
   │      ├──► F6 (post-market audit is_bench cohort labeling)             ← agent ─┤
   │      │                                                                          │
   │      └──► F7 (forward_test_learnings.jsonl writer + weekly digest)    ← agent ─┘
   │
   └──► Load test (ralph-live at 50 enabled rows) ──► expand beyond 5/firm if pass
```

### Per-phase checkpoint (each MUST pass before next phase ships)

| Phase | Deliverable | Acceptance check | Approx effort |
|---|---|---|---|
| **F1** | Migration `v5.2.0_forward_test_bench.sql` applied to dora prod DB | ISC-1, 2, 3, 4, 5, 20 pass | 1h |
| **F8** | 30 sim_accounts.role='bench', bench-seed-log.md populated | ISC-22, 48 pass | 4h (NT account creation + 24h heartbeat) |
| **F2** | `scripts/refresh_bench.ts full --dry-run --firm apex` produces sane plan | ISC-6..16, 39..47, 50, 52..54 pass via dry-run | 6-8h |
| **F3** | `forward-test-bench-refresh.timer` enabled, first scheduled run at 00:00 UTC | ISC-24, 25, 26, 27, 51, 62 pass | 1h |
| **F4** | `/forward-test` route deployed to dashboard production | ISC-28, 29, 60 pass | 4h |
| **F5** | FindStrategy skill updated; `/findstrategy eval apex` shows graduated tier first | ISC-30, 31, 49 pass | 2h |
| **F6** | Post-market audit emits is_bench cohort | ISC-19 passes | 2h |
| **F7** | `forward_test_learnings.jsonl` accumulating; weekly digest cron registered | ISC-32, 33 pass | 2h |
| **Load test** | `docs/forward-testing/load-test-2026-XX.md` with CPU/RSS/latency at 50 enabled rows | ISC-55 passes | 2h (real-time observation) |

**Total bottom-up effort:** ~24h. **Critical-path:** F1 → F8 → F2 → F3 (parallelizable: F4, F5, F6, F7 from F2 onward).

### Doctrine enforced at implementation (per Algorithm v6.4.0)

- **E4 tier:** thinking floor ≥6 hard. Implementing agent MUST select 6+ thinking capabilities from the closed enumeration (IterativeDepth, ApertureOscillation, FirstPrinciples, SystemsThinking, RootCauseAnalysis, RedTeam, Evals, BeCreative, Ideate, ContextSearch, ISA, LiveSourceRead, Advisor, ReReadCheck, Council, Science, BitterPillEngineering, WorldThreatModel, FeedbackMemoryConsult).
- **Forge auto-include:** at E4, the implementing agent MUST spawn Forge (GPT-5.4 via codex exec) for the coding work in F2 (the only complex single-file task; F1 is just DDL, F3/F4/F5 are wiring).
- **Cato mandatory at VERIFY:** before declaring any phase complete.
- **Inline verification mandate:** no ISC marked `[x]` without tool-verified evidence in the same response.
- **Gate B+ before BUILD on each cron-touching phase (F3, F7):** ListActiveCrons.ts must run, collisions verified clean.

---

## 12. Verification Plan

| ISC group | Method | Tool |
|---|---|---|
| Schema (1-5, 20, 53) | DDL inspection + invariant attempt | psql `\d+` and trigger INSERT test |
| Enrollment (6-10, 39, 45, 46) | `--dry-run` output + refusal tests | `bun refresh_bench.ts enroll --dry-run` |
| Graduation/Rotation (11-16, 40-44, 47, 50, 54) | SQL state-transition test | psql + synthetic fixture data |
| Execution (17-19, 52) | journalctl + DB join check | `journalctl -u ralph-live` and SELECT |
| Capacity (21-23, 58, 59, 61) | Tool refusal + config select | `bun refresh_bench.ts enroll --firm X` |
| Automation (24-27, 51, 62) | systemctl list-timers + ListActiveCrons + Telegram synthetic | `systemctl --user list-timers \| grep forward-test` |
| Dashboard (28-29, 60) | Interceptor screenshot | `Skill("Interceptor")` against `https://ralph.rhds.dev/forward-test` |
| FindStrategy (30-31, 49) | skill output diff | `/findstrategy eval apex` before/after |
| Learning (32-33) | jq + file inspection | `jq -c '.event' forward_test_learnings.jsonl` |
| Anti (34-38) | invariant-violation attempt | tool refuses each |
| Heartbeat (48) | bench-seed-log.md exists | file read |
| Load test (55) | load-test-2026-XX.md exists | file read + content check |

**Implementing agent's VERIFY checklist (Algorithm v6.4.0 doctrine):**
1. Mandatory live-probe per ISC (no "should work" — actual tool output).
2. Advisor commitment-boundary call: `bun TOOLS/Inference.ts --mode advisor --auto-state "TASK: Forward-test pipeline F1-F8 shipped" "QUESTION: gaps before declaring done?"`.
3. Cato cross-vendor audit at end of VERIFY (E4 mandatory).
4. ReReadCheck: re-read this PRD §6 (Jonathan's 5 decisions); verify each is satisfied.

---

## 13. Risks & Mitigations

| Risk | Severity | Mitigation |
|---|---|---|
| Forward score formula corrupted by Monday winner-refresh re-scoring backtest values | CRITICAL | §8 snapshot rule — `backtest_*_at_enrollment` is immutable from enrollment forward |
| ralph-live throughput degrades at 50 enabled rows | HIGH | Load test (ISC-55) before scaling beyond 5 seats/firm; kill-switch flag in `forward_test_config.enabled` per firm |
| Bench retires a winner currently on a real account | CRITICAL | DB trigger (§7.1) + tool-level pre-check (§7.3 pseudocode); ISC-15/34 invariants |
| Look-ahead leakage (bench winner's training window includes last 14d) | HIGH | ISC-45 anti-criterion enforced at enrollment |
| Contract roll mid-test pollutes graduation silently | HIGH | ISC-46 anti-criterion with `--allow-roll-test` opt-in |
| Dark `SimRalph-N` repurposed without understanding why dark | HIGH | F8 mandates 24h heartbeat per seat + `bench-seed-log.md` documents history |
| Quarantine event nukes multiple bench observations | MEDIUM | UNIQUE INDEX enforces 1 bench strategy per master (ISC-53) |
| Aggregate-column drift in `live_strategies.total_pnl` corrupts forward_score | MEDIUM | ISC-52 — scores read `nt_executions`/`live_positions` only |
| Telegram noise on quiet weeks | MEDIUM | ISC-27 silent-on-no-delta |
| Cron silent failure | MEDIUM | ISC-51 separate failure alert + gotcha #81 pattern in wrapper |
| Sim-fill ≠ live-fill (Rithmic synthetic spread) | MEDIUM | Forward score communicated as "execution-fidelity proxy, not slippage truth"; user-facing copy on dashboard |
| Operator falls into `--bypass-bench` habit | MEDIUM | Weekly digest surfaces bypass count + cross-join with `blown_date` |

---

## 14. Open Issues (require Jonathan or implementing agent decision)

1. **DST behavior of 00:00 UTC cron:** ~~open issue~~ **DECIDED**: ship `OnCalendar=*-*-* 00:00:00` (fixed UTC). Wall-clock is 5pm MST in winter (Jonathan's stated preference) and 6pm MDT in summer (1h drift). Do not auto-adjust. Revisit only if Jonathan asks.

2. **Bench seed: which 5 starting winners per firm?** F2's first run will enroll candidates; the implementing agent should run `--dry-run` first and present the plan to Jonathan before letting it write live. **Recommendation: F2 ships with `enroll_first_run` requiring explicit `--confirm` flag.**

3. **Goat firm scoring path:** Goat is brand-new (added 2026-05-13). Does `https://ralph.rhds.dev/api/categories/firm/goat?phase=pa` actually return ranked candidates yet, or is the dashboard scoring still firm-aware-but-Goat-empty? Implementing agent verifies BEFORE F2 dry-run on Goat.

4. **`live_strategies` rows for graduated-but-not-deployed candidates:** when a bench strategy graduates, its `live_strategies` row stays `is_enabled=true` (still trading sim). When the bench rotates the strategy out (decay, replacement), the `live_strategies` row goes `is_enabled=false`. Confirm this matches Jonathan's intent — alternative is to keep graduated strategies trading sim forever (no rotation pressure on graduated rows). **Recommendation as drafted: graduated rows DO rotate out under the same retire predicates; PRD §9 already reflects this.**

5. **Audit cohort breaking change:** §7.7 changes a post-market query to JOIN sim_accounts.role. Downstream consumers of post-market reports may break. Implementing agent runs `grep -r "is_bench" ~/live/ralph-trades-v3/` first to find any pre-existing usage.

---

## 15. Decisions Log

- **2026-05-14T23:18Z** — N=5 per firm in v1 (Jonathan).
- **2026-05-14T23:18Z** — Mix of PA + Eval scoring (Jonathan); resolved as 3 PA + 2 Eval default per firm, configurable in `forward_test_config`.
- **2026-05-14T23:18Z** — Goat included in v1 alongside Apex/Tradeify/MFFU/Lucid/Bulenox (Jonathan).
- **2026-05-14T23:18Z** — `--bypass-bench` explicit deployment flag with audit log (Jonathan).
- **2026-05-14T23:18Z** — Full implementation, not phased trickle (Jonathan).
- **2026-05-14T23:50Z** — Cron slot **00:00 UTC daily** (not 23:00 UTC); 23:00 UTC collides with `ralph-data-refresh.timer`. 5pm MST wall-clock honored in winter; summer drifts to 6pm MDT. **DORA chose engineering-clean over wall-clock-pinned.**
- **2026-05-14T23:50Z** — Phase scoring uses ONE bench row per (winner, firm) with two phase columns (`forward_score_pa`, `forward_score_eval`); a single sim seat scores both phases independently. Avoids seat doubling.
- **2026-05-14T23:50Z** — Capacity gap (need 30 seats, have 20 SimRalph-N) resolved by F8 provisioning SimRalph-21..30 in NinjaTrader (zero cost, ~3h operational).
- **2026-05-14T23:50Z** — Forward score formula uses per-trade expectancy ratio (NOT aggregate PnL ratio); backtest values snapshot at enrollment and immutable. Critical Advisor finding from v1.0 design pass.
- **2026-05-15T00:35Z** — F1 migration (`v5.2.0_forward_test_bench.sql`) APPLIED to dora prod after dry-run validation. Jonathan-approved at the AskUserQuestion gate per the system-prompt "Ask before: irreversible operation" rule.
- **2026-05-15T00:40Z** — `ISC-4 copy_master count` documented drift: PRD §7.1 expected ~9; actual 10 post-apply due to SimCT-Bulenox-1 (2026-05-13). Benign — accepted.
- **2026-05-15T01:18Z** — Cato cross-vendor audit verdict `concerns` (13 findings, 2 CRITICAL). C1 was a fail-OPEN denylist on the bench-master trigger that Advisor missed — caught the Anthropic-shared blind spot on enumerated-list trigger guards. C2 was a theoretical lock-disruption risk on F1 apply, verified clean (futures market closed at apply time).
- **2026-05-15T01:36Z** — Forge background spawn for F2 scaffold FAILED — OpenAI codex API quota exhausted until 2026-05-16 18:47. Forge correctly refused silent fallback. Jonathan-approved reroute to Engineer (Marcus Webb, Claude-family) completed the scaffold (1496 lines, 14 TODO(F2-impl) markers, all 8 Cato hardening points baked in).
- **2026-05-15T01:44Z** — `v5.2.0a` (Advisor's `sim_accounts.role` UPDATE guard) and `v5.2.0b` (Cato's bench-master trigger fail-closed inversion) BOTH APPLIED to dora after live regression tests. Both schemas paired-triggered now; laundering attempts raise.
- **2026-05-15T01:44Z** — Forge auto-include doctrine flagged for v6.4.x — codex quota probe should be a Gate-B-style preflight when Forge is named at E4. Filed in impl ISA Changelog as criterion_now.

---

## 16. Appendix — Pointers a Fresh Agent Will Need

| Resource | Location |
|---|---|
| Source ISA (full 62 ISCs + Advisor verdict + rejected approaches) | `~/.claude/PAI/MEMORY/WORK/20260514-forward-testing-pipeline-design/ISA.md` |
| Project CLAUDE.md (gotchas, commands, gates) | `~/live/ralph-trades-v3/CLAUDE.md` |
| Full gotcha catalog (87+ entries) | `~/live/ralph-trades-v3/docs/GOTCHAS.md` |
| FindStrategy skill (will be modified in F5) | `~/.claude/skills/FindStrategy/` |
| `refresh_winner_scores.py` (pattern reference for refresh_bench.ts) | `~/live/ralph-trades-v3/scripts/refresh_winner_scores.py` |
| `ralph-live` source | `~/live/ralph-trades-v3/engine/src/live/` |
| Dashboard route pattern | `~/live/ralph-trades-v3/dashboard/src/app/` |
| Existing prop-farming plan | `~/live/ralph-trades-v3/docs/prop-farming/` |
| Cron list tool | `bun ~/.claude/PAI/Tools/ListActiveCrons.ts --format=json` |
| Memory feedback on column drift | `~/.claude/projects/-Users-jdrolls-live-ralph-trades-v3/memory/feedback_verify_columns_against_fills.md` |
| Gotcha #81 (set -e + EXIT_CODE=$? pattern) | `~/live/ralph-trades-v3/docs/GOTCHAS.md` |
| Algorithm v6.4.0 doctrine the implementing agent must follow | `~/.claude/PAI/ALGORITHM/v6.4.0.md` |

---

---

## 17. Pre-Hand-Off Review History

| Date (UTC) | Reviewer | Verdict | Notes |
|---|---|---|---|
| 2026-05-14T23:18Z | Advisor (GPT-5.4 via Inference.ts) | Concerns merged | First-pass design review on the original ISA; surfaced 5 CRITICAL gaps (backtest snapshot, per-trade-expectancy formula, look-ahead leakage, dark-master inheritance, load-test gate); all merged as ISC-39..55 before PRD v1.0 |
| 2026-05-15T00:00Z | Advisor (GPT-5.4 via Inference.ts) | Concerns merged | PRD v1.0 review; surfaced phase-semantics ambiguity, exact column source for backtest expectancy, rotation transaction isolation, `--bypass-bench` call site, F8 NT/CT runbook gap; all merged as ISC-63..72 + §8.5 (phase semantics) + §7.2 scope clarification + §7.3 CLI cleanup + §14 DST decision |
| 2026-05-15T00:00Z | Cato (GPT-5.4 via codex CLI) | Inconclusive | Audit returned early ("PRD is large; reading in chunks") with 79K tokens used in 20s and 7 tool calls; structured verdict not delivered. Advisor pass functions as the external commitment-boundary review for this PRD. |
| 2026-05-15T00:40Z | Advisor (GPT-5.4 via Inference.ts) | Hold→Concerns merged | Post-F1 commitment-boundary on impl session; surfaced 3 real gaps (ISC-4 drift, `sim_accounts.role` UPDATE trigger gap, F8 silent-failure modes). All 3 addressed in-session: drift documented, `v5.2.0a` migration written, F8 runbook hardened with triple-source probe + CONNECTION_ID + EXCEPT-check + dark-seat exit. |
| 2026-05-15T01:18Z | Cato (Agent subagent_type=Cato, GPT-5.4 read-only) | Concerns | 13 findings against F1-shipped + F8 runbook + F3 files + ISA. **Two CRITICAL:** (C1) bench-master trigger was fail-OPEN denylist — RAISES only on hardcoded status list, prod has `blown`/`closed`/etc. outside list; (C2) F1 apply could have stalled `ralph-live` polling during 3 full-table UPDATEs. C1 fixed via `v5.2.0b` (applied 2026-05-15T01:44Z); C2 verified clean via proof-of-life DB query (futures market closed at apply time, zero polling activity to disrupt). Lower-severity findings logged in impl ISA Cato table. |

---

## 18. Implementation Status (as of 2026-05-15T01:50Z)

### Shipped & Applied to dora prod

| Artifact | Path | Status |
|---|---|---|
| F1 migration | `engine/migrations/v5.2.0_forward_test_bench.sql` | **APPLIED** 2026-05-15T00:35Z |
| F1a paired trigger (Advisor) | `engine/migrations/v5.2.0a_sim_role_update_guard.sql` | **APPLIED** 2026-05-15T01:44Z |
| F1b fail-closed inversion (Cato) | `engine/migrations/v5.2.0b_bench_master_trigger_failclosed.sql` | **APPLIED** 2026-05-15T01:44Z |

### Shipped (files written, not yet active)

| Artifact | Path | Status |
|---|---|---|
| F2 scaffold | `scripts/refresh_bench.ts` | 1496 lines, 14 `TODO(F2-impl)` markers, Engineer-authored 2026-05-15T01:36Z. Type-checks except expected `Cannot find module 'postgres'` until `bun add postgres @types/bun` runs. |
| F3 timer | `scripts/systemd/forward-test-bench-refresh.timer` | Written; **NOT enabled on dora** (gated on F2 ship) |
| F3 service | `scripts/systemd/forward-test-bench-refresh.service` | Written; **NOT enabled on dora** |
| F3 wrapper | `scripts/forward-test-bench-refresh-wrapper.sh` | Written; gotcha #81 pattern + STARTING/FAILED Telegram lines + precondition banner |
| F8 runbook | `docs/forward-testing/F8-RUNBOOK.md` | Jonathan steps + agent steps + Cato-hardened triple-source heartbeat probe |
| F8 INSERT template | `scripts/seed_bench_accounts.sql.template` | 10-row placeholder + DO-block EXCEPT-check verify |
| F8 heartbeat log skeleton | `docs/forward-testing/bench-seed-log.md` | Sections seeded for 9 existing dark SimRalph-N + 10 new SimRalph-21..30 |

### Deferred to next session

1. **F2 fill-in** — install `postgres` dep, complete 14 TODO(F2-impl) markers with PRD §9 verbatim SQL, add integration tests against local Postgres fixture loaded with v5.2.0/a/b.
2. **F8 execution** — Jonathan provisions SimRalph-21..30 in NinjaTrader on `nt-windows`, hands back CSV, agent runs INSERT template + 24h heartbeat probe per F8-RUNBOOK.md.
3. **F3 enable** — `systemctl --user enable forward-test-bench-refresh.timer` on dora AFTER F2 ships, type-checks, and dry-runs clean.
4. **F4** — `/forward-test` dashboard route (`dashboard/src/app/forward-test/page.tsx` + deploy SQL widget).
5. **F5** — FindStrategy skill bench-aware ranking + `--bypass-bench` flag on deploy SQL emitter.
6. **F6** — Post-market audit `is_bench=true` cohort labeling.
7. **F7** — `forward_test_learnings.jsonl` writer + weekly digest cron (Mon 12:00 UTC).
8. **Load test** — `ralph-live` benchmarked at 50 enabled rows (signal latency, CPU, RSS, fill-write rate); artifact at `docs/forward-testing/load-test-2026-XX.md`.

### Lower-severity Cato findings filed for future passes

- M1: F2 wrapper-level Telegram silent-failure guard (`TELEGRAM_BOT_TOKEN` unset → loud stderr + exit 2 rather than silent no-op)
- M2: `v5.2.0a` trigger uses `=` not `IS DISTINCT FROM` (NULL-safe future-proofing) + INSERT coverage
- M4: cooldown enforcement on back-to-back enrollment of same sim seat
- L1: port F8 EXCEPT-check pattern into INSERT template directly
- L2: F3 service `EnvironmentFile=-` should drop the `-` (fail-loud on missing .env)
- L4: add `updated_at` to `forward_test_bench` via optional v5.2.0c

### Implementation ISA

`~/.claude/PAI/MEMORY/WORK/20260515-forward-testing-pipeline-impl/ISA.md` — 30 ISCs, 24 passed live, 6 deferred (F8 24h heartbeat + future-session items). `phase: complete`. Cato concerns table + Changelog with 3 conjecture/refutation/learning entries logged.

**End of PRD v1.2. Implementation session 2026-05-15 complete. Hand off to next agent — see `HANDOFF-2026-05-15.md` for the prompt.**
