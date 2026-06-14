# #598 sub-task 1 — shortlist spike: first result

**Question (adversarial-review #9):** can a cheap entry-hour-bucket heuristic NOMINATE
the same best session window as the full session-grid scoring ≥ 90% of the time? If
yes, P1 uses the cheap shortlist (huge cost saver); if no, P1 must run the full grid.

## Run (2026-06-14, dora prod, read-only)
```
engine/.venv/bin/python scripts/session_shortlist_spike.py --limit 8 --min-trades 5 --json
```

| winner | instrument | n_trades (in-sample) | cheap_best | full_best | agree |
|---|---|---|---|---|---|
| 0c51… | CL | 1100 | RTH | RTH | ✓ |
| cc07… | NG | 2700 | LONDON | LONDON | ✓ |
| a6b3… | GC | 3949 | RTH | RTH | ✓ |
| 041b… | HG | 3333 | LONDON | LONDON | ✓ |
| 4a6c… | NQ | 3698 | LONDON | **ASIA** | ✗ |
| 3225… | NQ | 2482 | LONDON | **RTH** | ✗ |
| 1a12… | NQ | 2597 | RTH | RTH | ✓ |
| 4f6b… | HG | 2062 | OVERLAP | **LONDON** | ✗ |

**recovery_rate = 0.625 (5/8)** → below 0.90 → **verdict: RUN_FULL_GRID.**

## Reading
- The cheap hour-bucket heuristic does **not** clear the 90% bar, so the P1 design
  should **run the full session-grid backtest** (or refine the shortlist) rather than
  trust the cheap nomination. The three misses are exactly the coarse-hour-vs-exact-
  window divergences the spike was built to catch (half-hour edges + the overnight
  wrap flip the best window: LONDON↔ASIA, LONDON↔RTH, OVERLAP↔LONDON).
- **ASIA surfaced as a full-grid best** for one NQ winner. This only appeared after
  the cross-vendor (Forge MED-1) fix: the first cut filtered the full nominator with
  `SessionConfig.can_enter`, which adds a Mon-Fri trading-day filter + a 5-min close
  cutoff and so **wrongly suppressed ASIA** (the futures week opens Sunday evening ET).
  Both nominators now use the pure ET window (`et_in_window`), differing ONLY in time
  granularity — which is what the spike is meant to isolate. (That fix moved the
  measured recovery 0.83→0.625, i.e. the earlier number was optimistic.)
- Directional signal: liquid EU/US-morning windows (LONDON/OVERLAP/RTH) plus an ASIA
  appearance — consistent with the epic probe.

## Caveats / next
- **N = 8 is a small sample** (the spec suggested ~20). This validates the mechanism
  end-to-end and gives a directional answer (clearly below 0.90); firm the number up
  with a larger run before locking the P1 shortlist-vs-full-grid decision:
  ```
  engine/.venv/bin/python scripts/session_shortlist_spike.py --limit 20 --min-trades 10 --json
  ```
  (`verdict` now requires `winners_compared ≥ max(3, ceil(0.5·sampled))`, so a mostly-
  skipped sample reports `INSUFFICIENT_SAMPLE` instead of a confident-but-thin verdict.)
- OOS-leak guard fired clean on all 8 (no `OOS-LEAK` skips) — selection used only
  `EntryTime ≤ discovery_data_end`.
- This is **re-rank research only** — no winner was scored/ranked/deployed.
