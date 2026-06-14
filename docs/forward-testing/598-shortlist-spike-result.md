# #598 sub-task 1 — shortlist spike: first result

**Question (adversarial-review #9):** can a cheap entry-hour-bucket heuristic NOMINATE
the same best session window as the full session-grid scoring ≥ 90% of the time? If
yes, P1 uses the cheap shortlist (huge cost saver); if no, P1 must run the full grid.

## First run (2026-06-14, dora prod, read-only)
```
engine/.venv/bin/python scripts/session_shortlist_spike.py --limit 6 --min-trades 5 --json
```

| winner | instrument | n_trades (in-sample) | cheap_best | full_best | agree |
|---|---|---|---|---|---|
| 0c51… | CL | 1100 | RTH | RTH | ✓ |
| cc07… | NG | 2700 | LONDON | LONDON | ✓ |
| a6b3… | GC | 3949 | RTH | RTH | ✓ |
| 041b… | HG | 3333 | LONDON | LONDON | ✓ |
| 4a6c… | NQ | 3698 | LONDON | LONDON | ✓ |
| 3225… | NQ | 2482 | LONDON | **RTH** | ✗ |

**recovery_rate = 0.833 (5/6)** → below 0.90 → **verdict: RUN_FULL_GRID.**

## Reading
- On this sample the cheap hour-bucket heuristic does **not** clear the 90% bar, so
  the P1 design should **run the full session-grid backtest** (or refine the
  shortlist) rather than trust the cheap nomination. The one miss is exactly the
  coarse-hour-vs-exact-`can_enter` divergence the spike was built to catch (an NQ
  winner where the half-hour/cutoff edges flipped LONDON→RTH).
- Early directional signal: **LONDON dominates** (4 of 6 nominations), with RTH for
  2 — consistent with the epic's "liquid EU/US morning dominates" probe finding.

## Caveats / next
- **N = 6 is a small sample** (the spike spec suggested ~20). This validates the
  mechanism end-to-end and gives a directional answer; firm the number up with a
  larger run before locking the P1 shortlist-vs-full-grid decision:
  ```
  engine/.venv/bin/python scripts/session_shortlist_spike.py --limit 20 --min-trades 10 --json
  ```
- OOS-leak guard fired clean on all 6 (no `OOS-LEAK` skips) — selection used only
  `EntryTime ≤ discovery_data_end`.
- This is **re-rank research only** — no winner was scored/ranked/deployed.
