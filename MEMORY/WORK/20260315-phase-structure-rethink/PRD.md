---
task: V5.1 dual-mode engine with eval/PA split and dashboard worker control
slug: 20260315-phase-structure-rethink
effort: advanced
phase: verify
progress: 42/42
mode: algorithm
started: 2026-03-15T00:00:00
updated: 2026-03-15T02:00:00
---

## Context

The V5.0 engine optimized a single combined objective across eval and PA phases, but a critical insight emerged: in real Apex trading, you can use completely different strategies for eval vs PA. This decouples the optimization into two independent problems with different optimal strategy archetypes.

Combined with a safety net sign bug (floor set $3,100 ABOVE starting balance) and a switch from 100K to 50K accounts, this is a clean-slate V5.1 release.

**What was requested:**
- Fix safety net sign bug (`+` → `-` in apex.py:2016)
- Switch from 100K to 50K account evaluation
- Restructure from 3 phases to 2 independent optimization modes (eval + PA)
- Separate Thompson Sampling and Bayesian optimization per mode
- Dashboard worker allocation control (move workers between eval/PA/refinement dynamically)
- Version bump to V5.1
- Dashboard updates to reflect all changes

**What was NOT requested:**
- New strategy types or instruments
- Changes to the backtest engine itself
- Changes to the live executor or Tradovate integration
- New database tables (extend existing ones with mode column)

### Risks
- Dual-mode doubles the learning surface — may need more total runs to converge per mode
- Worker split reduces per-mode throughput vs current single-mode
- Refinement engine needs mode-awareness (refine eval winners vs PA winners separately)
- mode.json expansion needs backward compatibility with coordinator's existing polling

### Plan

**Architecture: Single coordinator, three worker types, mode.json control**

The coordinator already manages discovery + refinement workers via mode.json. V5.1 extends this to three worker types:
- **Eval discovery workers** — optimize for eval pass rate + speed
- **PA discovery workers** — optimize for PA dollar extraction EV
- **Refinement workers** — refine winners of either type (mode-tagged)

Each discovery worker type has its own TS bandits and Bayesian optimizer state, keyed by a `mode` column added to `bandit_weights` and `optimizer_state`.

**mode.json V5.1 format:**
```json
{
  "eval_workers": 6,
  "pa_workers": 10,
  "refinement_workers": 0,
  "auto_robustness": true,
  "last_update": "2026-03-15T00:00:00Z",
  "requested_by": "dashboard"
}
```

The coordinator reads this every 10 seconds and adjusts worker counts. Dashboard provides a UI to set these values.

**Refinement in dual-mode:**
Refinement already works by taking a winner, generating a parameter grid around it, and testing variations. In V5.1, each winner has a `winner_mode` ('eval' or 'pa'). Refinement workers check the winner's mode and use the appropriate scoring function (eval score or PA extraction EV). No separate refinement engines needed — the scoring function is the only difference.

**Worker allocation dashboard control:**
Extend the existing `RefinementControl.tsx` component into a `WorkerControl.tsx` component with:
- Three sliders (eval / PA / refinement) that sum to 16
- Linked adjustment (increasing one decreases others proportionally)
- Presets: "All Eval", "All PA", "Balanced (6/10/0)", "Refinement (4/4/8)"
- Live display of current worker counts from engine status

**Burn-in exploration (30 runs per strategy-instrument pair per mode):**
Each mode maintains its own exploration floor. Before Thompson Sampling can deprioritize any strategy-instrument pair, it must have at least 30 runs in that mode. For the first 10 runs, parameters are random (seeding the Bayesian model). From run 11-30, the Bayesian optimizer starts guiding parameter selection while still in the exploration phase. This gives TS a solid baseline — 30 data points per arm — before it starts making allocation decisions.

`ralph_min_trials_per_pair` updated from 25 → 30. Per-mode exploration floors tracked independently (eval burn-in and PA burn-in are separate counters via the mode column on runs).

Burn-in math (15 strategies × 32 instruments = 480 pairs per mode):
- Per mode: 480 × 30 = 14,400 runs
- Eval at ~258 runs/hr (6 workers): ~56 hours burn-in
- PA at ~431 runs/hr (10 workers): ~33 hours burn-in
- Total calendar time before TS takes over: ~2.5 days per mode

**Scoring functions:**

Eval mode:
- Score = pass_rate_90d × 80 + speed_bonus (0-20)
- speed_bonus = max(0, 20 × (1 - avg_days / 30))
- Winner threshold: pass_rate_90d >= 0.70, sharpe >= 1.0
- Only runs eval simulation (skip PA sim = faster per run)

PA mode:
- Score = survival_rate × avg_total_extracted (dollar extraction EV)
- Winner threshold: extraction_ev >= $500, survival_rate >= 0.05, avg_payout_cycles >= 0.5
- Only runs PA simulation (skip eval sim)
- PA thresholds deliberately low to start — tighten after seeing real distribution

**Dashboard changes:**
- Navigation: V5.0 → V5.1
- Layout metadata: Update version
- Leaderboard: Two tabs "Eval Winners" / "PA Winners" instead of phase tabs
- Phase indicators: 2 modes (Eval / PA) instead of 3 phases
- Worker control: New component replacing/extending RefinementControl
- Learning page: Split bandit heatmap by mode
- Overview: Show mode-specific stats (eval pass rate, PA extraction EV)
- About page: Update scoring system description

