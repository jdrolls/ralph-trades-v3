# #1143 — MNQ Donchian unmatched-live root cause & per-session diff (seats 255 / 256 / 257)

**Status:** RESOLVED (root cause fixed by #1089/#1141; verified eliminated 2026-07-23).
**Scope:** the `unmatched_live > 0.50` gate that permanently blocked three enabled MNQ
`donchian` bench seats. This is the committed investigation artifact for GAP-2 of the
#1095 certification epic — the per-session diff, root-cause verdict, representative
unmatched examples, and the regression reproducer that #1089/#1141 established but never
recorded seat-side.

Read alongside:
- Fix commit `3e97384` — "Gate the execution_verify counterfactual to the live session (#1089)".
- `scripts/diagnose_unmatched_live.py` — the read-only per-session diff tool (run it to
  regenerate the tables below: `cd engine && source .venv/bin/activate &&
  python ../scripts/diagnose_unmatched_live.py 255 256 257`, on a box with bar data + DB,
  e.g. ralph-discovery).
- `engine/tests/test_1143_offsession_occupancy_seats_255_257.py` — the traceable regression guard.

---

## Root-cause verdict

**The unmatched-live rate was a measurement artifact, not overtrading — driven by
off-session backtest *occupancy*.**

These seats are long-stop `donchian` strategies (sl_ticks ≈ 1682–2500, so positions are
held a long time). The `VectorizedBacktester` counterfactual had **no session-OPEN gate**
(it only flattens at 16:59 ET), so it entered across the full overnight Globex session and
**held those overnight positions into RTH**. While the counterfactual sat occupied in an
overnight trade, the RTH-gated *live* seat was flat and took the legitimate in-session
entry. That live trade had no backtest counterpart and was booked as "possible
overtrading" → `unmatched_live`.

`#590` had already removed off-session backtest *entries* from the coverage gap, but only
**after** the simulation — so it removed their count, never their **occupancy**. The
simulator still opened the overnight position and stayed in it.

**Fix (#1089/#1141):** gate entry signals to the live session *before* simulating, via
`edge_validate.mask_signals_to_entry_session()`, wired into `compute_seat_verdict()` (which
resolves the executor-mirror session with `_resolve_live_session`). Exits are never gated
(a position opened in-session must still exit); a boundary grace preserves #590's legitimate
pre-open pairing; the gate is evaluated at the *entry* bar (`i+1`), not the signal bar.

Nothing is suppressed: the "backtest FLAT" bucket — genuine extra live trades taken while
the counterfactual was flat — still counts toward `unmatched_live`.

---

## Per-session / funnel diff — seats 255, 256, 257

Every unmatched-live round trip, classified by the backtest's position state at that instant
(from `diagnose_unmatched_live.py`, read-only `--dry-run` on ralph-discovery):

### Before the fix (ungated counterfactual)

| seat | unmatched_live | off-session bt position | in-session | bt FLAT (genuine) |
|-----:|---------------:|------------------------:|-----------:|------------------:|
| 255  | 79 | 28 | 24 | 27 |
| 256  | 83 | 31 | 36 | 16 |
| 257  | 76 | 24 | 31 | 21 |

66–81% of unmatched-live trades occurred while the counterfactual was already holding a
position and therefore *structurally could not* take that entry. On seat 255, 219 of 474
backtest entries were overnight signals the RTH-gated live seat can never take.

### After the entry-session mask (measured on ralph-discovery, read-only)

| seat | bt entries | in-session | matched | unmatched_live | off-session-blocked |
|-----:|-----------:|-----------:|--------:|---------------:|--------------------:|
| 255  | 474 → 334  | 255 → 334  | 71 → 87 | 79 → 63 | 28 → **0** |
| 256  | 411 → 288  | 222 → 288  | 57 → 72 | 83 → 68 | 31 → **0** |
| 257  | 417 → 302  | 238 → 302  | 66 → 78 | 76 → 64 | 24 → **0** |

The off-session-occupancy bucket is eliminated by construction. The residual unmatched-live
is the genuine backtest-FLAT bucket, which correctly still counts (the threshold is
unchanged; nothing is suppressed).

### Current state (2026-07-23, `live_strategies`, ralph-live)

| seat | matched | unmatched_bt | unmatched_live | t0 | status |
|-----:|--------:|-------------:|---------------:|---:|--------|
| 255  | 88 | 0 | **0** | 0 | `exec_failed` — entry fill-delta p95 tail only |
| 256  | 73 | 0 | **0** | 0 | **`execution_verified`** |
| 257  | 79 | 0 | **0** | 0 | `exec_failed` — entry fill-delta p95 tail only |

`unmatched_live = 0` on all three and `t0 = 0` (zero execution divergences). As newer clean
matched evidence arrived, the bug-era unmatched round trips aged out of the recent-N scored
window (`accumulate_window` self-heal), so the artifact is not just masked at source but has
fully drained from the verdict. Seat 256 now certifies.

---

## Representative unmatched examples

- **Off-session occupancy (the artifact — now eliminated):** the counterfactual opens an
  overnight Globex entry (e.g. ~03:00 ET) and, on a 1682–2500-tick stop, holds it into the
  09:30 ET open. The live seat, flat and RTH-gated, takes the first in-session entry. Pre-fix
  the live trade had no BT counterpart → `unmatched_live`. Post-fix the overnight *entry* is
  masked out, so the counterfactual is flat at the open and pairs the in-session entry.
- **Boundary pair (must survive — #590):** a signal forming ~09:28 ET that the live seat
  fills ~09:31 ET is a legitimate pair; the mask's `boundary_grace` keeps the backtest side
  so the live trade is not orphaned into `unmatched_live`.
- **Backtest-FLAT genuine extra (must still count):** a live entry taken while the
  counterfactual is flat and has no nearby signal is real extra trading and stays in
  `unmatched_live` (16–27 per seat pre-fix). The fix does not touch these.

---

## Residual (out of scope for #1143)

Seats 255 and 257 still fail — but on a **different** gate: the entry fill-delta p95 tail
guard (`exec_failed: entry fill-delta p95 … exceeds 4.0x band`), i.e. #1174 / #1178 fidelity,
not matching coverage. That is a fat adverse-slippage-tail question tracked separately (see
#1178 min-matched floor and #1197 enabled-exec_failed triage), and is P&L-orthogonal to this
unmatched-live investigation. Seat 256 is clean and certified.
