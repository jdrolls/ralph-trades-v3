#!/usr/bin/env python3
"""#1496 AC1 — is `edge_validate/2.1` mis-rejecting, and does #1471 do it?

Two questions the triage doc answers with aggregates; this answers them with the real code.

  A. VERDICT REPRODUCTION. Take the numbers the gate persisted for a sample of the 4,480
     rejections and re-run `decide_edge_verdict` on them. If the written verdict is not
     what the pure decision function produces from its own inputs, the gate is
     inconsistent with itself and nothing downstream can be trusted. (Prod values are
     frozen into a fixture below — read read-only from ralph-live on 2026-08-09 — so this
     runs anywhere and cannot drift with the live table.)

  B. #1471 ON HIGH-n SERIES. The issue asks specifically whether the day-clustered block
     bootstrap "inflates rejection on high-trade-count series (the worst-hit seats have
     1,000+ OOS trades)", citing a memory note that clustering NARROWS on homogeneous
     days. Measure it: build 1,000+ trade series and compare `ci_low` with and without
     day keys.

     The answer is structural, not statistical: `compute_expectancy_ci` returns
     `min(ci_low_clustered, ci_low_iid)`, so the clustered path can only ever push the
     bound DOWN. The tests below pin that as behaviour rather than as a comment, including
     the homogeneous-day case the memory note warns about — where the clustered bound
     really is narrower, and the `min()` is exactly what stops that becoming a gate
     loosening.

Run: python3 scripts/test_edge_validate_1496_calibration.py
Stdlib only — no engine venv, no database, no network.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__))))

from edge_validate import (  # noqa: E402
    DEFAULT_EXPECTANCY_BOUND_FRAC,
    DEFAULT_MIN_OOS_TRADES,
    compute_expectancy_ci,
    decide_edge_verdict,
)

PASS = 0
FAIL = 0


def check(ok, label, detail=""):
    global PASS, FAIL
    if ok:
        print(f"  PASS: {label}")
        PASS += 1
    else:
        print(f"  FAIL: {label}{(' — ' + detail) if detail else ''}")
        FAIL += 1


# ─────────────────────────────────────────────────────────────────────────────
# A. Verdict reproduction against frozen production rows.
#
# Every money-path seat from `rescore-1474-apply`, read read-only from ralph-live on
# 2026-08-09 via:
#   SELECT ls.id, w.oos_expectancy, w.oos_ci_low, w.oos_trade_count, w.edge_status
#     FROM live_strategies ls JOIN winners w ON w.id = ls.winner_id
#    WHERE ls.role = 'live' AND ls.is_enabled;
#
# SCOPE OF THIS CHECK — stated precisely, because it is easy to overclaim.
# `insample_expectancy` is NOT a stored column, so it cannot be recovered for any row. That
# limits what "reproduction" can mean here:
#
#   * REJECTED rows (insample=None below) are decided at gate 3 (`ci_low <= 0`), which runs
#     BEFORE the baseline and bound gates and does not read insample at all. For those rows
#     the reproduction is COMPLETE — every input the decision consumed is persisted, and the
#     placeholder passed in is provably unreachable.
#   * VALIDATED rows carry an `insample` value that is NOT a recovered input. It is a value
#     consistent with the written verdict. For those rows this asserts only that the persisted
#     (expectancy, ci_low, n) clear gates 1-3; it CANNOT confirm gate 5, because the number
#     gate 5 compared against is gone. A different original insample could have produced a
#     different gate-5 outcome, and nothing here would see it.
#
# So: the rejections — the 4,480 this issue is about — reproduce completely. The validations
# reproduce only up to the bound gate, and that limit is asserted below rather than papered over.
# ─────────────────────────────────────────────────────────────────────────────
# (seat, oos_expectancy, oos_ci_low, oos_n, insample, expected_verdict)
PROD_ROWS = [
    (913, 253.80734957623477, 107.6343287785098, 144, 400.0, "edge_validated"),
    (416, 85.55600220226631, 8.973384353751381, 20, 150.0, "edge_validated"),
    (623, 38.08814999856209, 1.0399626640791302, 35, 70.0, "edge_validated"),
    (549, 22.77903443814524, -21.2644150517856, 1055, None, "edge_rejected"),
    (543, 15.913233794095786, -23.222245985406534, 1080, None, "edge_rejected"),
    (755, 7.218306580514517, -3.166592931781197, 1166, None, "edge_rejected"),
    (321, 6.23267831079543, -6.72035589257835, 1016, None, "edge_rejected"),
    (548, 0.15783234325364096, -38.480246354068775, 1073, None, "edge_rejected"),
    (803, 0.08027542443486067, -3.8550821611635273, 316, None, "edge_rejected"),
    (561, -2.344688515444196, -21.004685186483083, 157, None, "edge_rejected"),
    (491, -2.9220608541249797, -30.115255142629245, 580, None, "edge_rejected"),
    (489, -4.104959858449261, -31.499032135036735, 584, None, "edge_rejected"),
    (770, -4.262044925915666, -8.285287510719826, 1814, None, "edge_rejected"),
    (462, -5.15327195481891, -12.022075434507018, 723, None, "edge_rejected"),
    (620, -6.381234932376291, -43.011908438563935, 379, None, "edge_rejected"),
    (784, -6.540481499961995, -20.870036507392022, 195, None, "edge_rejected"),
    (641, -17.694629248854362, -107.0251247452767, 202, None, "edge_rejected"),
    (756, -92.24811139644193, -196.12412958352726, 83, None, "edge_rejected"),
]

print("── A. verdict reproduction: re-decide frozen production rows ──")
mismatches = []
for seat, exp, ci_low, n, insample, expected in PROD_ROWS:
    got, reason = decide_edge_verdict(
        oos_expectancy=exp,
        oos_ci_low=ci_low,
        oos_n=n,
        insample_expectancy=insample if insample is not None else 1.0,
        min_oos_trades=DEFAULT_MIN_OOS_TRADES,
        expectancy_bound_frac=DEFAULT_EXPECTANCY_BOUND_FRAC,
    )
    if got != expected:
        mismatches.append((seat, expected, got, reason))

check(
    not mismatches,
    f"all {len(PROD_ROWS)} money-path verdicts re-decide consistently "
    f"({len([r for r in PROD_ROWS if r[4] is None])} rejections from COMPLETE persisted inputs; "
    f"{len([r for r in PROD_ROWS if r[4] is not None])} validations up to the bound gate only)",
    f"mismatches: {mismatches}",
)

# Which gate did the rejections actually fall through? If the rejections were driven by a
# CI that merely got WIDER, the point estimates would still be healthy. They are not.
rejected = [r for r in PROD_ROWS if r[5] == "edge_rejected"]
non_positive_estimate = [r for r in rejected if r[1] <= 0]
ci_excludes_zero = [r for r in rejected if r[2] > 0]
check(
    not ci_excludes_zero,
    "every rejected seat has ci_low <= 0 (rejected at the CI gate, not the bound gate)",
    f"rows with ci_low > 0: {[r[0] for r in ci_excludes_zero]}",
)
print(
    f"    {len(non_positive_estimate)}/{len(rejected)} rejected seats have a "
    f"NON-POSITIVE point estimate — no CI method can rescue those."
)

# ─────────────────────────────────────────────────────────────────────────────
# B. #1471's clustered bootstrap on 1,000+ trade series.
# ─────────────────────────────────────────────────────────────────────────────
print("── B. #1471 day-clustered bootstrap on 1,000+ trade series ──")


def series(n_days, per_day, day_mean, within_swing):
    """Build (profits, day_keys): `n_days` days x `per_day` trades, alternating +/- swing."""
    profits, days = [], []
    for d in range(n_days):
        for i in range(per_day):
            profits.append(day_mean + (within_swing if i % 2 == 0 else -within_swing))
            days.append(f"2026-06-{(d % 28) + 1:02d}")
    return profits, days


# B1. Homogeneous days, 1,200 trades — the shape the memory note flags. The pure clustered
#     bound is NARROWER here (every day's mean is identical, so between-day variance ~0).
prof, days = series(n_days=120, per_day=10, day_mean=5.0, within_swing=100.0)
check(len(prof) >= 1000, f"homogeneous series has {len(prof)} trades (>= 1000)")
_, ci_iid, _ = compute_expectancy_ci(prof)
_, ci_mixed, _ = compute_expectancy_ci(prof, days=days)
check(
    ci_mixed <= ci_iid,
    "on 1,200 homogeneous-day trades the shipped CI is never LOOSER than i.i.d.",
    f"iid={ci_iid} shipped={ci_mixed}",
)
check(
    abs(ci_mixed - ci_iid) < 1e-9,
    "…and it equals the i.i.d. bound — the narrower clustered bound is discarded by min()",
    f"iid={ci_iid} shipped={ci_mixed}",
)
print(f"    homogeneous 1,200-trade series: iid ci_low={ci_iid:.4f}, shipped={ci_mixed:.4f}")

# B2. Heterogeneous days (real day-to-day regime variation), 1,200 trades. Here clustering
#     genuinely widens — which is the #1471 intent.
prof2, days2 = [], []
for d in range(120):
    dm = 5.0 + (60.0 if d % 2 == 0 else -60.0)   # strongly differing day means
    for i in range(10):
        prof2.append(dm + (10.0 if i % 2 == 0 else -10.0))
        days2.append(f"2026-06-{(d % 28) + 1:02d}")
_, ci_iid2, _ = compute_expectancy_ci(prof2)
_, ci_mixed2, _ = compute_expectancy_ci(prof2, days=days2)
check(
    ci_mixed2 <= ci_iid2,
    "on 1,200 heterogeneous-day trades clustering only lowers the bound",
    f"iid={ci_iid2} shipped={ci_mixed2}",
)
print(f"    heterogeneous 1,200-trade series: iid ci_low={ci_iid2:.4f}, shipped={ci_mixed2:.4f}")

# B3. The load-bearing claim: #1471 can only ever REJECT more, never validate more. If that
#     holds, #1471 cannot have caused a rejection on any winner the i.i.d. gate would also
#     have rejected — and it can never turn a rejection into a validation either.
worse = []
for n_days, per_day, dm, sw in [
    (100, 10, 5.0, 100.0), (150, 8, 2.0, 40.0), (200, 6, -1.0, 25.0),
    (120, 12, 0.5, 300.0), (250, 5, 10.0, 15.0),
]:
    p, dk = series(n_days, per_day, dm, sw)
    _, a, _ = compute_expectancy_ci(p)
    _, b, _ = compute_expectancy_ci(p, days=dk)
    if b > a + 1e-9:
        worse.append((n_days * per_day, a, b))
check(
    not worse,
    "across 5 high-n shapes the clustered path NEVER raises ci_low (one-directional by min())",
    f"loosened on: {worse}",
)

# B4. And the sub-cluster fail-safe: a series inside a single trading day yields ci_low=None,
#     which every caller must treat as DEFER — never as a pass.
p3, d3 = series(n_days=1, per_day=1200, day_mean=5.0, within_swing=100.0)
_, ci3, n3 = compute_expectancy_ci(p3, days=d3)
check(ci3 is None and n3 == 1200,
      "a 1,200-trade single-day series returns ci_low=None (DEFER), never a bounded interval",
      f"ci_low={ci3} n={n3}")
status, _ = decide_edge_verdict(5.0, ci3, n3, 4.0, DEFAULT_MIN_OOS_TRADES,
                                DEFAULT_EXPECTANCY_BOUND_FRAC)
check(status == "discovered",
      "…and decide_edge_verdict fail-safes that to 'discovered', not 'edge_validated'",
      f"got {status}")

print(f"\n── #1496 calibration checks: {PASS} passed, {FAIL} failed ──")
if FAIL:
    print("SOME FAILED — the calibration conclusion in "
          "docs/EDGE_GATE_2_1_CALIBRATION_TRIAGE.md is not supported.")
    sys.exit(1)
print("ALL PASSED — verdicts reproduce, and #1471 is one-directional on 1,000+ trade series.")