## Criteria

### Engine Core (Bug Fixes + Account)
- [x] ISC-1: Safety net formula uses subtraction (account_size - trailing_drawdown + buffer)
- [x] ISC-2: Default account size is 50000 in config.py
- [x] ISC-3: 50K account config used for all V5.1 scoring

### Engine Mode Infrastructure
- [x] ISC-4: Config has ralph_eval_workers setting (default 6)
- [x] ISC-5: Config has ralph_pa_workers setting (default 10)
- [x] ISC-6: mode.json format includes eval_workers and pa_workers fields
- [x] ISC-7: Coordinator reads eval_workers/pa_workers from mode.json
- [x] ISC-8: Coordinator spawns eval discovery workers
- [x] ISC-9: Coordinator spawns PA discovery workers
- [x] ISC-10: Coordinator dynamically adjusts worker counts on mode.json change
- [x] ISC-11: Worker type (eval/pa) passed to RalphEngine on init

### Engine Scoring + Learning
- [x] ISC-12: Eval scoring function returns pass_rate × speed score (0-100)
- [x] ISC-13: PA scoring function returns dollar extraction EV
- [x] ISC-14: Eval workers only run eval simulation (skip PA)
- [x] ISC-15: PA workers only run PA simulation (skip eval)
- [x] ISC-16: TS bandits loaded/saved with mode column filter
- [x] ISC-17: Bayesian optimizer state loaded/saved with mode column filter
- [x] ISC-18: Eval winner criteria: pass_rate >= 0.70, sharpe >= 1.0
- [x] ISC-19: PA winner criteria: extraction_ev >= $500, survival >= 0.05, payouts >= 0.5
- [x] ISC-20: Winners saved with winner_mode column ('eval' or 'pa')

### Burn-in Exploration
- [x] ISC-39: ralph_min_trials_per_pair updated from 25 to 30
- [x] ISC-40: Exploration floor counts are per-mode (eval and PA tracked independently)
- [x] ISC-41: First 10 runs per pair use random parameters (seed Bayesian model)
- [x] ISC-42: Runs 11-30 per pair use Bayesian-guided parameters (informed exploration)

### Engine Refinement
- [x] ISC-21: Refinement workers read winner_mode from winner record
- [x] ISC-22: Refinement uses mode-appropriate scoring function
- [x] ISC-23: Refinement results stored with mode tag

### Database Migration
- [x] ISC-24: bandit_weights has mode column with unique index including mode
- [x] ISC-25: optimizer_state has mode column with unique index including mode
- [x] ISC-26: runs has optimization_mode column
- [x] ISC-27: winners has winner_mode column
- [x] ISC-28: bandit_weights and optimizer_state truncated (fresh start)

### API
- [x] ISC-29: GET /api/engine/mode returns eval_workers, pa_workers, refinement_workers
- [x] ISC-30: POST /api/engine/mode accepts eval_workers, pa_workers, refinement_workers
- [x] ISC-31: Winner endpoints support ?mode=eval|pa filter
- [x] ISC-32: Leaderboard endpoint returns winner_mode field

### Dashboard
- [x] ISC-33: Navigation shows "V5.1" (not V5.0)
- [x] ISC-34: Layout metadata title updated to V5.1
- [x] ISC-35: WorkerControl component with eval/PA/refinement sliders summing to 16
- [x] ISC-36: Leaderboard has Eval Winners and PA Winners tabs
- [x] ISC-37: Phase indicators show 2 modes (Eval/PA) instead of 3 phases
- [x] ISC-38: About page describes V5.1 dual-mode scoring system

### Anti-criteria
- [ ] ISC-A-1: Anti: No changes to backtest engine or strategy implementations
- [ ] ISC-A-2: Anti: No changes to live executor or Tradovate integration
- [ ] ISC-A-3: Anti: .env file never included in rsync deploy

## Decisions

- 2026-03-15 00:30: 2 modes (eval + PA), not 3. PA payouts are identical repeated mechanics — no benefit to splitting first payout from subsequent payouts.
- 2026-03-15 00:30: Single coordinator with three worker types (eval/PA/refinement) rather than separate processes. Simpler, uses existing mode.json pattern.
- 2026-03-15 00:45: PA winner threshold deliberately low ($500 EV, 5% survival) — no valid PA data exists yet. Tighten after seeing real distribution.
- 2026-03-15 01:00: Extend existing RefinementControl into WorkerControl rather than replacing it — preserves refinement functionality, adds eval/PA allocation.
- 2026-03-15 01:00: Eval workers skip PA sim, PA workers skip eval sim — ~40% faster per run since each only runs one simulation instead of both.
- 2026-03-15 02:30: Burn-in at 30 per strategy-instrument pair per mode. First 10 random (seed Bayesian), runs 11-30 Bayesian-guided (informed exploration before TS takes over). Bumped from 25 to give TS slightly better priors without excessive delay (~2.5 days burn-in).

## Verification

(populated during verify phase)
