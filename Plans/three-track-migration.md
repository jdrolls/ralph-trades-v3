# Three-Track Migration to Databento Data — PRD

**Branch:** `feat/ibkr-only-cache-rebuild` (continued)
**Status:** Draft, awaiting validation completion + Jonathan approval
**Started:** 2026-04-25
**Supersedes:** `Plans/ibkr-cache-rebuild.md` (Phase 0–2 work product remains valid)

## TL;DR

Existing learning state is contaminated. Three tracks running in parallel:

1. **Track 1 — Re-evaluate** current 14 live winners on Databento data. *Cheap, fast, this weekend.*
2. **Track 2 — Reset & restart** learning engine on clean data. *Runs 4–8 weeks.* Live trading unchanged.
3. **Track 3 — Compare** results from Track 2 against survivors of Track 1. *4–8 weeks out.* Overlap is the trusted set.

Live executor is untouched throughout. Existing winners keep trading until either Track 1 disqualifies them or Track 3 produces a replacement.

## Why not just "keep the winners"

Re-scoring winners on new data answers: *which contaminated-era survivors hold up?*

It does NOT answer: *what would have won if we'd searched on clean data from the start?*

The discovery engine evaluated millions of parameter combinations against bad data. The "winners" are parameters that scored well on bad data — not necessarily the best parameters for real markets. Re-evaluation can only filter what's already in the candidate set, not surface what the contaminated search rejected.

Therefore: re-evaluation alone is insufficient. We need a fresh discovery on clean data to validate the *search process*, not just the outputs.

## Track 1 — Re-evaluate live winners (this weekend)

**Goal:** Filter the 14 currently-trading live winners into still-winners / marginal / no-longer-winners.

**Approach:**
1. Wait for OHLCV pulls to complete + cross-validate (already 99.78% match on MES).
2. Re-run backtest scoring against `cache_databento/` for each live strategy with its current parameters.
3. Compute deltas: score change, trade count change, P&L profile change.
4. Categorize:
   - **HOLD** — score within 10% of original, trade signature similar
   - **MARGINAL** — score down 10–30%, profit profile shifted but still positive
   - **DISQUALIFIED** — score down >30% OR profit profile flipped negative

**Expected results by strategy type** (informed hypotheses, not predictions):
- **Trend strategies** (sid=49 trend_mtf YM): NT under-reported volatility → real data shows MORE trend opportunities → likely score INCREASE.
- **Breakout strategies** (orb 8x, donchian 3x): NT missed news-spike volume; real breakouts are bigger but slippage is worse. Net: similar or slightly worse.
- **bb_squeeze** (sid=59, 67): volatility-filter-driven. Sensitive to data quality. Could shift either direction.
- **stoch_pop** (sid=64): mean-reversion-ish. NT smoothing made overshoots smaller than reality. Real overshoots will hurt MR P&L.

**Live trading decision matrix:**
- HOLD → keep trading, no change.
- MARGINAL → keep trading but flag for replacement when Track 3 finds an alternative.
- DISQUALIFIED → pause via `is_enabled=false` in `live_strategies`. Document why. Keep position management running for any open trades.

**Deliverable:** `Plans/track1-winner-revaluation.md` with the categorization table.

## Track 2 — Reset learning + parallel discovery (start now, 4–8 weeks)

**Goal:** Run a fresh discovery on clean data so we have a learning baseline that is NOT biased by NT data artifacts.

