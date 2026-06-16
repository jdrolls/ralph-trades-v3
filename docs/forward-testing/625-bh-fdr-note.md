# #625 — Block-level Benjamini–Hochberg FDR gate on the session-grid candidate block

**EPIC #595 / #598 P1. RE-RANK RESEARCH ONLY** — no picker / executor / promotion / auto_bump
path reads `best_session` / `session_verdict_kind` / the new columns. Zero live-trading change.

## What this adds

Per-winner Šidák-by-K already corrects *within* a winner (best-of-K windows). But running the
selection across the whole fleet means a fraction of non-GLOBEX picks are noise that survived —
nothing bounded the **false-discovery rate across the candidate block**. This change adds that
block-level control:

1. **Per-winner OOS p-value (Phase 1, in the scorer).** Every `discovered` verdict now records
   `session_oos_pvalue` — a one-sided p-value for H0: *the selected window's OOS mean ≤ 0*
   (CLT normal approximation; justified by the ≥50 windowed-OOS-trades floor), **already
   Šidák-by-K adjusted** (`p_adj = 1 − (1 − p)^K`) so it composes the best-of-K correction into
   the p-value. The pre-FDR picked window is preserved in `session_selected_window`.

2. **Block BH-FDR finalizer (Phase 2, the new `--bh-fdr` mode).** A separate pass reads the
   whole candidate block at the current grid version (`session_verdict_kind IN
   ('discovered','fdr_rejected')` with a stored p-value + window), applies Benjamini–Hochberg at
   `--fdr-q` (default **0.05**), and **demotes** the discoveries that do not survive the block
   FDR to `best_session = GLOBEX`, `session_verdict_kind = 'fdr_rejected'`. Because the picked
   window is preserved, the pass is **idempotent and reversible** — re-running writes nothing
   when nothing changes, and a future re-score can restore a window.

AC #1 (Šidák-by-K) and AC #3 (windowed-OOS floor ≥ 50) were **already present** in the scorer
(`sidak_confidence` applied at the CI gate; `DEFAULT_MIN_WINDOWED_OOS_TRADES = 50`) — confirmed,
not re-implemented.

`SESSION_GRID_VERSION` is bumped **2 → 3** so the nightly scorer re-drains the fleet to populate
`session_oos_pvalue`. **Run `--bh-fdr` only after that re-score completes** — BH needs the
COMPLETE candidate family, so the finalizer is a manual pass, never an incremental nightly step,
and is NOT cron-wired.

## Composition (why both Šidák AND BH)

- **Šidák-by-K** (per winner): corrects for picking the best of K windows for *that one winner*.
- **BH-FDR** (across the block): bounds the fraction of *spurious discoveries across all winners*.

They compose without double-counting: the p-value BH operates on is already the K-corrected one,
so BH only adds the across-winner family correction.

## Verifying the AC before/after (run after a full v3 re-score)

```bash
# DRY-RUN: shows the candidate block + the non-GLOBEX count BEFORE vs AFTER FDR (no DB write).
engine/.venv/bin/python scripts/session_grid_score.py --bh-fdr --dry-run

# Expected: "non-GLOBEX before: <N>  ->  after: <M>" with M <= N — spurious non-GLOBEX picks
# corrected back to GLOBEX. Then drop --dry-run to persist.
engine/.venv/bin/python scripts/session_grid_score.py --bh-fdr
```

## Migration

`scripts/migrate_2026-06-15_winners_session_fdr.sql` — additive `session_oos_pvalue`
(DOUBLE PRECISION) + `session_selected_window` (VARCHAR), and widens the
`winners_session_verdict_kind_chk` CHECK to admit `fdr_rejected`. Additive + idempotent +
structural self-verify. Operator-applied on dora (foundation migration; do not apply
autonomously). The schema-snapshot fixture is refreshed dora-side after apply (same pending
refresh as the #603/#612 session columns).