**Pre-work — what to archive before reset:**
- `engine/data/results/` (20 GB) → Jarvis. Contaminated-era trial outputs. Keep for analysis but don't pollute new search.
- `bandit_weights` table → snapshot to `bandit_weights_archive_20260425`.
- `optimizer_state` → same.
- `regime_history` → same.
- `winners` table → keep in place (it's a candidate pool, not a learning artifact). Mark all rows with `metadata.discovered_on = "nt-contaminated"` so future analysis can filter.

**Reset:**
- `TRUNCATE bandit_weights;` re-seed with uninformed priors.
- `TRUNCATE optimizer_state;`
- Reset Thompson sampling parameters to default exploration ratios.

**Restart discovery:**
- Start `bulk_refresh_winners.py` against `cache_databento/`.
- Coordinator service runs continuously like before, but on clean data.
- 4–8 week ramp time before bandit weights are statistically meaningful again.

**Live executor stays running** on existing live strategies. No changes to `ralph-live.service`.

**Risk register:**
- *New search runs out of compute time on niche instruments.* Mitigation: prioritize active-trading instruments (MES, NQ, MNQ, RTY, M2K, YM, MYM, CL) in the first pass. Other instruments later.
- *New search produces zero net-profitable strategies somehow.* That would be a strong signal that prior winners were data artifacts. Pause and investigate.

## Track 3 — Compare worlds (4–8 weeks out)

**Goal:** Identify robust strategies (winners regardless of data source) vs data-quality-biased strategies.

**Approach:**
1. Take the set of Track 1 HOLD + MARGINAL strategies (clean-data-validated old winners).
2. Take the set of Track 2 newly-discovered top-N winners on Databento.
3. Compute overlap (parameter neighborhoods) and disjoint sets.

**Interpretation:**
- *In both sets* → trustworthy. Promote to live.
- *Old only* → was a contaminated-era artifact even though it survived re-eval (rare but possible if the artifact doesn't show up in current contracts).
- *New only* → strategy types or parameter regions the old search missed because of bias. Investigate WHY they were missed; informs future search design.

**Deliverable:** `Plans/track3-overlap-analysis.md` with overlap metrics, decisions on which strategies to enable / disable / promote.

## Phase ordering and dependencies

```
NOW              +24h            +1 week         +4 weeks       +8 weeks
│                 │               │               │              │
├─ OHLCV pulls done             ── archive results → Jarvis
│                 │
│                 ├─ Track 1 starts (re-eval)
│                 │       │
│                 │       └─ Track 1 deliverable
│                 │
│                 ├─ Reset learning state, archive bandit_weights
│                 │       │
│                 │       └─ Track 2 starts (parallel discovery)
│                 │
│                 │                                                 ├─ Track 3 starts (overlap analysis)
│                 │                                                 │
│                 │                                                 └─ Track 3 deliverable, live decisions
```

Track 1 and Track 2 can run simultaneously — they don't share compute resources. Track 1 uses the BT engine; Track 2 spawns a fresh search.

## Disk archival plan

| Item | Size | Move to | When | Why |
|---|---|---|---|---|
| `engine/data/results/` | 20 GB | Jarvis | BEFORE Track 2 starts | Contaminated trial outputs. Avoid doubling footprint. |
| `cache/` (NT-stitched) | ~5 GB | rename to `cache_nt_archive/` on dora | After OHLCV swap | Quick rollback path if Databento data fails any check. Keep on dora 30 days, then move to Jarvis. |
| `bandit_weights`, `optimizer_state` snapshot | ~10 MB | DB tables `*_archive_20260425` | At reset time | Forensic record. |
| `nt_exports/` (raw NT files + manifest) | ~1.5 GB | Jarvis | After Track 3 (~8 weeks) | No longer needed. |

After all archival: ~25 GB freed on dora. Disk floor stays comfortable.

## Rollback plan

- **OHLCV swap rolls back via** `mv cache_databento/ cache_databento_BACKUP/` and `mv cache_nt_archive/ cache/`.
- **Learning reset rolls back via** restore from `bandit_weights_archive_20260425` etc tables.
- Live executor never changed, so no rollback needed for execution path.
- If at any point we conclude Databento was the wrong call (extremely unlikely given 99.78% MES validation), the rollback is one shell command.

## Open questions for Jonathan to confirm

1. **Track 2 timing:** start the reset + parallel discovery as soon as Track 1 completes? Or wait until we see Track 1 results?
2. **Disqualified-strategy policy:** if Track 1 disqualifies a currently-live strategy, pause it immediately or wait for natural drawdown / Track 3 replacement?
3. **Disk archival to Jarvis:** I don't have access to Jarvis from this session. Want me to draft an rsync command + cron entry, or handle the archival yourself via your Jarvis SSH?

## Status

- OHLCV pull: 16/39 instruments done, ETA tomorrow morning.
- BBO1M: 17/39, ETA tomorrow morning.
- TBBO: 1/8, ETA mid-late tomorrow.
- TRADES: 3/8, ETA tonight.
- MES validation: 99.78% match (gold standard).
- Full-universe validation: in progress (slow).
